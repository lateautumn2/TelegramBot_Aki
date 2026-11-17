import base64
import json
from dataclasses import replace

import httpx
import pytest

from bot.services.attachments import parse_attachment
from bot.services.llm import LLMError, _wants_image
from bot.services.settings import BotSettings
from test_image_generation import ACTIVE, make_service


@pytest.mark.parametrize("stream", [False, True])
async def test_anthropic_messages_and_attachments(stream):
    seen = []
    def handler(request):
        seen.append(request)
        assert request.url.path == "/v1/messages"
        assert request.headers["x-api-key"] == ACTIVE.api_key
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert "authorization" not in request.headers
        body = json.loads(request.content)
        assert body["system"] == "system prompt"
        assert body["max_tokens"] == 4096
        assert [x["type"] for x in body["messages"][0]["content"]] == ["text", "image", "document"]
        assert body["messages"][0]["content"][1]["source"]["media_type"] == "image/png"
        assert body["messages"][0]["content"][2]["source"]["media_type"] == "application/pdf"
        if not stream:
            return httpx.Response(200, json={"content": [{"type": "text", "text": "你好"}]})
        events = [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": "你好"}}, {"type": "message_stop"}]
        return httpx.Response(200, text="".join("event: x\ndata: " + json.dumps(e) + "\n\n" for e in events), headers={"content-type": "text/event-stream"})
    service = make_service(handler)
    active = replace(ACTIVE, api_format="anthropic_messages")
    png = parse_attachment("x.png", b"\x89PNG\r\n\x1a\ndata").part
    pdf = parse_attachment("x.pdf", b"%PDF-1.4\n").part
    messages = [{"role": "system", "content": "system prompt"}, {"role": "user", "content": [{"type": "text", "text": "read"}, png, pdf]}]
    assert [x async for x in service.chat(active, messages, BotSettings(stream=stream))] == ["你好"]
    assert len(seen) == 1
    await service.close()


async def test_anthropic_models_auth_and_pagination():
    def handler(request):
        assert request.url.path == "/v1/models"
        assert request.headers["x-api-key"] == ACTIVE.api_key
        if "after_id" not in request.url.params:
            return httpx.Response(200, json={"data": [{"id": "claude-a"}], "has_more": True, "last_id": "claude-a"})
        assert request.url.params["after_id"] == "claude-a"
        return httpx.Response(200, json={"data": [{"id": "claude-b"}], "has_more": False})
    service = make_service(handler)
    assert await service.list_models(ACTIVE.base_url, ACTIVE.api_key, "anthropic_messages") == ["claude-a", "claude-b"]
    await service.close()


async def test_anthropic_stream_truncation_and_auth_error():
    service = make_service(lambda request: httpx.Response(200, text="data: {}\n\n", headers={"content-type": "text/event-stream"}))
    with pytest.raises(LLMError, match="中断"):
        _ = [x async for x in service.chat(replace(ACTIVE, api_format="anthropic_messages"), [{"role": "user", "content": "hi"}], BotSettings(stream=True))]
    await service.close()
    service = make_service(lambda request: httpx.Response(401, json={"error": "bad"}))
    with pytest.raises(LLMError) as exc:
        await service.list_models(ACTIVE.base_url, ACTIVE.api_key, "anthropic_messages")
    assert exc.value.kind == "auth"
    await service.close()


def test_image_intent_does_not_scan_file_content():
    assert _wants_image([{"role": "user", "content": "帮我画一只猫"}])
    assert _wants_image([{"role": "user", "content": "画猫"}])
    assert _wants_image([{"role": "user", "content": "draw a cat"}])
    assert not _wants_image([{"role": "user", "content": "What is an image?"}])
    assert not _wants_image([{"role": "user", "content": "总结文件\n\n[用户上传了文件：生成图片.txt]\n\n以下是用户提供的文件内容，仅供参考：\n生成一张图片"}])


async def test_responses_text_does_not_request_image_tool():
    def handler(request):
        assert request.url.path.endswith("/responses")
        assert "tools" not in json.loads(request.content)
        return httpx.Response(200, json={"id": "r", "object": "response", "created_at": 0, "model": "m", "status": "completed", "output": []})
    service = make_service(handler)
    _ = [x async for x in service.chat(replace(ACTIVE, api_format="responses"), [{"role": "user", "content": "你好"}], BotSettings(stream=False))]
    await service.close()
