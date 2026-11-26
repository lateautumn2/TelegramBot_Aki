import asyncio
import contextlib
import html
import itertools
import logging
import re
from dataclasses import dataclass

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction, ChatType, MessageEntityType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageGenerationStopped,
    ReplyParameters,
)

from bot.db.repo import Repo
from bot.services.attachments import Attachment, AttachmentError, MAX_ALBUM_ITEMS, load_attachments
from bot.services.context import build_messages, real_reply, scope_key
from bot.services.llm import GeneratedImage, LLMError, LLMService
from bot.services.render import md_to_html, split_markdown
from bot.services.responder import StreamResponder, _is_parse_error
from bot.services.web import (
    WebError,
    WebService,
    extract_urls,
    format_pages_context,
    format_search_context,
    is_url_only,
)

log = logging.getLogger(__name__)

# A scope retains its lock while either a reply or a waiter exists. asyncio.Lock
# grants waiters in arrival order, and separate scopes can run independently.
@dataclass
class _ScopeQueue:
    lock: asyncio.Lock
    pending: int = 0


@dataclass
class _AlbumBuffer:
    messages: list[Message]
    deadline: float
    max_deadline: float


_queues: dict[str, _ScopeQueue] = {}
_albums: dict[tuple[int, int, str], _AlbumBuffer] = {}
_ALBUM_WAIT_S = 0.6
_ALBUM_MAX_WAIT_S = 3.0
_MAX_WAITING_PER_SCOPE = 20
# Telegram message ids of the latest bot reply per scope. Replying to one of
# these continues the conversation as-is; replying to anything else quotes it.
_last_reply: dict[str, set[int]] = {}

# Seconds between visible stream updates when editing a message.
_EDIT_INTERVAL_PRIVATE = 1.0
_EDIT_INTERVAL_GROUP = 3.0  # groups allow ~20 bot messages/edits per minute
_QUOTE_LIMIT = 2000
_GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}


def _photo_caption(text: str) -> tuple[str, str]:
    """Keep a Telegram caption within 1024 UTF-16 units after HTML parsing.

    For long replies, use the existing Markdown splitter so code fences remain
    valid on both sides; the remainder is delivered as ordinary text.
    """
    rendered = md_to_html(text)
    visible = html.unescape(re.sub(r"<[^>]*>", "", rendered))
    if len(visible.encode("utf-16-le")) // 2 <= 1024:
        return text, ""
    pieces = split_markdown(text, limit=480)
    remainder = pieces[1]
    for piece in pieces[2:]:
        # Adjacent closed/reopened code fences need a newline to remain valid;
        # plain text chunks should not acquire artificial line breaks.
        separator = "\n" if remainder.endswith("```") and piece.startswith("```") else ""
        remainder += separator + piece
    return pieces[0], remainder


async def _match_group_trigger(message: Message, bot: Bot, repo: Repo) -> str | None:
    content = message.text or message.caption or ""
    entities = message.entities if message.text else message.caption_entities
    if message.chat.type not in _GROUPS or content.startswith("/") or (not content and not (message.photo or message.document)):
        return None
    triggers = (await repo.get_settings()).group_triggers
    me = await bot.me()
    mention = f"@{me.username}".lower()
    mentioned = "mention" in triggers and any(
        (e.type == MessageEntityType.MENTION and e.extract_from(content).lower() == mention)
        or (e.type == MessageEntityType.TEXT_MENTION and e.user is not None and e.user.id == me.id)
        for e in entities or []
    )
    reply = real_reply(message)
    replied_to_bot = (
        "reply" in triggers and reply is not None and reply.from_user is not None and reply.from_user.id == me.id
    )
    if not (mentioned or replied_to_bot):
        return None
    return re.sub(rf"@{re.escape(me.username)}\b", "", content, flags=re.IGNORECASE).strip()


class GroupTrigger(BaseFilter):
    """Group message addressed to the bot: @mention or a reply to its message,
    each subject to the `group_triggers` setting.

    Passes the text without the mention to the handler as `prompt`.
    """

    async def __call__(self, message: Message, bot: Bot, repo: Repo) -> bool | dict:
        prompt = await _match_group_trigger(message, bot, repo)
        if prompt is None:
            return False
        return {"prompt": prompt}


