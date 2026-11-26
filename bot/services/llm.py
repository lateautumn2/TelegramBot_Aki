import json
import logging
import re
from dataclasses import dataclass
from collections.abc import AsyncIterator
from urllib.parse import urlsplit, urlunsplit

import httpx
import openai
from openai import AsyncOpenAI

from bot.db.repo import ActiveModel
from bot.logging_setup import redact
from bot.services.settings import BotSettings

log = logging.getLogger(__name__)


@dataclass
class GeneratedImage:
    data: bytes | str
    prompt: str


def normalize_base_url(url: str) -> str:
    """Accept a provider base URL or a supported complete API endpoint."""
    url = url.strip().rstrip("/")
    for suffix in ("/chat/completions", "/images/generations", "/images/edits", "/completions", "/responses", "/messages"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
            break
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"invalid base URL: {url!r}")
    path = parts.path.rstrip("/") or "/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


class LLMError(Exception):
    """An upstream failure with a message that is safe to show to users.

    `kind` lets callers react to specific failures: auth, connection, timeout,
    not_found, rate_limit, bad_request, status, unknown.
    """

    def __init__(self, user_message: str, detail: str = "", kind: str = "unknown") -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.detail = redact(detail)
        self.kind = kind


def _translate(exc: Exception) -> LLMError:
    detail = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, openai.APITimeoutError):
        return LLMError("请求超时，请稍后重试。", detail, "timeout")
    if isinstance(exc, openai.APIConnectionError):
        return LLMError("无法连接到 AI 服务，请检查网络或 Base URL。", detail, "connection")
    if isinstance(exc, openai.AuthenticationError):
        return LLMError("API Key 无效或已过期。", detail, "auth")
    if isinstance(exc, openai.PermissionDeniedError):
        return LLMError("API Key 没有权限访问该模型。", detail, "auth")
    if isinstance(exc, openai.RateLimitError):
        return LLMError("AI 服务限流或额度不足，请稍后重试。", detail, "rate_limit")
    if isinstance(exc, openai.NotFoundError):
        return LLMError("模型不存在或 Base URL 路径错误。", detail, "not_found")
    if isinstance(exc, openai.BadRequestError):
        return LLMError("请求被 AI 服务拒绝（可能是上下文过长或参数不支持）。", detail, "bad_request")
    if isinstance(exc, openai.APIStatusError):
        return LLMError(f"AI 服务返回错误（HTTP {exc.status_code}）。", detail, "status")
    return LLMError("AI 服务出现未知错误。", detail)


def _responses_input(messages: list[dict]) -> list[dict]:
    """Translate Chat Completions content parts into Responses input parts."""
    converted = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            converted.append(message)
            continue
        parts = []
        for part in content:
            if part.get("type") == "text":
                parts.append({"type": "input_text", "text": part["text"]})
            elif part.get("type") == "image_url":
                parts.append({"type": "input_image", "image_url": part["image_url"]["url"], "detail": "auto"})
            elif part.get("type") == "file":
                parts.append({"type": "input_file", **part["file"]})
            else:
                raise LLMError("不支持的附件内容。")
        converted.append({**message, "content": parts})
    return converted


def _wants_image(messages: list[dict]) -> bool:
    # Inspect only the latest user prompt, not history or embedded file contents.
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content", "")
        if isinstance(content, list):
            content = next((part.get("text", "") for part in content if part.get("type") == "text"), "")
        if not isinstance(content, str):
            return False
        content = content.split("\n\n[用户上传了", 1)[0].split("\n\n以下是用户提供的文件内容", 1)[0]
        return bool(re.search(r"(?:画|绘制|画出|生成|制作|创建|设计).{0,30}(?:图|照片|插画|海报|壁纸|一张|一幅)|(?:画|绘制)(?:一只|一个|一幅|一张)|(?:^|\s)画[^，。！？?\n]{1,30}|(?:draw|paint)\s+(?:me\s+)?(?:a|an|the)\s+\w+|(?:draw|paint|generate|create|make|design)\b.{0,50}\b(?:image|picture|photo|artwork|illustration|poster|portrait)\b", content, re.I))
    return False


