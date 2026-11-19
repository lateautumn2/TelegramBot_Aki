"""Explicit image edits use one Telegram image and never send conversation history."""

import asyncio

from aiogram.methods import SendMessageDraft, SendPhoto
from aiogram.types import Chat, Document, MessageEntity, MessageGenerationStopped, PhotoSize

from bot.services.acl import Kind
from bot.services.llm import GeneratedImage
from helpers import BOT_USER, GROUP, MEMBER, OWNER
from test_attachments import PNG
from test_direct_image_chat import fake_image_model, install_photo_sender
from test_image_generation import ACTIVE
from test_message_queue import cancel_tasks


def photo(file_id="photo"):
    return PhotoSize(file_id=file_id, file_unique_id=file_id, width=10, height=10, file_size=len(PNG))


async def test_edit_direct_photo_and_reply_photo(h, monkeypatch):
    h.repo.get_image_model = fake_image_model
    await install_photo_sender(h)
    downloads, calls = [], []

    async def download(file, destination):
        downloads.append(file)
        destination.write(PNG)

    async def edit(active, prompt, image, mime_type, settings):
        calls.append((active.model, prompt, image, mime_type))
        yield GeneratedImage(b"edited", prompt)

    monkeypatch.setattr(h.bot, "download", download)
    h.llm.edit_image = edit
    msg = h.message(OWNER, "", photo=[photo("direct")], caption="改图：变蓝").model_copy(update={"text": None})
    await h._feed(message=msg)
    quoted = h.message(MEMBER, "", photo=[photo("quoted")], caption="秘密引用文字").model_copy(update={"text": None, "from_user": BOT_USER})
    await h.send(OWNER, "改图: 变红", reply_to_message=quoted)
    assert downloads == ["direct", "quoted"]
    assert calls == [(ACTIVE.model, "变蓝", PNG, "image/png"), (ACTIVE.model, "变红", PNG, "image/png")]
    assert not h.llm.calls
    assert len(h.session.of(SendPhoto)) == 2
    assert h.session.of(SendPhoto)[-1].photo.data == b"edited"
    session = await h.repo.get_or_create_session(f"p:{OWNER}", 60)
    history = await h.repo.load_history(session.id, 20)
    assert "秘密引用文字" not in str(history)
    assert "image/png;base64" not in str(history)


async def test_edit_prefers_attached_image_over_reply(h, monkeypatch):
    h.repo.get_image_model = fake_image_model
    await install_photo_sender(h)
    downloads = []

    async def download(file, destination):
        downloads.append(file)
        destination.write(PNG)

    async def edit(active, prompt, image, mime_type, settings):
        yield GeneratedImage(b"edited", prompt)

    monkeypatch.setattr(h.bot, "download", download)
    h.llm.edit_image = edit
    quoted = h.message(MEMBER, "", photo=[photo("quoted")]).model_copy(update={"text": None})
    msg = h.message(OWNER, "", photo=[photo("direct")], caption="改图：改色", reply_to_message=quoted).model_copy(update={"text": None})
    await h._feed(message=msg)
    assert downloads == ["direct"]


async def test_edit_requires_prompt_image_and_supported_attachment(h, monkeypatch):
    h.repo.get_image_model = fake_image_model
    async def download(file, destination):
        destination.write(b"not an image")
    monkeypatch.setattr(h.bot, "download", download)
    await h.send(OWNER, "改图：")
    assert "填写修改描述" in h.last_text()
    await h.send(OWNER, "改图：变蓝")
    assert "附上一张图片" in h.last_text()
    doc = Document(file_id="doc", file_unique_id="d", file_name="a.txt")
    msg = h.message(OWNER, "", document=doc, caption="改图：变蓝").model_copy(update={"text": None})
    await h._feed(message=msg)
    assert "仅支持 JPG" in h.last_text()
    msg = h.message(OWNER, "", photo=[photo()], caption="改图：变蓝", media_group_id="album").model_copy(update={"text": None})
    await h._feed(message=msg)
    assert "相册" in h.last_text()
    assert not h.llm.calls


async def test_edit_group_reply_with_mention(h, monkeypatch):
    h.repo.get_image_model = fake_image_model
    await h.acl.add(Kind.CHAT, GROUP)
    await install_photo_sender(h)
    prompts = []
    async def download(file, destination):
        destination.write(PNG)
    async def edit(active, prompt, image, mime_type, settings):
        prompts.append(prompt)
        yield GeneratedImage(b"edited", prompt)
    monkeypatch.setattr(h.bot, "download", download)
    h.llm.edit_image = edit
    quoted = h.message(MEMBER, "", GROUP, photo=[photo()]).model_copy(update={"text": None})
    await h.send(MEMBER, "@testbot 改图：换背景", GROUP, reply_to_message=quoted,
                 entities=[MessageEntity(type="mention", offset=0, length=8)])
    assert prompts == ["换背景"]


async def test_edit_uses_same_scope_queue(h, monkeypatch):
    h.repo.get_image_model = fake_image_model
    await install_photo_sender(h)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def download(file, destination):
        destination.write(PNG)
    async def edit(active, prompt, image, mime_type, settings):
        calls.append(prompt)
        if prompt == "first":
            started.set()
            await release.wait()
        yield GeneratedImage(b"edited", prompt)
    monkeypatch.setattr(h.bot, "download", download)
    h.llm.edit_image = edit
    quoted = h.message(MEMBER, "", photo=[photo()]).model_copy(update={"text": None})
    first = asyncio.create_task(h.send(OWNER, "改图：first", reply_to_message=quoted))
    second = None
    try:
        await asyncio.wait_for(started.wait(), 2)
        second = asyncio.create_task(h.send(OWNER, "改图：second", reply_to_message=quoted))
        await asyncio.sleep(0)
        assert calls == ["first"]
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        assert calls == ["first", "second"]
    finally:
        release.set()
        await cancel_tasks(*(task for task in (first, second) if task is not None))


async def test_stopped_edit_continues_queue(h, monkeypatch):
    h.repo.get_image_model = fake_image_model
    await install_photo_sender(h)
    started = asyncio.Event()
    calls = []

    async def download(file, destination):
        destination.write(PNG)

    async def edit(active, prompt, image, mime_type, settings):
        calls.append(prompt)
        if prompt == "first":
            started.set()
            await asyncio.Event().wait()
        yield GeneratedImage(b"edited", prompt)

    monkeypatch.setattr(h.bot, "download", download)
    h.llm.edit_image = edit
    quoted = h.message(MEMBER, "", photo=[photo()]).model_copy(update={"text": None})
    first = asyncio.create_task(h.send(OWNER, "改图：first", reply_to_message=quoted))
    second = None
    try:
        await asyncio.wait_for(started.wait(), 2)
        draft = h.session.of(SendMessageDraft)[-1]
        second = asyncio.create_task(h.send(OWNER, "改图：second", reply_to_message=quoted))
        await h._feed(stopped_message_generation=MessageGenerationStopped(
            chat=Chat(id=OWNER, type="private"), draft_id=draft.draft_id
        ))
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        assert calls == ["first", "second"]
        assert any("仍可能完成并产生费用" in text for text in h.texts())
        assert len(h.session.of(SendPhoto)) == 1
    finally:
        await cancel_tasks(*(task for task in (first, second) if task is not None))
