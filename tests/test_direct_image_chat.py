"""Routing and delivery of explicit image requests, using fake Telegram and services."""

import asyncio
from datetime import datetime

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessageDraft, SendPhoto
from aiogram.types import Chat, Message, MessageGenerationStopped, PhotoSize

from bot.services.acl import Kind
from bot.services.llm import GeneratedImage
from helpers import BOT_USER, GROUP, MEMBER, OWNER, chat_for
from test_image_config import buttons
from test_image_generation import ACTIVE
from test_message_queue import cancel_tasks


async def fake_image_model():
    return ACTIVE


async def install_photo_sender(h):
    original = h.session.make_request

    async def request(bot, method, timeout=None):
        if isinstance(method, SendPhoto):
            h.session.requests.append(method)
            return Message(message_id=12345, date=datetime.now(), chat=chat_for(method.chat_id), from_user=BOT_USER)
        return await original(bot, method, timeout)

    h.session.make_request = request


async def test_image_configuration_and_route_in_full_dispatcher(h):
    await install_photo_sender(h)
    provider, _ = (await h.repo.list_providers())[0]
    prompts = []

    async def generate(active, prompt, settings):
        prompts.append((active.model, prompt))
        yield GeneratedImage(b"image bytes", prompt)

    h.llm.generate_image = generate
    await h.send(OWNER, "/image")
    await h.click(OWNER, buttons(h)["🖼 配置独立图片"])
    await h.click(OWNER, buttons(h)[provider.name])
    await h.send(OWNER, "image-only-model")
    await h.send(OWNER, "画图：星空")
    assert prompts == [("image-only-model", "星空")]
    assert not h.llm.calls
    assert len(h.session.of(SendPhoto)) == 1


async def test_direct_image_prefix_isolated_from_chat_and_quotes(h):
    h.repo.get_image_model = fake_image_model
    await install_photo_sender(h)
    calls = []

    async def generate(active, prompt, settings):
        calls.append((active.model, prompt))
        yield GeneratedImage(b"image bytes", prompt)

    h.llm.generate_image = generate
    quoted = h.message(MEMBER, "过去的引用不应发送")
    await h.send(OWNER, "画图： 一只猫", reply_to_message=quoted)
    assert calls == [(ACTIVE.model, "一只猫")]
    assert not h.llm.calls
    assert h.session.of(SendPhoto)[-1].photo.data == b"image bytes"
    session = await h.repo.get_or_create_session(f"p:{OWNER}", 60)
    history = await h.repo.load_history(session.id, 20)
    assert history[-2][1] == "画图： 一只猫"
    assert "已生成图片" in history[-1][1]


async def test_responses_tool_model_loaded_from_current_provider(h):
    active = await h.repo.get_active_model()
    await h.repo.set_provider_format(active.provider_id, "responses")
    await h.repo.set_responses_image_model(active.provider_id, "tool-image-model")
    observed = []

    async def chat(active, messages, settings):
        observed.append((active.model, settings.responses_image_model))
        yield "ok"

    h.llm.chat = chat
    await h.send(OWNER, "生成一张猫的图片")
    assert observed == [(active.model, "tool-image-model")]
    await h.repo.set_responses_image_model(active.provider_id, None)
    await h.send(OWNER, "生成一张狗的图片")
    assert observed[-1] == (active.model, None)


async def test_direct_image_group_prefix_and_empty(h):
    h.repo.get_image_model = fake_image_model
    await install_photo_sender(h)
    calls = []

    async def generate(active, prompt, settings):
        calls.append(prompt)
        yield GeneratedImage(b"image bytes", prompt)

    h.llm.generate_image = generate
    await h.acl.add(Kind.CHAT, GROUP)
    await h.send(MEMBER, "@testbot 画图: sunset", GROUP)
    assert calls == ["sunset"]
    await h.send(OWNER, "画图：  ")
    assert "填写画面描述" in h.last_text()
    assert calls == ["sunset"]


async def test_direct_image_rejects_attachments_and_missing_config(h):
    photo = PhotoSize(file_id="p", file_unique_id="u", width=10, height=10)
    msg = h.message(OWNER, "", photo=[photo], caption="画图：改成蓝色").model_copy(update={"text": None})
    await h._feed(message=msg)
    assert "不支持附件" in h.last_text()
    await h.send(OWNER, "画图：一只猫")
    assert "未配置或已失效" in h.last_text()
    assert not h.llm.calls


async def test_direct_image_uses_same_scope_queue(h):
    h.repo.get_image_model = fake_image_model
    await install_photo_sender(h)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def generate(active, prompt, settings):
        calls.append(prompt)
        if prompt == "first":
            started.set()
            await release.wait()
        yield GeneratedImage(b"image bytes", prompt)

    h.llm.generate_image = generate
    first = asyncio.create_task(h.send(OWNER, "画图：first"))
    await started.wait()
    second = asyncio.create_task(h.send(OWNER, "画图：second"))
    await asyncio.sleep(0)
    assert calls == ["first"]
    release.set()
    await asyncio.gather(first, second)
    assert calls == ["first", "second"]


async def test_direct_image_stop_allows_next_request(h):
    h.repo.get_image_model = fake_image_model
    await install_photo_sender(h)
    started = asyncio.Event()
    calls = []

    async def generate(active, prompt, settings):
        calls.append(prompt)
        if prompt == "first":
            started.set()
            await asyncio.Event().wait()
        yield GeneratedImage(b"image bytes", prompt)

    h.llm.generate_image = generate
    first = asyncio.create_task(h.send(OWNER, "画图：first"))
    second = None
    try:
        await asyncio.wait_for(started.wait(), 2)
        draft = h.session.of(SendMessageDraft)[-1]
        second = asyncio.create_task(h.send(OWNER, "画图：second"))
        await h._feed(stopped_message_generation=MessageGenerationStopped(
            chat=Chat(id=OWNER, type="private"), draft_id=draft.draft_id
        ))
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        assert calls == ["first", "second"]
        assert any("仍可能完成并产生费用" in text for text in h.texts())
        assert len(h.session.of(SendPhoto)) == 1
    finally:
        await cancel_tasks(*(task for task in (first, second) if task is not None))


async def test_direct_image_delivery_failure_warns_about_charge(h):
    h.repo.get_image_model = fake_image_model
    original = h.session.make_request

    async def request(bot, method, timeout=None):
        if isinstance(method, SendPhoto):
            raise TelegramBadRequest(method=method, message="delivery failed")
        return await original(bot, method, timeout)

    async def generate(active, prompt, settings):
        yield GeneratedImage(b"image bytes", prompt)

    h.session.make_request = request
    h.llm.generate_image = generate
    await h.send(OWNER, "画图：一只猫")
    assert "发送到 Telegram 失败" in h.last_text()
    assert "可能已计费" in h.last_text()
