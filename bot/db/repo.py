import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import delete, event, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from bot.db.models import (
    AccessEntry,
    Base,
    ChatSession,
    Message,
    Model,
    Provider,
    RequestLog,
    Setting,
    utcnow,
)
from bot.services.crypto import SecretBox
from bot.services.settings import BotSettings


@dataclass(frozen=True)
class ActiveModel:
    model_id: int
    model: str
    provider_id: int
    provider_name: str
    base_url: str
    api_key: str
    api_format: str = "chat_completions"
    reasoning_effort: str | None = None


class Repo:
    def __init__(self, db_url: str, secrets: SecretBox) -> None:
        self.engine: AsyncEngine = create_async_engine(db_url)
        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self._secrets = secrets
        self._settings: BotSettings | None = None

        @event.listens_for(self.engine.sync_engine, "connect")
        def _enable_fk(dbapi_conn, _record) -> None:
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async def init(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def close(self) -> None:
        await self.engine.dispose()

    # ---- settings ----

    async def get_settings(self) -> BotSettings:
        """Cached; read on every message. Returns a copy safe to mutate."""
        if self._settings is None:
            async with self._sessions() as s:
                rows = (await s.scalars(select(Setting))).all()
            values = {r.key: json.loads(r.value_json) for r in rows if r.key in BotSettings.keys()}
            self._settings = BotSettings(**values)
        return replace(self._settings)

    async def set_setting(self, key: str, value: object) -> None:
        if key not in BotSettings.keys():
            raise KeyError(key)
        async with self._sessions.begin() as s:
            await s.merge(Setting(key=key, value_json=json.dumps(value, ensure_ascii=False)))
        self._settings = None

    async def mark_once(self, name: str) -> bool:
        """True the first time it is called for `name`, False ever after."""
        key = f"_once:{name}"
        async with self._sessions.begin() as s:
            if await s.get(Setting, key) is not None:
                return False
            s.add(Setting(key=key, value_json="true"))
        return True

    async def get_secret_setting(self, key: str) -> str:
        """Read and decrypt an encrypted setting stored outside `BotSettings`."""
        async with self._sessions() as s:
            row = await s.get(Setting, f"_secret:{key}")
            if row is None:
                return ""
            token = json.loads(row.value_json)
        if not isinstance(token, str) or not token:
            return ""
        return self._secrets.decrypt(token)

    async def set_secret_setting(self, key: str, value: str) -> None:
        """Encrypt and persist a secret setting, or delete it when empty."""
        db_key = f"_secret:{key}"
        async with self._sessions.begin() as s:
            if not value:
                await s.execute(delete(Setting).where(Setting.key == db_key))
            else:
                encrypted = self._secrets.encrypt(value)
                await s.merge(Setting(key=db_key, value_json=json.dumps(encrypted)))

    # ---- access control ----

    async def list_access(self) -> list[AccessEntry]:
        async with self._sessions() as s:
            return list((await s.scalars(select(AccessEntry).order_by(AccessEntry.created_at))).all())

    async def add_access(self, kind: str, target_id: int, name: str, added_by: int | None) -> bool:
        """Insert or rename an entry; True if it was new."""
        async with self._sessions.begin() as s:
            entry = await s.get(AccessEntry, (kind, target_id))
            if entry is not None:
                if name:
                    entry.name = name
                return False
            s.add(AccessEntry(kind=kind, target_id=target_id, name=name, added_by=added_by))
        return True

    async def remove_access(self, kind: str, target_id: int) -> bool:
        async with self._sessions.begin() as s:
            result = await s.execute(
                delete(AccessEntry).where(AccessEntry.kind == kind, AccessEntry.target_id == target_id)
            )
        return result.rowcount > 0

    # ---- providers / models ----

    async def count_providers(self) -> int:
        async with self._sessions() as s:
            return await s.scalar(select(func.count()).select_from(Provider)) or 0

    async def add_provider(self, name: str, base_url: str, api_key: str, api_format: str = "chat_completions") -> Provider:
        if api_format not in {"chat_completions", "responses", "anthropic_messages"}:
            raise ValueError("invalid API format")
        async with self._sessions.begin() as s:
            provider = Provider(name=name, base_url=base_url, api_key_enc=self._secrets.encrypt(api_key))
            s.add(provider)
            await s.flush()
            s.add(Setting(key=f"_provider_format:{provider.id}", value_json=json.dumps(api_format)))
        return provider

    async def _provider_format_in(self, session, provider_id: int) -> str:
        row = await session.get(Setting, f"_provider_format:{provider_id}")
        if row:
            value = json.loads(row.value_json)
            if value in {"chat_completions", "responses", "anthropic_messages"}:
                return value
        # Preserve the legacy global CPA switch for providers without an explicit format.
        legacy = await session.get(Setting, "cpa_image_generation")
        return "responses" if legacy and json.loads(legacy.value_json) is True else "chat_completions"

    async def provider_format(self, provider_id: int) -> str:
        async with self._sessions() as s:
            return await self._provider_format_in(s, provider_id)

    async def set_provider_format(self, provider_id: int, api_format: str) -> None:
        if api_format not in {"chat_completions", "responses", "anthropic_messages"}:
            raise ValueError("invalid API format")
        async with self._sessions.begin() as s:
            if await s.get(Provider, provider_id) is None:
                raise KeyError(provider_id)
            await s.merge(Setting(key=f"_provider_format:{provider_id}", value_json=json.dumps(api_format)))

    # Image model IDs are settings, deliberately not Model rows: they must not
    # appear in the chat model picker or require the provider's model-list API.
    @staticmethod
    def _image_model_id(model: str) -> str:
        if not isinstance(model, str):
            raise ValueError("invalid image model ID")
        model = model.strip()
        if not model or len(model) > 128 or any(c.isspace() or ord(c) < 32 for c in model):
            raise ValueError("invalid image model ID")
        return model

    async def _image_provider(self, session, provider_id: int, *, responses: bool = False) -> Provider:
        provider = await session.get(Provider, provider_id)
        if provider is None or not provider.enabled:
            raise ValueError("provider missing or disabled")
        api_format = await self._provider_format_in(session, provider_id)
        if (responses and api_format != "responses") or (not responses and api_format == "anthropic_messages"):
            raise ValueError("incompatible provider format")
        return provider

    async def image_config(self) -> tuple[int, str] | None:
        """Return the stored standalone selection, even if its provider is now unusable."""
        async with self._sessions() as s:
            row = await s.get(Setting, "_image_config")
            value = json.loads(row.value_json) if row else None
        if isinstance(value, dict) and type(value.get("provider_id")) is int and isinstance(value.get("model"), str):
            return value["provider_id"], value["model"]
        return None

    async def set_image_config(self, provider_id: int, model: str) -> None:
        model = self._image_model_id(model)
        async with self._sessions.begin() as s:
            await self._image_provider(s, provider_id)
            value = {"provider_id": provider_id, "model": model}
            await s.merge(Setting(key="_image_config", value_json=json.dumps(value, ensure_ascii=False)))

    async def clear_image_config(self) -> None:
        async with self._sessions.begin() as s:
            await s.execute(delete(Setting).where(Setting.key == "_image_config"))

    async def get_image_model(self) -> ActiveModel | None:
        """Resolve the standalone model without falling back to a chat provider."""
        async with self._sessions() as s:
            row = await s.get(Setting, "_image_config")
            value = json.loads(row.value_json) if row else None
            if not isinstance(value, dict) or type(value.get("provider_id")) is not int:
                return None
            try:
                model = self._image_model_id(value.get("model"))
                provider = await self._image_provider(s, value["provider_id"])
            except ValueError:
                return None
            api_format = await self._provider_format_in(s, provider.id)
            return ActiveModel(model_id=0, model=model, provider_id=provider.id, provider_name=provider.name,
                               base_url=provider.base_url, api_key=self.provider_key(provider), api_format=api_format)

    async def responses_image_model(self, provider_id: int) -> str | None:
        """Return the tool model override, or None for service default; reject unusable providers."""
        async with self._sessions() as s:
            await self._image_provider(s, provider_id, responses=True)
            row = await s.get(Setting, f"_responses_image_model:{provider_id}")
            return json.loads(row.value_json) if row else None

    async def set_responses_image_model(self, provider_id: int, model: str | None) -> None:
        if model is not None:
            model = self._image_model_id(model)
        async with self._sessions.begin() as s:
            await self._image_provider(s, provider_id, responses=True)
            key = f"_responses_image_model:{provider_id}"
            if model is None:
                await s.execute(delete(Setting).where(Setting.key == key))
            else:
                await s.merge(Setting(key=key, value_json=json.dumps(model, ensure_ascii=False)))

    async def add_model(self, provider_id: int, name: str) -> Model:
        """Enable a model for a provider; returns the existing row if already enabled."""
        async with self._sessions.begin() as s:
            model = await s.scalar(select(Model).where(Model.provider_id == provider_id, Model.name == name))
            if model is None:
                model = Model(provider_id=provider_id, name=name)
                s.add(model)
        return model

    async def remove_model(self, provider_id: int, name: str) -> bool:
        async with self._sessions.begin() as s:
            model = await s.scalar(select(Model).where(Model.provider_id == provider_id, Model.name == name))
            if model is None:
                return False
            await s.execute(delete(Setting).where(Setting.key == f"_model_effort:{model.id}"))
            await s.delete(model)
        return True

    async def model_effort(self, model_id: int) -> str | None:
        async with self._sessions() as s:
            row = await s.get(Setting, f"_model_effort:{model_id}")
            value = json.loads(row.value_json) if row else None
        return value if value in {"none", "minimal", "low", "medium", "high", "xhigh", "max"} else None

    async def set_model_effort(self, model_id: int, effort: str | None) -> None:
        if effort not in {None, "none", "minimal", "low", "medium", "high", "xhigh", "max"}:
            raise ValueError("invalid reasoning effort")
        async with self._sessions.begin() as s:
            if await s.get(Model, model_id) is None:
                raise KeyError(model_id)
            key = f"_model_effort:{model_id}"
            if effort is None:
                await s.execute(delete(Setting).where(Setting.key == key))
            else:
                await s.merge(Setting(key=key, value_json=json.dumps(effort)))

    async def get_model(self, model_id: int) -> Model | None:
        async with self._sessions() as s:
            return await s.get(Model, model_id)

    async def list_models(self, provider_id: int) -> list[Model]:
        async with self._sessions() as s:
            return list(
                (await s.scalars(select(Model).where(Model.provider_id == provider_id).order_by(Model.name))).all()
            )

    async def list_providers(self) -> list[tuple[Provider, list[Model]]]:
        """All providers with their enabled models, in creation order."""
        async with self._sessions() as s:
            providers = (await s.scalars(select(Provider).order_by(Provider.id))).all()
            models = (await s.scalars(select(Model).order_by(Model.name))).all()
        by_provider: dict[int, list[Model]] = {p.id: [] for p in providers}
        for model in models:
            by_provider.setdefault(model.provider_id, []).append(model)
        return [(p, by_provider[p.id]) for p in providers]

    async def get_provider(self, provider_id: int) -> Provider | None:
        async with self._sessions() as s:
            return await s.get(Provider, provider_id)

    def provider_key(self, provider: Provider) -> str:
        return self._secrets.decrypt(provider.api_key_enc)

    async def provider_name_taken(self, name: str, exclude_id: int | None = None) -> bool:
        query = select(Provider.id).where(func.lower(Provider.name) == name.lower())
        if exclude_id is not None:
            query = query.where(Provider.id != exclude_id)
        async with self._sessions() as s:
            return await s.scalar(query) is not None

    async def update_provider(
        self, provider_id: int, *, name: str | None = None, base_url: str | None = None, api_key: str | None = None
    ) -> None:
        async with self._sessions.begin() as s:
            provider = await s.get(Provider, provider_id)
            if provider is None:
                raise KeyError(provider_id)
            if name is not None:
                provider.name = name
            if base_url is not None:
                provider.base_url = base_url
            if api_key is not None:
                provider.api_key_enc = self._secrets.encrypt(api_key)

    async def delete_provider(self, provider_id: int) -> None:
        async with self._sessions.begin() as s:
            model_ids = (await s.scalars(select(Model.id).where(Model.provider_id == provider_id))).all()
            keys = [f"_provider_format:{provider_id}", f"_responses_image_model:{provider_id}",
                    *(f"_model_effort:{model_id}" for model_id in model_ids)]
            # SQLite may reuse a deleted provider ID. Remove its settings rather
            # than silently attaching them to an unrelated future provider.
            image = await s.get(Setting, "_image_config")
            if image:
                value = json.loads(image.value_json)
                if isinstance(value, dict) and value.get("provider_id") == provider_id:
                    keys.append("_image_config")
            await s.execute(delete(Setting).where(Setting.key.in_(keys)))
            await s.execute(delete(Provider).where(Provider.id == provider_id))

    async def get_active_model(self) -> ActiveModel | None:
        """The configured current model, or the first enabled one as a fallback."""
        settings = await self.get_settings()
        query = (
            select(Model, Provider)
            .join(Provider, Model.provider_id == Provider.id)
            .where(Model.enabled, Provider.enabled)
        )
        async with self._sessions() as s:
            row = None
            if settings.current_model_id is not None:
                row = (await s.execute(query.where(Model.id == settings.current_model_id))).first()
            if row is None:
                row = (await s.execute(query.order_by(Model.id).limit(1))).first()
        if row is None:
            return None
        model, provider = row
        return ActiveModel(
            model_id=model.id,
            model=model.name,
            provider_id=provider.id,
            provider_name=provider.name,
            api_format=await self.provider_format(provider.id),
            reasoning_effort=await self.model_effort(model.id),
            base_url=provider.base_url,
            api_key=self._secrets.decrypt(provider.api_key_enc),
        )

    # ---- conversation ----

    async def get_or_create_session(self, scope_key: str, timeout_min: int) -> ChatSession:
        """Latest session for the scope, or a fresh one if it has been idle too long."""
        async with self._sessions.begin() as s:
            current = await s.scalar(
                select(ChatSession).where(ChatSession.scope_key == scope_key).order_by(ChatSession.id.desc()).limit(1)
            )
            expired = (
                current is not None
                and timeout_min > 0
                and utcnow() - current.last_active_at > timedelta(minutes=timeout_min)
            )
            if current is None or expired:
                current = ChatSession(scope_key=scope_key)
                s.add(current)
        return current

    async def new_session(self, scope_key: str) -> ChatSession:
        async with self._sessions.begin() as s:
            session = ChatSession(scope_key=scope_key)
            s.add(session)
        return session

    async def load_history(self, session_id: int, limit: int) -> list[tuple[str, str]]:
        """Most recent `limit` messages of a session, oldest first."""
        async with self._sessions() as s:
            rows = (
                await s.execute(
                    select(Message.role, Message.content)
                    .where(Message.session_id == session_id)
                    .order_by(Message.id.desc())
                    .limit(limit)
                )
            ).all()
        return [(role, content) for role, content in reversed(rows)]

    async def append_messages(self, session_id: int, messages: list[tuple[str, str]]) -> None:
        async with self._sessions.begin() as s:
            s.add_all(Message(session_id=session_id, role=role, content=content) for role, content in messages)
            session = await s.get(ChatSession, session_id)
            if session is not None:
                session.last_active_at = utcnow()

    # ---- request log ----

    async def log_request(self, scope_key: str, model: str, status: str, error: str = "") -> None:
        async with self._sessions.begin() as s:
            s.add(RequestLog(scope_key=scope_key, model=model, status=status, error=error))

    async def request_counts(self, since: datetime) -> dict[str, int]:
        """Requests per status (ok / stopped / error) created at or after `since` (naive UTC)."""
        async with self._sessions() as s:
            rows = await s.execute(
                select(RequestLog.status, func.count())
                .where(RequestLog.created_at >= since)
                .group_by(RequestLog.status)
            )
            return dict(rows.all())

    async def last_error(self) -> RequestLog | None:
        async with self._sessions() as s:
            return await s.scalar(
                select(RequestLog).where(RequestLog.status == "error").order_by(RequestLog.id.desc()).limit(1)
            )