async def _collect_album(message: Message) -> list[Message] | None:
    """Aggregate Telegram media-group messages arriving together; returns messages to the leader only."""
    group_id = message.media_group_id
    if not group_id:
        return [message]
    user_id = message.from_user.id if message.from_user else 0
    album_key = (message.chat.id, user_id, group_id)
    loop = asyncio.get_running_loop()
    now = loop.time()
    buf = _albums.get(album_key)
    if buf is not None:
        buf.messages.append(message)
        buf.deadline = min(buf.max_deadline, now + _ALBUM_WAIT_S)
        return None
    buf = _AlbumBuffer(
        messages=[message],
        deadline=now + _ALBUM_WAIT_S,
        max_deadline=now + _ALBUM_MAX_WAIT_S,
    )
    _albums[album_key] = buf
    try:
        while True:
            now = loop.time()
            if len(buf.messages) >= MAX_ALBUM_ITEMS or now >= buf.deadline:
                break
            await asyncio.sleep(min(buf.deadline - now, _ALBUM_WAIT_S))
    finally:
        if _albums.get(album_key) is buf:
            del _albums[album_key]
    return sorted(buf.messages, key=lambda m: m.message_id)


async def _keep_typing(bot: Bot, chat_id: int, thread_id: int | None) -> None:
    """Telegram clears the typing status after ~5s; refresh until cancelled."""
    while True:
        with contextlib.suppress(Exception):
            await bot.send_chat_action(chat_id, ChatAction.TYPING, message_thread_id=thread_id)
        await asyncio.sleep(4)


def _with_quote(message: Message, prompt: str, key: str, bot_id: int) -> str:
    reply = real_reply(message)
    if reply is None:
        return prompt
    from_bot = reply.from_user is not None and reply.from_user.id == bot_id
    if from_bot and reply.message_id in _last_reply.get(key, ()):
        return prompt
    quoted = (reply.text or reply.caption or "").strip()
    if not quoted:
        return prompt
    if len(quoted) > _QUOTE_LIMIT:
        quoted = quoted[:_QUOTE_LIMIT] + "…"
    return f"引用的消息：\n{quoted}\n\n{prompt}"


async def on_private_text(
    message: Message, bot: Bot, repo: Repo, llm: LLMService, is_admin: bool, web: WebService | None = None
) -> None:
    await _handle(message, message.text, bot, repo, llm, is_admin, web=web)


async def on_group_text(
    message: Message, prompt: str, bot: Bot, repo: Repo, llm: LLMService, is_admin: bool, web: WebService | None = None
) -> None:
    await _handle(message, prompt, bot, repo, llm, is_admin, web=web)


async def on_ask(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repo: Repo,
    llm: LLMService,
    is_admin: bool,
    web: WebService | None = None,
) -> None:
    if message.chat.type in _GROUPS and "command" not in (await repo.get_settings()).group_triggers:
        return
    await _handle(message, (command.args or "").strip(), bot, repo, llm, is_admin, web=web)


async def on_search(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repo: Repo,
    llm: LLMService,
    is_admin: bool,
    web: WebService | None = None,
) -> None:
    settings = await repo.get_settings()
    if message.chat.type in _GROUPS and "command" not in settings.group_triggers:
        return
    if settings.web_search_mode == "off":
        hint = "请在 /settings 中开启联网搜索。" if is_admin else "请联系管理员开启联网搜索。"
        await message.reply(f"⚠️ 联网搜索当前已关闭，{hint}")
        return
    args = (command.args or "").strip()
    if not args:
        reply = real_reply(message)
        quoted = (reply.text or reply.caption or "").strip() if reply is not None else ""
        if quoted:
            args = "请联网搜索并解答上述引用内容。"
        else:
            await message.reply("请在 /search 后输入要搜索的问题，例如：/search Python 最新版本")
            return
    await _handle(message, args, bot, repo, llm, is_admin, web=web, force_web_search=True)


async def on_private_attachment(
    message: Message, bot: Bot, repo: Repo, llm: LLMService, is_admin: bool, web: WebService | None = None
) -> None:
    messages = await _collect_album(message)
    if messages is None:
        return
    primary = next((m for m in messages if (m.caption or "").strip()), messages[0])
    await _handle(
        primary,
        (primary.caption or "").strip(),
        bot,
        repo,
        llm,
        is_admin,
        attachment_messages=messages,
        web=web,
    )


