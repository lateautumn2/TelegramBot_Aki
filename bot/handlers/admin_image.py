"""管理员图片配置；模型选择复用 provider 的远端列表及本地已启用模型。"""

import html
import secrets

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.db.repo import Repo
from bot.services.llm import LLMError, LLMService


class ImageForm(StatesGroup):
    menu = State()
    choose = State()
    model = State()


class ImageCb(CallbackData, prefix="img"):
    action: str
    token: str
    id: int = 0


def _button(label: str, action: str, token: str, provider_id: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=ImageCb(action=action, token=token, id=provider_id).pack())


def _markup(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


async def _show(target: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    if isinstance(target, CallbackQuery):
        if isinstance(target.message, Message):
            try:
                await target.message.edit_text(text, reply_markup=markup)
            except TelegramBadRequest as exc:
                if "message is not modified" not in exc.message:
                    raise
    else:
        await target.answer(text, reply_markup=markup)


async def _menu(target: Message | CallbackQuery, state: FSMContext, repo: Repo, token: str, note: str = "") -> None:
    # Rotate on every screen: buttons from an earlier visit must never mutate
    # a new form, even if it happens to be at the same FSM step.
    token = secrets.token_hex(4)
    await state.set_state(ImageForm.menu)
    await state.update_data(token=token, kind=None, provider_id=None)
    config = await repo.image_config()
    if config:
        provider = await repo.get_provider(config[0])
        if provider is None or not provider.enabled or await repo.provider_format(config[0]) == "anthropic_messages":
            standalone = "配置已失效，请重新选择"
        else:
            standalone = f"{html.escape(provider.name)} / <code>{html.escape(config[1])}</code>"
    else:
        standalone = "未配置"
    text = (f"🖼 <b>图片配置</b>\n独立图片：{standalone}\n\n"
            "独立图片使用单独的 provider 和模型；Responses 内置工具模型按 provider 分别配置。"
            "模型 ID 不加入聊天模型列表，也不会测试服务。\n发送 /cancel 退出。")
    if note:
        text = f"{note}\n\n{text}"
    await _show(target, text, _markup(
        [_button("🖼 配置独立图片", "standalone", token)],
        [_button("🧰 配置 Responses 工具", "responses", token)],
        [_button("🗑 清除独立图片配置", "clear", token)],
    ))


async def cmd_image(message: Message, state: FSMContext, repo: Repo) -> None:
    await state.clear()
    token = secrets.token_hex(4)
    await state.update_data(token=token)
    await _menu(message, state, repo, token)


async def _choose(query: CallbackQuery, state: FSMContext, repo: Repo, token: str, kind: str) -> None:
    token = secrets.token_hex(4)
    await state.set_state(ImageForm.choose)
    await state.update_data(token=token, kind=kind, provider_id=None)
    rows = []
    offered = {}
    for provider, _ in await repo.list_providers():
        if not provider.enabled:
            continue
        fmt = await repo.provider_format(provider.id)
        if (kind == "responses" and fmt == "responses") or (kind == "standalone" and fmt != "anthropic_messages"):
            rows.append([_button(provider.name, "pick", token, provider.id)])
            # IDs can be reused after deletion; bind the choice to this row's
            # creation time rather than accidentally selecting its replacement.
            offered[str(provider.id)] = provider.created_at.isoformat()
    await state.update_data(offered=offered)
    text = "选择已启用的 Responses provider：" if kind == "responses" else "选择已启用的非 Anthropic provider："
    if not rows:
        text += "\n没有符合条件的 provider，请先在 /provider 配置。"
    rows.append([_button("« 返回", "back", token)])
    await _show(query, text + "\n发送 /cancel 退出。", _markup(*rows))


# The callback carries only a small page-local index, never a model name or an
# unbounded database ID. Each render rotates the token and snapshots that page.
_MODEL_PAGE_SIZE = 10


async def _model_page(query: CallbackQuery, state: FSMContext, repo: Repo, page: int) -> bool:
    data = await state.get_data()
    pid, kind = data.get("provider_id"), data.get("kind")
    if type(pid) is not int or kind not in {"standalone", "responses"}:
        return False
    provider = await repo.get_provider(pid)
    fmt = await repo.provider_format(pid) if provider else None
    if (provider is None or not provider.enabled
            or data.get("provider_created") != provider.created_at.isoformat()
            or (fmt != "responses" if kind == "responses" else fmt == "anthropic_messages")):
        return False

    # Freeze the list obtained when the provider was selected, so paging and
    # callback indices never change while an administrator is browsing it.
    models = data.get("model_names", [])
    if not isinstance(models, list):
        return False
    pages = max(1, (len(models) + _MODEL_PAGE_SIZE - 1) // _MODEL_PAGE_SIZE)
    if not 0 <= page < pages:
        return False
    shown = models[page * _MODEL_PAGE_SIZE:(page + 1) * _MODEL_PAGE_SIZE]
    token = secrets.token_urlsafe(8)
    rows = [[_button(model, "model", token, index)] for index, model in enumerate(shown)]
    nav = []
    if page > 0:
        nav.append(_button("« 上一页", "page", token, page - 1))
    if page + 1 < pages:
        nav.append(_button("下一页 »", "page", token, page + 1))
    if nav:
        rows.append(nav)
    if kind == "responses":
        rows.append([_button("使用服务默认", "default", token, pid)])
    rows.append([_button("« 返回", "back", token)])
    text = f"<b>{html.escape(provider.name)}</b>：请选择模型，或输入图片模型 ID（单行，不含空白）。模型是否支持画图取决于服务。"
    text += f"\n第 {page + 1}/{pages} 页。" if models else "\n没有可选模型，可手动输入。"
    if data.get("model_fetch_failed"):
        text += "\n⚠️ 获取远端模型列表失败，仅展示本地已启用的模型。"
    if kind == "responses":
        try:
            configured = await repo.responses_image_model(pid)
        except ValueError:
            return False
        text += f"\n当前：<code>{html.escape(configured or '服务默认')}</code>。也可以选择服务默认，不发送模型 ID。"
    await state.update_data(token=token, model_page=page,
                            offered_models=shown)
    await _show(query, text + "\n发送 /cancel 取消。", _markup(*rows))
    return True


async def on_image_button(query: CallbackQuery, callback_data: ImageCb, state: FSMContext, repo: Repo, llm: LLMService) -> None:
    data = await state.get_data()
    current = await state.get_state()
    token = callback_data.token
    if not token or data.get("token") != token or current not in {ImageForm.menu.state, ImageForm.choose.state, ImageForm.model.state}:
        await query.answer("菜单已过期，请重新打开 /image。", show_alert=True)
        return
    action, pid = callback_data.action, callback_data.id
    if action == "back":
        await _menu(query, state, repo, token)
    elif action in {"standalone", "responses"} and current == ImageForm.menu.state:
        await _choose(query, state, repo, token, action)
    elif action == "clear" and current == ImageForm.menu.state:
        await repo.clear_image_config()
        await _menu(query, state, repo, token, "✅ 已清除独立图片配置。")
    elif action == "pick" and current == ImageForm.choose.state and data.get("kind") in {"standalone", "responses"}:
        kind = data["kind"]
        provider = await repo.get_provider(pid)
        fmt = await repo.provider_format(pid) if provider else None
        if (provider is None or not provider.enabled
                or data.get("offered", {}).get(str(pid)) != provider.created_at.isoformat()
                or (fmt != "responses" if kind == "responses" else fmt == "anthropic_messages")):
            await query.answer("该 provider 已删除、停用或接口格式不兼容，请返回重新选择。", show_alert=True)
            return
        token = secrets.token_hex(4)
        await state.set_state(ImageForm.model)
        await state.update_data(token=token, provider_id=pid, provider_created=provider.created_at.isoformat())
        names = {m.name for m in await repo.list_models(pid) if m.enabled}
        failed = False
        try:
            names.update(await llm.list_models(provider.base_url, repo.provider_key(provider), fmt))
        except (LLMError, ValueError):
            failed = True
        valid = []
        for name in sorted(names):
            try:
                if Repo._image_model_id(name) == name:
                    valid.append(name)
            except (ValueError, TypeError):
                continue
        # Fetch can outlive this menu: do not replace a newer administrator action.
        latest = await state.get_data()
        if await state.get_state() != ImageForm.model.state or latest.get("token") != token:
            await query.answer("菜单已过期，请重新打开 /image。", show_alert=True)
            return
        await state.update_data(model_names=valid, model_fetch_failed=failed)
        if not await _model_page(query, state, repo, 0):
            await _menu(query, state, repo, token, "⚠️ 该 provider 已不可用，请重新选择。")
    elif action == "page" and current == ImageForm.model.state:
        # Accept only the navigation buttons actually present on this page.
        page = data.get("model_page")
        if type(page) is not int or abs(pid - page) != 1 or not await _model_page(query, state, repo, pid):
            await query.answer("页面已失效，请重新选择 provider。", show_alert=True)
            return
    elif action == "model" and current == ImageForm.model.state:
        offered = data.get("offered_models")
        provider_id, kind = data.get("provider_id"), data.get("kind")
        if (not isinstance(offered, list) or not 0 <= pid < len(offered)
                or type(provider_id) is not int or kind not in {"standalone", "responses"}):
            await query.answer("菜单已过期，请重新打开 /image。", show_alert=True)
            return
        choice = offered[pid]
        provider = await repo.get_provider(provider_id)
        fmt = await repo.provider_format(provider_id) if provider else None
        if (provider is None or not provider.enabled
                or data.get("provider_created") != provider.created_at.isoformat()
                or (fmt != "responses" if kind == "responses" else fmt == "anthropic_messages")):
            await query.answer("该 provider 已删除、停用或接口格式不兼容，请重新选择。", show_alert=True)
            return
        # The selected name is from this menu's snapshot, not callback data.
        # Remote models need not be enabled or inserted in the chat model table.
        try:
            if kind == "responses":
                await repo.set_responses_image_model(provider_id, choice)
            else:
                await repo.set_image_config(provider_id, choice)
        except ValueError:
            await query.answer("该 provider 或模型已不可用，请重新选择。", show_alert=True)
            return
        await _menu(query, state, repo, token, "✅ 图片模型已保存。")
    elif action == "default" and current == ImageForm.model.state and data.get("kind") == "responses" and data.get("provider_id") == pid:
        try:
            provider = await repo.get_provider(pid)
            if provider is None or data.get("provider_created") != provider.created_at.isoformat():
                raise ValueError("provider replaced")
            await repo.set_responses_image_model(pid, None)
        except ValueError:
            await state.set_state(ImageForm.menu)
            await query.answer("该 provider 已删除、停用或接口格式不兼容，请重新选择。", show_alert=True)
            return
        await _menu(query, state, repo, token, "✅ 已设为服务默认。")
    else:
        await query.answer("菜单已过期，请重新打开 /image。", show_alert=True)
        return
    await query.answer()


async def on_image_model(message: Message, state: FSMContext, repo: Repo) -> None:
    data = await state.get_data()
    pid, kind, token = data.get("provider_id"), data.get("kind"), data.get("token")
    if type(pid) is not int or kind not in {"standalone", "responses"} or not token:
        await state.clear()
        await message.reply("操作已过期，请重新打开 /image。")
        return
    model = (message.text or "").strip()
    try:
        Repo._image_model_id(model)
    except ValueError:
        await message.reply("请输入 1–128 个字符的模型 ID，不得包含空白或控制字符。")
        return
    try:
        provider = await repo.get_provider(pid)
        if provider is None or data.get("provider_created") != provider.created_at.isoformat():
            raise ValueError("provider replaced")
        if kind == "responses":
            await repo.set_responses_image_model(pid, model)
        else:
            await repo.set_image_config(pid, model)
    except ValueError:
        await _menu(message, state, repo, token, "⚠️ 该 provider 已删除、停用或接口格式不兼容，请重新选择。")
        return
    await _menu(message, state, repo, token, "✅ 图片模型已保存。")


def build() -> Router:
    router = Router(name="admin_image")
    flags = {"admin": True, "private_only": True}
    router.message.register(cmd_image, Command("image"), flags=flags)
    router.callback_query.register(on_image_button, ImageCb.filter(), flags=flags)
    router.message.register(on_image_model, StateFilter(ImageForm.model), F.text, ~F.text.startswith("/"), flags=flags)
    return router
