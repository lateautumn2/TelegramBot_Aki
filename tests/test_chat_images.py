import base64
import json

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage, SendMessage, SendPhoto
from aiogram.types import Message
from datetime import datetime

from bot.services.llm import GeneratedImage, LLMError
from bot.services.settings import BotSettings
from helpers import BOT_USER, OWNER, chat_for
from test_image_generation import ACTIVE, make_service


def response(message):
    return {"id": "c", "object": "chat.completion", "created": 0, "model": "m", "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": "stop"}]}


@pytest.mark.parametrize("stream", [False, True])
async def test_chat_images_in_response_with_optional_modalities(stream):
    url = "data:image/png;base64," + base64.b64encode(b"image bytes").decode()
    requests = []
    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        assert body["modalities"] == ["image", "text"]
        assert "tools" not in body
        if not stream:
            return httpx.Response(200, json=response({"content": "完成", "images": [{"type": "image_url", "image_url": {"url": url}}]}))
        chunks = [{"content": "完成", "images": [{"index": 0, "image_url": {"url": url[:18]}}]}, {"images": [{"index": 0, "image_url": {"url": url[18:]}}]}]
        data = "".join("data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [{"index": 0, "delta": x, "finish_reason": None}]}) + "\n\n" for x in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, text=data, headers={"content-type": "text/event-stream"})
    service = make_service(handler)
    items = [x async for x in service.chat(ACTIVE, [], BotSettings(stream=stream, chat_image_output=True))]
    assert items == ["完成", GeneratedImage(b"image bytes", "")]
    assert len(requests) == 1 and requests[0].url.path.endswith("/chat/completions")
    await service.close()


async def test_chat_markdown_image_stream_is_not_leaked_as_text():
    url = "data:image/png;base64," + base64.b64encode(b"image bytes").decode()
    chunks = ["看", "!", "[图](data:ima", url[len("data:ima"):], ")", "完成"]
    def handler(request):
        assert "modalities" not in json.loads(request.content)
        data = "".join("data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [{"index": 0, "delta": {"content": x}, "finish_reason": None}]}) + "\n\n" for x in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, text=data, headers={"content-type": "text/event-stream"})
    service = make_service(handler)
    items = [x async for x in service.chat(ACTIVE, [], BotSettings(stream=True))]
    assert items == ["看", GeneratedImage(b"image bytes", ""), "完成"]
    await service.close()


async def test_content_array_and_multiple_images():
    payload = {"content": [{"type": "text", "text": "两张"}, {"type": "image_url", "image_url": {"url": "https://cdn.example/a.png"}}, {"type": "image_url", "image_url": {"url": "https://cdn.example/b.png"}}]}
    service = make_service(lambda request: httpx.Response(200, json=response(payload)))
    items = [x async for x in service.chat(ACTIVE, [], BotSettings(stream=False))]
    assert items == ["两张", GeneratedImage("https://cdn.example/a.png", ""), GeneratedImage("https://cdn.example/b.png", "")]
    await service.close()


async def test_direct_image_wins_over_tool_call():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=response({"content": None, "images": [{"image_url": {"url": "https://cdn.example/image.png"}}], "tool_calls": [{"id": "t", "type": "function", "function": {"name": "generate_image", "arguments": '{"prompt":"cat"}'}}]}))
    service = make_service(handler)
    items = [x async for x in service.chat(ACTIVE, [], BotSettings(stream=False))]
    assert items == [GeneratedImage("https://cdn.example/image.png", "")]
    assert len(requests) == 1
    await service.close()


async def test_bad_data_url_is_not_output():
    service = make_service(lambda request: httpx.Response(200, json=response({"content": "![x](data:image/png;base64,not-valid!)"})))
    with pytest.raises(LLMError, match="编码无效"):
        _ = [x async for x in service.chat(ACTIVE, [], BotSettings(stream=False))]
    await service.close()


async def test_bot_sends_multiple_chat_images(h):
    async def chat(active, messages, settings):
        yield GeneratedImage(b"first", "")
        yield GeneratedImage("https://cdn.example/second.png", "")
    h.llm.chat = chat
    original = h.session.make_request
    async def request(bot, method, timeout=None):
        if isinstance(method, SendPhoto):
            h.session.requests.append(method)
            return Message(message_id=12340 + len(h.session.of(SendPhoto)), date=datetime.now(), chat=chat_for(method.chat_id), from_user=BOT_USER)
        return await original(bot, method, timeout)
    h.session.make_request = request
    await h.send(OWNER, "画两张")
    photos = h.session.of(SendPhoto)
    assert len(photos) == 2
    assert photos[0].photo.data == b"first"
    assert photos[1].photo == "https://cdn.example/second.png"
    assert photos[0].caption == "图片已生成。"
    assert photos[1].caption is None
    assert not h.session.of(SendMessage)


def mock_photos(h, *, fail=False, parse_error=False):
    original = h.session.make_request

    async def request(bot, method, timeout=None):
        if isinstance(method, SendPhoto):
            h.session.requests.append(method)
            if fail or (parse_error and method.parse_mode is not None):
                message = "can't parse entities" if parse_error and not fail else "photo failed"
                raise TelegramBadRequest(method=method, message=message)
            return Message(
                message_id=12340 + len(h.session.of(SendPhoto)), date=datetime.now(),
                chat=chat_for(method.chat_id), from_user=BOT_USER,
            )
        return await original(bot, method, timeout)

    h.session.make_request = request


async def test_photo_and_text_are_one_message(h):
    async def chat(active, messages, settings):
        yield "山水画**生成好了**。"
        yield GeneratedImage(b"image", "")
    h.llm.chat = chat
    mock_photos(h)
    await h.send(OWNER, "画山水")
    assert h.session.of(SendPhoto)[0].caption == "山水画<b>生成好了</b>。"
    assert not h.session.of(SendMessage)


async def test_group_stream_preview_removed_only_after_photo(h):
    from bot.services.acl import Kind
    from helpers import GROUP, MEMBER

    async def chat(active, messages, settings):
        yield "图片生成好了。"
        yield GeneratedImage(b"image", "")
    h.llm.chat = chat
    mock_photos(h)
    await h.acl.add(Kind.CHAT, GROUP)
    await h.send(MEMBER, "@testbot 画山水", GROUP)
    photo = h.session.of(SendPhoto)[0]
    assert photo.caption == "图片生成好了。"
    assert len(h.session.of(SendMessage)) == 1
    assert len(h.session.of(DeleteMessage)) == 1
    assert h.session.requests.index(photo) < h.session.requests.index(h.session.of(DeleteMessage)[0])


async def test_long_photo_caption_preserves_remaining_text(h):
    text = "甲" * 1100
    async def chat(active, messages, settings):
        yield text
        yield GeneratedImage(b"image", "")
    h.llm.chat = chat
    mock_photos(h)
    await h.send(OWNER, "画图")
    caption = h.session.of(SendPhoto)[0].caption
    assert len(caption.encode("utf-16-le")) // 2 <= 1024
    assert caption + "".join(h.texts()) == text


async def test_photo_failure_keeps_text_and_reports_error(h):
    async def chat(active, messages, settings):
        yield "这是生成结果"
        yield GeneratedImage(b"image", "")
    h.llm.chat = chat
    mock_photos(h, fail=True)
    await h.send(OWNER, "画图")
    assert h.texts()[0] == "这是生成结果"
    assert "发送到 Telegram 失败" in h.texts()[-1]


async def test_photo_caption_parse_error_falls_back_to_plain_text(h):
    async def chat(active, messages, settings):
        yield "**说明**"
        yield GeneratedImage(b"image", "")
    h.llm.chat = chat
    mock_photos(h, parse_error=True)
    await h.send(OWNER, "画图")
    attempts = h.session.of(SendPhoto)
    assert len(attempts) == 2
    assert attempts[1].caption == "**说明**" and attempts[1].parse_mode is None
    assert not h.session.of(SendMessage)