def _anthropic_input(messages: list[dict]) -> tuple[str, list[dict]]:
    system = []
    result = []
    for message in messages:
        role, content = message.get("role"), message.get("content", "")
        if role == "system":
            if isinstance(content, str) and content:
                system.append(content)
            continue
        if role not in ("user", "assistant"):
            raise LLMError("Anthropic Messages 不支持该对话角色。")
        if isinstance(content, list):
            parts = []
            for part in content:
                kind = part.get("type")
                if kind == "text":
                    parts.append({"type": "text", "text": part["text"]})
                elif kind in ("image_url", "file"):
                    url = part["image_url"]["url"] if kind == "image_url" else part["file"]["file_data"]
                    match = re.fullmatch(r"data:(image/(?:png|jpeg|webp)|application/pdf);base64,([A-Za-z0-9+/=]+)", url)
                    if not match or (kind == "image_url") != match.group(1).startswith("image/"):
                        raise LLMError("Anthropic 附件格式无效。")
                    source = {"type": "base64", "media_type": match.group(1), "data": match.group(2)}
                    parts.append({"type": "image" if kind == "image_url" else "document", "source": source})
                else:
                    raise LLMError("Anthropic 不支持该附件类型。")
            content = parts
        result.append({"role": role, "content": content})
    return "\n\n".join(system), result


def _httpx_error(exc: httpx.HTTPError) -> LLMError:
    if isinstance(exc, httpx.TimeoutException):
        return LLMError("请求超时，请稍后重试。", kind="timeout")
    if isinstance(exc, httpx.RequestError):
        return LLMError("无法连接到 AI 服务，请检查网络或 Base URL。", kind="connection")
    code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
    if code in (401, 403):
        return LLMError("API Key 无效或没有权限。", kind="auth")
    if code == 404:
        return LLMError("模型不存在或 Base URL 路径错误。", kind="not_found")
    if code == 429:
        return LLMError("AI 服务限流或额度不足，请稍后重试。", kind="rate_limit")
    if code == 400:
        return LLMError("请求被 AI 服务拒绝（可能是上下文过长或参数不支持）。", kind="bad_request")
    return LLMError(f"AI 服务返回错误（HTTP {code}）。", kind="status")