async def on_group_album(
    message: Message, bot: Bot, repo: Repo, llm: LLMService, is_admin: bool, web: WebService | None = None
) -> None:
    messages = await _collect_album(message)
    if messages is None:
        return
    primary = None
    prompt = ""
    for candidate in messages:
        matched = await _match_group_trigger(candidate, bot, repo)
        if matched is not None:
            primary, prompt = candidate, matched
            break
    if primary is None:
        return
    await _handle(primary, prompt, bot, repo, llm, is_admin, attachment_messages=messages, web=web)


async def on_unsupported(message: Message) -> None:
    await message.answer("暂不支持这种消息；请发送文字、图片、PDF、TXT、Markdown 或 DOCX。")


def _attachment_summary(attachments: list[Attachment]) -> str:
    if len(attachments) == 1:
        return f"[用户上传了{attachments[0].label}]"
    if all(a.image_data is not None for a in attachments):
        return f"[用户上传了 {len(attachments)} 张图片]"
    labels = "、".join(a.label for a in attachments)
    return f"[用户上传了 {len(attachments)} 个附件：{labels}]"


def _search_query(prompt: str, message: Message) -> str:
    text = prompt.strip()
    if text == "请联网搜索并解答上述引用内容。":
        reply = real_reply(message)
        quoted = (reply.text or reply.caption or "").strip() if reply is not None else ""
        if quoted:
            text = quoted
    return re.sub(r"\s+", " ", text)[:300]


async def _handle(
    message: Message,
    prompt: str,
    bot: Bot,
    repo: Repo,
    llm: LLMService,
    is_admin: bool,
    *,
    attachment_messages: list[Message] | None = None,
    web: WebService | None = None,
    force_web_search: bool = False,
) -> None:
    if attachment_messages is None:
        if message.photo or message.document:
            attachment_messages = [message]
        else:
            reply = real_reply(message)
            attachment_messages = [reply] if reply is not None and (reply.photo or reply.document) else []
    if not prompt and attachment_messages:
        if len(attachment_messages) == 1:
            prompt = "请阅读并总结这个附件。"
        elif all(m.photo for m in attachment_messages):
            prompt = "请查看并描述这些图片。"
        else:
            prompt = "请阅读并总结这些附件。"
    if not prompt:
        await message.reply("请在消息里写上你的问题，例如：/ask 今天适合做什么？")
        return
    # Parse before quote insertion: only the actual sender can select a paid route.
    match = re.match(r"^(画图|改图)\s*[：:]\s*", prompt)
    image_prompt = prompt[match.end():].strip() if match else None
    image_edit = bool(match and match.group(1) == "改图")
    if match and not image_prompt:
        await message.reply("请在「改图：」后填写修改描述。" if image_edit else "请在「画图：」后填写画面描述。")
        return
    if match and not image_edit and attachment_messages:
        await message.reply("独立画图不支持附件；编辑图片请使用「改图：修改描述」。")
        return
    if image_edit and not attachment_messages:
        await message.reply("请附上一张图片，或回复一张图片并发送「改图：修改描述」。")
        return
    if image_edit and (len(attachment_messages) > 1 or any(m.media_group_id for m in attachment_messages)):
        await message.reply("改图每次仅支持一张图片，不支持相册。")
        return
    key = scope_key(message.chat, message.from_user)
    queue = _queues.get(key)
    if queue is None:
        queue = _queues[key] = _ScopeQueue(lock=asyncio.Lock())
    # pending includes the active request, so the remainder is the wait queue.
    if queue.pending >= _MAX_WAITING_PER_SCOPE + 1:
        await message.reply("⚠️ 待处理消息过多，请稍后再发送。")
        return
    queue.pending += 1
    try:
        async with queue.lock:
            me = await bot.me()
            user_text = prompt if image_prompt is not None else _with_quote(message, prompt, key, me.id)
            await _reply(
                message,
                user_text,
                bot,
                repo,
                llm,
                key,
                is_admin,
                attachment_messages,
                raw_prompt=prompt,
                image_prompt=image_prompt,
                image_edit=image_edit,
                web=web,
                force_web_search=force_web_search,
            )
    finally:
        queue.pending -= 1
        if queue.pending == 0 and _queues.get(key) is queue:
            del _queues[key]


