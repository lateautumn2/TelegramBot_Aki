import html
import math

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.db.repo import Repo
from bot.keyboards import nav_row

PAGE_SIZE = 20
# Per-protocol native values; not every model or gateway supports every level.
_ALL_EFFORTS = (None, "none", "minimal", "low", "medium", "high", "xhigh", "max")
_EFFORTS = {
    "chat_completions": (None, "none", "minimal", "low", "medium", "high", "xhigh"),
    "responses": (None, "none", "minimal", "low", "medium", "high", "xhigh"),
    "anthropic_messages": (None, "low", "medium", "high", "xhigh", "max"),
}


class ModelCb(CallbackData, prefix="mdl"):
    action: str  # "set" | "page" | "effort" | "level"
    id: int = 0
    page: int = 0


async def render_models(repo: Repo, page: int = 0) -> tuple[str, InlineKeyboardMarkup | None]:
    active = await repo.get_active_model()
    providers = await repo.list_providers()
    if active is None:
        text = "⚠️ 尚未配置可用模型。请先用 /provider 添加接入配置并启用模型。"
    else:
        text = (f"当前模型：<b>{html.escape(active.model)}</b>（{html.escape(active.provider_name)}）"
                f"\n思考等级：<b>{html.escape(active.reasoning_effort or '服务默认')}</b>")

    # Flatten into rows: a provider header followed by its models, then paginate.
    rows: list[tuple[str, int | None]] = []
    for provider, models in providers:
        if models:
            rows.append((f"— {provider.name} —", None))
            rows += [(m.name, m.id) for m in models]
    if not rows:
        return text, None
    pages = max(1, math.ceil(len(rows) / PAGE_SIZE))
    page = min(max(page, 0), pages - 1)

    builder = InlineKeyboardBuilder()
    for caption, model_id in rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
        if model_id is None:
            builder.row(InlineKeyboardButton(text=caption, callback_data=ModelCb(action="page", page=page).pack()))
        else:
            mark = "✅ " if active is not None and model_id == active.model_id else ""
            builder.row(
                InlineKeyboardButton(text=f"{mark}{caption}", callback_data=ModelCb(action="set", id=model_id).pack())
            )
    if active is not None:
        builder.row(InlineKeyboardButton(text="🧠 修改当前模型思考等级", callback_data=ModelCb(action="effort", id=active.model_id, page=page).pack()))
    if pages > 1:
        builder.row(*nav_row(page, pages, lambda p: ModelCb(action="page", page=p)))
        text += f"\n\n第 {page + 1}/{pages} 页"
    return text + "\n\n点击切换（对所有人生效）：", builder.as_markup()


async def cmd_model(message: Message, command: CommandObject, repo: Repo) -> None:
    wanted = (command.args or "").strip()
    if wanted:
        # Quick switch: /model <name>
        matches = [
            (p, m) for p, models in await repo.list_providers() for m in models if m.name.lower() == wanted.lower()
        ]
        if not matches:
            await message.reply(f"未找到已启用的模型 <code>{html.escape(wanted)}</code>。发送 /model 查看列表。")
            return
        provider, model = matches[0]
        await repo.set_setting("current_model_id", model.id)
        await message.reply(f"✅ 已切换到 <b>{html.escape(model.name)}</b>（{html.escape(provider.name)}）")
        return
    text, markup = await render_models(repo)
    await message.answer(text, reply_markup=markup)


async def on_model_button(query: CallbackQuery, callback_data: ModelCb, repo: Repo) -> None:
    if callback_data.action in {"effort", "level"}:
        model = await repo.get_model(callback_data.id)
        if model is None:
            await query.answer("该模型已被移除，请重新打开 /model", show_alert=True)
            return
        api_format = await repo.provider_format(model.provider_id)
        levels = _EFFORTS.get(api_format, (None,))
        if callback_data.action == "level":
            if not 0 <= callback_data.page < len(_ALL_EFFORTS) or _ALL_EFFORTS[callback_data.page] not in levels:
                await query.answer("菜单已过期，请重新打开 /model", show_alert=True)
                return
            await repo.set_model_effort(model.id, _ALL_EFFORTS[callback_data.page])
        current = await repo.model_effort(model.id)
        rows = [[InlineKeyboardButton(
            text=f"{'✅' if level == current else '⬜'} {level or '服务默认'}",
            callback_data=ModelCb(action="level", id=model.id, page=_ALL_EFFORTS.index(level)).pack(),
        )] for level in levels]
        rows.append([InlineKeyboardButton(text="« 返回模型列表", callback_data=ModelCb(action="page").pack())])
        text = (f"🧠 <b>{html.escape(model.name)}</b> 的思考等级：{html.escape(current or '服务默认')}\n\n"
                "仅适用于支持对应参数的模型和服务；不兼容时请改回服务默认。"
                "更高等级可能增加耗时及费用。Anthropic 使用 adaptive thinking。")
        if isinstance(query.message, Message):
            try:
                await query.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            except TelegramBadRequest as exc:
                if "message is not modified" not in exc.message:
                    raise
        await query.answer("已保存" if callback_data.action == "level" else None)
        return
    notice = None
    page = callback_data.page
    if callback_data.action == "set":
        model = await repo.get_model(callback_data.id)
        if model is None:
            await query.answer("该模型已被移除，请重新打开 /model", show_alert=True)
            return
        await repo.set_setting("current_model_id", model.id)
        notice = f"已切换到 {model.name}"
        page = await _page_of(repo, model.id)
    if isinstance(query.message, Message):
        text, markup = await render_models(repo, page)
        try:
            await query.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as exc:
            if "message is not modified" not in exc.message:
                raise
    await query.answer(notice)


async def _page_of(repo: Repo, model_id: int) -> int:
    index = 0
    for _provider, models in await repo.list_providers():
        if not models:
            continue
        index += 1  # header row
        for m in models:
            if m.id == model_id:
                return index // PAGE_SIZE
            index += 1
    return 0


def build() -> Router:
    router = Router(name="admin_model")
    router.message.register(cmd_model, Command("model"), flags={"admin": True})
    router.callback_query.register(on_model_button, ModelCb.filter(), flags={"admin": True})
    return router