class LLMService:
    def __init__(self, proxy_url: str = "") -> None:
        self._proxy_url = proxy_url or None
        self._clients: dict[tuple[str, str], AsyncOpenAI] = {}

    def _client(self, base_url: str, api_key: str) -> AsyncOpenAI:
        key = (normalize_base_url(base_url), api_key)
        client = self._clients.get(key)
        if client is None:
            http_client = openai.DefaultAsyncHttpxClient(proxy=self._proxy_url) if self._proxy_url else None
            client = AsyncOpenAI(base_url=key[0], api_key=key[1], http_client=http_client, max_retries=1)
            self._clients[key] = client
        return client

    async def generate_image(
        self, active: ActiveModel, prompt: str, settings: BotSettings
    ) -> AsyncIterator[GeneratedImage]:
        """Generate images once; a failed or invalid response may still be billed."""
        from bot.services.chat_images import image_from_url

        client = self._client(active.base_url, active.api_key).with_options(max_retries=0)
        try:
            response = await client.images.generate(
                model=active.model, prompt=prompt, timeout=settings.request_timeout_s
            )
            data = response.data
            if not isinstance(data, list) or not 1 <= len(data) <= 10:
                raise LLMError("图片服务返回的图片数量无效，该次请求可能已计费。")
            images = []
            for item in data:
                b64 = item.b64_json
                url = item.url
                if b64:
                    image = image_from_url("data:image/png;base64," + b64)
                elif url:
                    image = image_from_url(url)
                else:
                    raise LLMError("图片服务返回的图片为空，该次请求可能已计费。")
                images.append(GeneratedImage(image.data, prompt))
            # Validate the complete response before yielding any partial results.
            for image in images:
                yield image
        except openai.OpenAIError as exc:
            err = _translate(exc)
            # Upstream error text may echo the prompt, image data, URL or credentials.
            raise LLMError(f"图片生成请求失败：{err.user_message}该请求可能已计费，请确认后再重试。", kind=err.kind) from None
        except LLMError as exc:
            if "可能已计费" in exc.user_message:
                raise
            raise LLMError("图片服务返回了无效图片，该次请求可能已计费，请确认后再重试。", kind=exc.kind) from None
        except (AttributeError, TypeError, ValueError):
            raise LLMError("图片服务返回了无效响应，该次请求可能已计费，请确认后再重试。") from None

    async def edit_image(
        self, active: ActiveModel, prompt: str, image: bytes, mime_type: str, settings: BotSettings
    ) -> AsyncIterator[GeneratedImage]:
        """Edit an in-memory image once; a failed or invalid response may still be billed."""
        from bot.services.chat_images import image_from_url

        client = self._client(active.base_url, active.api_key).with_options(max_retries=0)
        # A multipart tuple supplies both a safe filename and the caller's MIME type
        # without creating a temporary file or exposing the input in error messages.
        extension = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(mime_type, "bin")
        try:
            response = await client.images.edit(
                model=active.model, prompt=prompt, image=(f"image.{extension}", image, mime_type),
                timeout=settings.request_timeout_s,
            )
            data = response.data
            if not isinstance(data, list) or not 1 <= len(data) <= 10:
                raise LLMError("图片服务返回的图片数量无效，该次请求可能已计费。")
            images = []
            for item in data:
                b64 = item.b64_json
                url = item.url
                if b64:
                    result = image_from_url("data:image/png;base64," + b64)
                elif url:
                    result = image_from_url(url)
                else:
                    raise LLMError("图片服务返回的图片为空，该次请求可能已计费。")
                images.append(GeneratedImage(result.data, prompt))
            # Validate every result before exposing any part of a billed response.
            for result in images:
                yield result
        except openai.OpenAIError as exc:
            err = _translate(exc)
            raise LLMError(f"图片编辑请求失败：{err.user_message}该请求可能已计费，请确认后再重试。", kind=err.kind) from None
        except LLMError as exc:
            if "可能已计费" in exc.user_message:
                raise
            raise LLMError("图片服务返回了无效图片，该次请求可能已计费，请确认后再重试。", kind=exc.kind) from None
        except (AttributeError, TypeError, ValueError):
            raise LLMError("图片服务返回了无效响应，该次请求可能已计费，请确认后再重试。") from None

    async def _anthropic_chat(self, active: ActiveModel, messages: list[dict], settings: BotSettings) -> AsyncIterator[str | GeneratedImage]:
        from bot.services.chat_images import MarkdownImages

        system, converted = _anthropic_input(messages)
        body = {"model": active.model, "messages": converted, "max_tokens": settings.max_tokens or 4096,
                "temperature": min(settings.temperature, 1.0), "stream": settings.stream}
        if active.reasoning_effort:
            if active.reasoning_effort not in {"low", "medium", "high", "xhigh", "max"}:
                raise LLMError("Anthropic Messages 不支持当前思考等级；请在 /model 中选择兼容等级或恢复服务默认。")
            body["thinking"] = {"type": "adaptive"}
            body["output_config"] = {"effort": active.reasoning_effort}
            # Adaptive thinking is incompatible with sampling temperature on some Claude models.
            body.pop("temperature", None)
        if system:
            body["system"] = system
        if settings.use_native_web_search:
            max_uses = max(1, min(10, settings.web_search_max_results))
            body["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": max_uses}]
        headers = {"x-api-key": active.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        url = normalize_base_url(active.base_url) + "/messages"
        client = self._client(active.base_url, active.api_key)._client
        markdown = MarkdownImages()
        try:
            if settings.stream:
                completed = False
                async with client.stream("POST", url, headers=headers, json=body, timeout=settings.request_timeout_s) as response:
                    response.raise_for_status()
                    data_lines = []
                    async for line in response.aiter_lines():
                        if line.startswith("data:"):
                            data_lines.append(line[5:].lstrip())
                        elif not line and data_lines:
                            event = json.loads("\n".join(data_lines))
                            data_lines.clear()
                            event_type = event.get("type")
                            if event_type == "error":
                                raise LLMError("Anthropic 服务流式响应出错。")
                            if event_type == "message_stop":
                                completed = True
                            if event_type == "content_block_delta" and event.get("delta", {}).get("type") == "text_delta":
                                for piece in markdown.feed(event["delta"].get("text", "")):
                                    yield piece
                    if not completed:
                        raise LLMError("Anthropic 服务响应中断，请稍后重试。")
            else:
                response = await client.post(url, headers=headers, json=body, timeout=settings.request_timeout_s)
                response.raise_for_status()
                payload = response.json()
                for block in payload.get("content", []):
                    if block.get("type") == "text":
                        for piece in markdown.feed(block.get("text", "")):
                            yield piece
            for piece in markdown.feed("", final=True):
                yield piece
        except httpx.HTTPError as exc:
            raise _httpx_error(exc) from exc
        except (ValueError, TypeError, KeyError) as exc:
            raise LLMError("Anthropic 服务返回了无效响应。") from exc

    async def _cpa_chat(
        self, active: ActiveModel, messages: list[dict], settings: BotSettings
    ) -> AsyncIterator[str | GeneratedImage]:
        """Use the hosted Responses image tool rather than a separate image model."""
        from bot.services.chat_images import MarkdownImages, image_from_url

        image_tool = _wants_image(messages)
        client = self._client(active.base_url, active.api_key).with_options(max_retries=0)
        params = {
            "model": active.model,
            "input": _responses_input(messages),
            "store": False,
            "timeout": settings.request_timeout_s,
        }
        if active.reasoning_effort:
            if active.reasoning_effort == "max":
                raise LLMError("Responses 不支持 max 思考等级；请在 /model 中选择兼容等级或恢复服务默认。")
            params["reasoning"] = {"effort": active.reasoning_effort}
        tools: list[dict] = []
        if image_tool:
            tool = {"type": "image_generation"}
            image_model = getattr(settings, "responses_image_model", "")
            if image_model:
                tool["model"] = image_model
            tools.append(tool)
        if settings.use_native_web_search:
            tools.append({"type": "web_search"})
        if tools:
            params["tools"] = tools
        if settings.max_tokens:
            params["max_output_tokens"] = settings.max_tokens
        markdown = MarkdownImages()
        seen: set[str] = set()
        had_text = False
        images = []

        def collect_image(item: object, fallback: str) -> None:
            raw = item.model_dump(warnings=False) if hasattr(item, "model_dump") else item
            if not isinstance(raw, dict) or raw.get("type") != "image_generation_call":
                return
            key = str(raw.get("id") or fallback)
            if key in seen:
                return
            result = raw.get("result")
            if not isinstance(result, str) or not result:
                raise LLMError("CPA 返回的图片结果为空或无效，该次请求可能已计费。")
            if len(images) >= 10:
                raise LLMError("CPA 返回的图片数量过多。")
            images.append(image_from_url("data:image/png;base64," + result))
            seen.add(key)

        try:
            if settings.stream:
                completed = False
                stream = await client.responses.create(**params, stream=True)
                async for event in stream:
                    if event.type == "response.output_text.delta":
                        had_text = True
                        for piece in markdown.feed(event.delta):
                            yield piece
                    elif event.type == "response.output_item.done":
                        collect_image(event.item, str(event.output_index))
                    elif event.type == "response.completed":
                        completed = True
                        response = event.response
                        for index, item in enumerate(response.output):
                            collect_image(item, str(index))
                        if not had_text and response.output_text:
                            for piece in markdown.feed(response.output_text):
                                yield piece
                    elif event.type in ("response.failed", "response.incomplete", "error"):
                        raise LLMError("CPA 图片工具请求失败或未完成；请求可能已计费，请确认后再重试。" if image_tool else "AI 服务响应失败或未完成，请稍后重试。")
                if not completed:
                    raise LLMError("CPA 图片工具响应中断；请求可能已计费，请确认后再重试。" if image_tool else "AI 服务响应中断，请稍后重试。")
            else:
                response = await client.responses.create(**params)
                if response.status in ("failed", "incomplete"):
                    raise LLMError("CPA 图片工具请求未完成；请求可能已计费，请确认后再重试。" if image_tool else "AI 服务响应未完成，请稍后重试。")
                if response.output_text:
                    for piece in markdown.feed(response.output_text):
                        yield piece
                for index, item in enumerate(response.output):
                    collect_image(item, str(index))
            for piece in markdown.feed("", final=True):
                yield piece
            for image in images:
                yield image
        except openai.OpenAIError as exc:
            err = _translate(exc)
            if any(isinstance(message.get("content"), list) for message in messages):
                err.detail = ""  # Some gateways echo submitted attachment data in errors.
            log.warning("CPA Responses request failed (%s/%s): %s", active.provider_name, active.model, err.detail)
            if image_tool:
                raise LLMError(f"CPA 出图请求失败：{err.user_message}该请求可能已计费，请确认后再重试。", err.detail, err.kind) from exc
            if any(isinstance(message.get("content"), list) for message in messages):
                raise LLMError(f"文件请求失败：{err.user_message}请确认模型和服务支持此输入。", err.detail, err.kind) from exc
            raise err from exc

    async def chat(
        self, active: ActiveModel, messages: list[dict], settings: BotSettings
    ) -> AsyncIterator[str | GeneratedImage]:
        """Stream text and optionally execute one image tool call on the active provider."""
        has_file = any(
            part.get("type") == "file"
            for message in messages if isinstance(message.get("content"), list)
            for part in message["content"] if isinstance(part, dict)
        )
        if active.api_format == "anthropic_messages":
            async for piece in self._anthropic_chat(active, messages, settings):
                yield piece
            return
        if active.api_format == "responses":
            async for piece in self._cpa_chat(active, messages, settings):
                yield piece
            return
        if active.api_format != "chat_completions":
            raise LLMError("接入配置的接口格式无效，请在 /provider 中重新选择。")
        if has_file:
            raise LLMError("Chat Completions 格式不支持本机器人的 PDF 输入；请改用支持 PDF 的 Responses 或 Anthropic Messages 接入。")
        params: dict = {
            "model": active.model,
            "messages": messages,
            "temperature": settings.temperature,
            "timeout": settings.request_timeout_s,
        }
        if active.reasoning_effort:
            if active.reasoning_effort == "max":
                raise LLMError("Chat Completions 不支持 max 思考等级；请在 /model 中选择兼容等级或恢复服务默认。")
            params["reasoning_effort"] = active.reasoning_effort
        if settings.max_tokens:
            params["max_tokens"] = settings.max_tokens
        if settings.chat_image_output:
            # Some OpenAI-compatible gateways require an explicit output modality.
            params["extra_body"] = {"modalities": ["image", "text"]}
        client = self._client(active.base_url, active.api_key)
        chat_client = client.with_options(max_retries=0) if settings.chat_image_output else client
        from bot.services.chat_images import MarkdownImages, image_from_url

        markdown = MarkdownImages()
        image_parts: dict[int, str] = {}

        def collect_parts(obj: object) -> list[str]:
            # SDK models retain gateway-specific fields such as `images` as extras.
            raw = obj.model_dump(warnings=False) if hasattr(obj, "model_dump") else obj
            if not isinstance(raw, dict):
                return []
            texts = []
            content = raw.get("content")
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") in ("text", "output_text"):
                        if isinstance(part.get("text"), str):
                            texts.append(part["text"])
                    elif isinstance(part, dict) and part.get("type") in ("image_url", "output_image"):
                        value = part.get("image_url") or part.get("url")
                        if isinstance(value, dict):
                            value = value.get("url")
                        if isinstance(value, str):
                            if len(image_parts) >= 10 or len(value) > 13_300_000:
                                raise LLMError("聊天服务返回的图片数量过多或图片过大。")
                            image_parts[len(image_parts)] = value
            images = raw.get("images")
            if isinstance(images, list):
                for pos, part in enumerate(images):
                    if not isinstance(part, dict):
                        continue
                    index = part.get("index", pos)
                    if not isinstance(index, int) or index < 0 or index >= 10:
                        raise LLMError("聊天服务返回的图片数量过多。")
                    value = part.get("image_url") or part.get("url")
                    if isinstance(value, dict):
                        value = value.get("url")
                    if isinstance(value, str):
                        old = image_parts.get(index, "")
                        image_parts[index] = old + value
                        if len(image_parts[index]) > 13_300_000:
                            raise LLMError("聊天服务返回的图片过大。")
            return texts

        try:
            if not settings.stream:
                completion = await chat_client.chat.completions.create(**params)
                message = completion.choices[0].message
                for content in collect_parts(message):
                    for item in markdown.feed(content):
                        yield item
            else:
                stream = await chat_client.chat.completions.create(**params, stream=True)
                async for chunk in stream:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    for content in collect_parts(delta):
                        for item in markdown.feed(content):
                            yield item
            for item in markdown.feed("", final=True):
                yield item
            for value in image_parts.values():
                yield image_from_url(value)
        except openai.OpenAIError as exc:
            err = _translate(exc)
            if any(isinstance(message.get("content"), list) for message in messages):
                err.detail = ""  # Some gateways echo submitted attachment data in errors.
            log.warning("LLM request failed (%s/%s): %s", active.provider_name, active.model, err.detail)
            raise err from exc

    async def list_models(self, base_url: str, api_key: str, api_format: str = "chat_completions") -> list[str]:
        """List model IDs with the selected provider's authentication scheme."""
        if api_format == "anthropic_messages":
            client = self._client(base_url, api_key)._client
            headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
            found: set[str] = set()
            after = None
            try:
                for _ in range(100):
                    params = {"limit": 100}
                    if after:
                        params["after_id"] = after
                    response = await client.get(normalize_base_url(base_url) + "/models", headers=headers, params=params, timeout=30)
                    response.raise_for_status()
                    payload = response.json()
                    found.update(item["id"] for item in payload.get("data", []) if isinstance(item.get("id"), str))
                    if not payload.get("has_more"):
                        return sorted(found)
                    next_id = payload.get("last_id")
                    if not next_id or next_id == after:
                        raise ValueError("invalid pagination")
                    after = next_id
                raise ValueError("too many pages")
            except httpx.HTTPError as exc:
                raise _httpx_error(exc) from exc
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise LLMError("Anthropic 模型列表格式无效。") from exc
        try:
            page = await self._client(base_url, api_key).models.list(timeout=30)
            return sorted({m.id async for m in page})
        except openai.OpenAIError as exc:
            raise _translate(exc) from exc

    async def probe(self, base_url: str, api_key: str, model: str, api_format: str = "chat_completions") -> None:
        """Smallest possible request using the chosen protocol; may incur charges."""
        active = ActiveModel(0, model, 0, "probe", base_url, api_key, api_format)
        async for _ in self.chat(active, [{"role": "user", "content": "hi"}], BotSettings(stream=False, max_tokens=16)):
            pass

    async def close(self) -> None:
        for client in self._clients.values():
            await client.close()
        self._clients.clear()