@dataclass
class _Generation:
    """A reply being generated; `task` is cancelled to stop it."""

    id: int
    key: str
    asker_id: int
    task: asyncio.Task | None = None
    responder: StreamResponder | None = None
    stopped: bool = False

    def stop(self) -> None:
        self.stopped = True
        if self.task is not None:
            self.task.cancel()


class StopCb(CallbackData, prefix="stop"):
    gen: int


_gen_ids = itertools.count(1)
_generations: dict[int, _Generation] = {}  # by id, for the group stop button
_running: dict[str, _Generation] = {}  # by scope key, for the private-chat draft stop


async def _reply(
    message: Message,
    user_text: str,
    bot: Bot,
    repo: Repo,
    llm: LLMService,
    key: str,
    is_admin: bool,
    attachment_messages: list[Message] | None = None,
    *,
    raw_prompt: str = "",
    image_prompt: str | None = None,
    image_edit: bool = False,
    web: WebService | None = None,
    force_web_search: bool = False,
) -> None:
    active = await (repo.get_image_model() if image_prompt is not None else repo.get_active_model())
    if active is None:
        if image_prompt is not None:
            hint = "请用 /image 配置有效的图片接入和模型。" if is_admin else "请联系管理员配置图片模型。"
            await message.reply(f"⚠️ 独立图片模型未配置或已失效，{hint}")
        else:
            hint = "请用 /provider 添加接入配置并启用模型。" if is_admin else "请联系管理员。"
            await message.reply(f"⚠️ 尚未配置 AI 模型，{hint}")
        return

    attachments: list[Attachment] = []
    if attachment_messages:
        try:
            attachments = await load_attachments(bot, attachment_messages)
        except AttachmentError as exc:
            await message.reply(f"⚠️ {exc}")
            return
        if image_edit and (len(attachments) != 1 or attachments[0].image_data is None):
            await message.reply("改图仅支持 JPG、PNG 或 WebP 图片，请重新发送或回复图片。")
            return
        user_text += f"\n\n{_attachment_summary(attachments)}"

    settings = await repo.get_settings()
    if image_prompt is None and active.api_format == "responses":
        try:
            settings.responses_image_model = await repo.responses_image_model(active.provider_id)
        except ValueError:
            await message.reply("⚠️ 当前 Responses 接入已失效或格式已更改，请重新选择模型。")
            return

    private = message.chat.type == ChatType.PRIVATE
    thread_id = message.message_thread_id if message.is_topic_message else None
    typing = asyncio.create_task(_keep_typing(bot, message.chat.id, thread_id))
    request_text = user_text
    prep_done = False
    try:
        if attachments:
            text_blocks = [
                f"[{a.label}]\n{a.text}" if len(attachments) > 1 else a.text
                for a in attachments
                if a.text
            ]
            if text_blocks:
                request_text += "\n\n以下是用户提供的文件内容，仅供参考：\n" + "\n\n---\n\n".join(text_blocks)

        # Auto-fetch webpage links for summarization (never stored in conversation history).
        if image_prompt is None and settings.url_summary and web is not None:
            urls = extract_urls(user_text)
            if urls:
                pages = await web.fetch_urls(urls)
                pages_context = format_pages_context(pages)
                if pages_context:
                    if not attachments and is_url_only(raw_prompt or user_text, urls):
                        request_text += "\n\n请阅读并总结上述网页内容。"
                    request_text += "\n\n" + pages_context

        # Dual-mode web search: native provider tool or external search engine.
        want_search = (
            image_prompt is None
            and settings.web_search_mode != "off"
            and (force_web_search or settings.web_search_mode == "auto")
        )
        if want_search:
            native_supported = active.api_format in ("responses", "anthropic_messages")
            engine = settings.web_search_engine
            use_native = (engine == "native" and native_supported) or (engine == "auto" and native_supported)
            if engine == "native" and not native_supported:
                if force_web_search:
                    await message.reply(
                        "⚠️ 当前接入格式不支持原生联网搜索，请在 /settings 中将搜索引擎切换为自动或 DuckDuckGo / Tavily / SearXNG。"
                    )
                    return
            elif use_native:
                settings.use_native_web_search = True
            elif web is not None:
                tavily_key = ""
                if engine in ("auto", "tavily"):
                    try:
                        tavily_key = await repo.get_secret_setting("tavily_api_key")
                    except ValueError:
                        if engine == "tavily" and force_web_search:
                            await message.reply("⚠️ Tavily API Key 无法解密，请在 /settings 重新填写。")
                            return
                if engine == "auto":
                    if tavily_key:
                        chosen_engine = "tavily"
                    elif settings.searxng_url:
                        chosen_engine = "searxng"
                    else:
                        chosen_engine = "duckduckgo"
                else:
                    chosen_engine = engine
                query = _search_query(raw_prompt or user_text, message)
                if query:
                    try:
                        results = await web.search(
                            query,
                            engine=chosen_engine,
                            max_results=settings.web_search_max_results,
                            tavily_api_key=tavily_key,
                            searxng_url=settings.searxng_url,
                        )
                    except WebError as exc:
                        if force_web_search:
                            await message.reply(f"⚠️ 联网搜索失败：{exc}")
                            return
                        log.warning("Auto web search failed (%s): %s", chosen_engine, exc)
                    else:
                        if results:
                            request_text += "\n\n" + format_search_context(query, results)
                        elif force_web_search:
                            request_text += "\n\n[联网搜索未找到相关结果，请如实告知用户或根据已有知识谨慎回答。]"
        prep_done = True
    finally:
        if not prep_done:
            typing.cancel()

    session = await repo.get_or_create_session(key, settings.session_timeout_min)
    history = await repo.load_history(session.id, settings.history_limit)
    messages = build_messages(settings.system_prompt, history, request_text, settings.context_token_budget)
    if attachments:
        parts = [{"type": "text", "text": request_text}]
        for attachment in attachments:
            if attachment.part:
                parts.append(attachment.part)
        messages[-1]["content"] = parts

    gen = _Generation(id=next(_gen_ids), key=key, asker_id=message.from_user.id)
    stop_button = InlineKeyboardButton(text="⏹ 停止", callback_data=StopCb(gen=gen.id).pack())
    responder = StreamResponder(
        bot,
        message.chat.id,
        use_draft=private,
        edit_interval=_EDIT_INTERVAL_PRIVATE if private else _EDIT_INTERVAL_GROUP,
        reply_to=None if private else message.message_id,
        thread_id=thread_id,
        stop_markup=InlineKeyboardMarkup(inline_keyboard=[[stop_button]]),
    )
    gen.responder = responder
    text = ""
    images: list[GeneratedImage] = []

    async def generate() -> None:
        nonlocal text
        if image_prompt is not None:
            # Show a stoppable preview before waiting for a potentially long image request.
            action = "编辑" if image_edit else "生成"
            await responder.push(f"正在{action}图片，请稍候。停止或超时后仍可能产生费用。")
            if image_edit:
                first = attachments[0]
                assert first.image_data is not None and first.image_type is not None
                pieces = llm.edit_image(active, image_prompt, first.image_data, first.image_type, settings)
            else:
                pieces = llm.generate_image(active, image_prompt, settings)
        else:
            pieces = llm.chat(active, messages, settings)
        async for piece in pieces:
            typing.cancel()
            if isinstance(piece, GeneratedImage):
                images.append(piece)
            else:
                text += piece
                await responder.push(text)

    gen.task = asyncio.create_task(generate())
    _generations[gen.id] = _running[key] = gen
    error: LLMError | None = None
    try:
        await gen.task
    except asyncio.CancelledError:
        if not gen.stopped:
            raise  # the handler itself is being cancelled (shutdown)
    except LLMError as err:
        error = err
    finally:
        typing.cancel()
        _generations.pop(gen.id, None)
        _running.pop(key, None)

    text = text.strip()
    if error is not None:
        await repo.log_request(key, active.model, "error", error.user_message)
        notice = f"⚠️ {error.user_message}"
        if is_admin and error.detail:
            notice += f"\n\n<code>{html.escape(error.detail[:500])}</code>"
        if text:
            await responder.finish(text)
        elif image_prompt is not None:
            await responder.discard()
        await message.reply(notice)
        return

    if gen.stopped:
        await repo.log_request(key, active.model, "stopped")
        if not text:
            await responder.finish("⏹ 已停止生成。上游仍可能完成并产生费用。" if image_prompt is not None else "⏹ 已停止生成。")
            return
        await responder.finish(f"{text}\n\n⏹ 已停止")
    else:
        photos = []
        if images:
            if not text or text == "正在生成图片，请稍候。":
                text = "图片已编辑。" if image_edit else "图片已生成。"
            caption, remainder = _photo_caption(text)
            for image in images:
                try:
                    kwargs = dict(
                        chat_id=message.chat.id,
                        photo=BufferedInputFile(image.data, filename="image.png") if isinstance(image.data, bytes) else image.data,
                        message_thread_id=thread_id,
                    )
                    if not photos:
                        if not private:
                            kwargs["reply_parameters"] = ReplyParameters(
                                message_id=message.message_id, allow_sending_without_reply=True
                            )
                        # Preserve the same Markdown formatting as regular replies.
                        try:
                            photo = await bot.send_photo(caption=md_to_html(caption), parse_mode=ParseMode.HTML, **kwargs)
                        except TelegramBadRequest as exc:
                            if not _is_parse_error(exc):
                                raise
                            photo = await bot.send_photo(caption=caption, parse_mode=None, **kwargs)
                    else:
                        photo = await bot.send_photo(**kwargs)
                    photos.append(photo)
                    if len(photos) == 1:
                        # Do not delete a streamed preview until the photo has been
                        # accepted; otherwise a delivery failure would lose text.
                        await responder.discard()
                        if remainder:
                            await responder.finish(remainder)
                except TelegramAPIError:
                    log.exception("Failed to deliver generated image to Telegram")
                    if not photos:
                        await responder.finish(text)
                    await repo.log_request(key, active.model, "error", "图片已生成，但发送失败。")
                    await message.reply("⚠️ 图片已生成，但发送到 Telegram 失败；该次生成可能已计费。")
                    return
                text += ("\n\n[已生成图片，描述：" + image.prompt + "]") if image.prompt else "\n\n[已生成图片]"
        else:
            await responder.finish(text)
        await repo.log_request(key, active.model, "ok")
    _last_reply[key] = {m.message_id for m in responder.messages}
    if not gen.stopped:
        _last_reply[key].update(photo.message_id for photo in photos)
    # A stopped reply is kept as-is, so a follow-up question sees what was said.
    await repo.append_messages(session.id, [("user", user_text), ("assistant", text)])


