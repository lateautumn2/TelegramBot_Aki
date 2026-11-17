import base64
import json

import httpx
import openai
import pytest
from aiogram.methods import SendPhoto
from aiogram.types import Message
from datetime import datetime

from bot.db.repo import ActiveModel
from bot.services.llm import GeneratedImage, LLMError, LLMService
from bot.services.settings import BotSettings
from helpers import BOT_USER, OWNER, chat_for

ACTIVE = ActiveModel(model_id=1, model="gpt-4.1", provider_id=1, provider_name="relay", base_url="https://relay.example/v1", api_key="test-key")


def completion(call):
    return {"id": "c", "object": "chat.completion", "created": 0, "model": "gpt-4.1", "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]}, "finish_reason": "tool_calls"}]}


def tool_call(arguments):
    return {"id": "call_1", "type": "function", "function": {"name": "generate_image", "arguments": arguments}}


def make_service(handler):
    service = LLMService()
    client = openai.AsyncOpenAI(base_url=ACTIVE.base_url, api_key=ACTIVE.api_key, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), max_retries=0)
    service._clients[(ACTIVE.base_url, ACTIVE.api_key)] = client
    return service


@pytest.mark.skip(reason="独立图片模型功能已按需求移除")
@pytest.mark.parametrize("stream", [False, True])
async def test_official_image_tool_nonstream_and_stream(stream):
    requests = []
    arguments = json.dumps({"prompt": "a cat"})

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/chat/completions"):
            assert json.loads(request.content)["tools"][0]["function"]["name"] == "generate_image"
            if not stream:
                return httpx.Response(200, json=completion(tool_call(arguments)))
            def chunk(delta):
                return {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "gpt-4.1", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
            chunks = [chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "generate_image", "arguments": arguments[:5]}}]}), chunk({"tool_calls": [{"index": 0, "function": {"arguments": arguments[5:]}}]})]
            body = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})
        assert request.url.path == "/v1/images/generations"
        assert json.loads(request.content)["model"] == "gpt-image-1"
        return httpx.Response(200, json={"created": 0, "data": [{"b64_json": base64.b64encode(b"png-data").decode()}]})

    service = make_service(handler)
    items = [item async for item in service.chat(ACTIVE, [{"role": "user", "content": "draw a cat"}], BotSettings(stream=stream, image_model="gpt-image-1"))]
    assert items[0] == "正在生成图片，请稍候。"
    assert items[1] == GeneratedImage(b"png-data", "a cat")
    assert len(requests) == 2
    await service.close()


@pytest.mark.skip(reason="独立图片模型功能已按需求移除")
async def test_invalid_tool_arguments_do_not_generate():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=completion(tool_call("not json")))
    service = make_service(handler)
    with pytest.raises(LLMError, match="图片生成请求无效"):
        _ = [x async for x in service.chat(ACTIVE, [], BotSettings(stream=False, image_model="gpt-image-1"))]
    assert len(requests) == 1
    await service.close()


@pytest.mark.skip(reason="独立图片模型功能已按需求移除")
async def test_image_error_is_not_retried_and_warns_about_cost():
    requests = []
    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json=completion(tool_call('{"prompt":"cat"}')))
        return httpx.Response(500, json={"error": {"message": "failed"}})
    service = make_service(handler)
    with pytest.raises(LLMError, match="可能已计费"):
        _ = [x async for x in service.chat(ACTIVE, [], BotSettings(stream=False, image_model="gpt-image-1"))]
    assert len(requests) == 2
    await service.close()


async def test_bot_sends_generated_image_and_remembers_it(h):
    async def chat(active, messages, settings):
        yield "正在生成图片，请稍候。"
        yield GeneratedImage(b"image bytes", "a cat")
    h.llm.chat = chat
    original = h.session.make_request
    async def request(bot, method, timeout=None):
        if isinstance(method, SendPhoto):
            h.session.requests.append(method)
            return Message(message_id=12345, date=datetime.now(), chat=chat_for(method.chat_id), from_user=BOT_USER)
        return await original(bot, method, timeout)
    h.session.make_request = request
    await h.send(OWNER, "画猫")
    photos = h.session.of(SendPhoto)
    assert len(photos) == 1 and photos[0].photo.data == b"image bytes"
    session = await h.repo.get_or_create_session(f"p:{OWNER}", 60)
    history = await h.repo.load_history(session.id, 20)
    assert "已生成图片" in history[-1][1] and "a cat" in history[-1][1]


@pytest.mark.skip(reason="独立图片模型功能已按需求移除")
async def test_relay_image_url_is_forwarded_without_downloading():
    requests = []
    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json=completion(tool_call('{"prompt":"cat"}')))
        return httpx.Response(200, json={"created": 0, "data": [{"url": "https://cdn.example/cat.png"}]})
    service = make_service(handler)
    items = [x async for x in service.chat(ACTIVE, [], BotSettings(stream=False, image_model="custom-image"))]
    assert items[-1] == GeneratedImage("https://cdn.example/cat.png", "cat")
    assert json.loads(requests[-1].content)["model"] == "custom-image"
    assert len(requests) == 2
    await service.close()


async def test_tool_disabled_by_default():
    def handler(request):
        assert "tools" not in json.loads(request.content)
        return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 0, "model": "m", "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}]})
    service = make_service(handler)
    assert [x async for x in service.chat(ACTIVE, [], BotSettings(stream=False))] == ["hello"]
    await service.close()