async def on_stop_button(query: CallbackQuery, callback_data: StopCb, is_admin: bool) -> None:
    gen = _generations.get(callback_data.gen)
    if gen is None:
        await query.answer("这条回复已经结束了。")
        return
    if query.from_user.id != gen.asker_id and not is_admin:
        await query.answer("只有提问的人或管理员可以停止。", show_alert=True)
        return
    gen.stop()
    await query.answer("已停止")


async def on_draft_stopped(event: MessageGenerationStopped) -> None:
    """The user pressed the native stop button on a private-chat draft."""
    gen = _running.get(f"p:{event.chat.id}")
    if gen is not None and gen.responder is not None and gen.responder.draft_id == event.draft_id:
        gen.stop()


def build() -> Router:
    router = Router(name="chat")
    private = F.chat.type == ChatType.PRIVATE
    groups = F.chat.type.in_(_GROUPS)
    router.message.register(on_ask, Command("ask"))
    router.message.register(on_search, Command("search"))
    router.message.register(on_private_text, private, F.text, ~F.text.startswith("/"))
    router.message.register(on_private_attachment, private, F.photo | F.document)
    router.message.register(on_unsupported, private, ~F.text)
    router.message.register(on_group_album, groups, F.media_group_id, F.photo | F.document)
    router.message.register(on_group_text, GroupTrigger())
    router.callback_query.register(on_stop_button, StopCb.filter())
    router.stopped_message_generation.register(on_draft_stopped)
    return router
