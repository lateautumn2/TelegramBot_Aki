from dataclasses import replace
import base64
import json

import httpx
import pytest

from bot.services.llm import GeneratedImage, LLMError
from bot.services.settings import BotSettings
from test_image_generation import ACTIVE, make_service


def image_item():
    return {"id": "img_1", "type": "image_generation_call", "status": "completed", "result": base64.b64encode(b"image bytes").decode()}


def response():
    return {"id": "resp_1", "object": "response", "created_at": 0, "model": "m", "status": "completed", "output": [image_item()]}


@pytest.mark.parametrize("stream", [False, True])
async def test_cpa_responses_image_generation(stream):
    requests = []
    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        assert request.url.path.endswith("/responses")
        assert body["tools"] == [{"type": "image_generation"}]
        assert body["input"] == [{"role": "user", "content": "画一张山水画"}]
        assert "modalities" not in body
        if not stream:
            return httpx.Response(200, json=response())
        events = [
            {"type": "response.output_text.delta", "delta": "画好了", "content_index": 0, "item_id": "msg", "output_index": 0, "sequence_number": 1},
            {"type": "response.output_item.done", "item": image_item(), "output_index": 0, "sequence_number": 2},
            {"type": "response.completed", "response": response(), "sequence_number": 3},
        ]
        data = "".join("data: " + json.dumps(event) + "\n\n" for event in events) + "data: [DONE]\n\n"
        return httpx.Response(200, text=data, headers={"content-type": "text/event-stream"})
    service = make_service(handler)
    settings = BotSettings(stream=stream, chat_image_output=True)
    items = [x async for x in service.chat(replace(ACTIVE, api_format="responses"), [{"role": "user", "content": "画一张山水画"}], settings)]
    assert items == (["画好了"] if stream else []) + [GeneratedImage(b"image bytes", "")]
    assert len(requests) == 1
    await service.close()


async def test_cpa_interrupted_stream_reports_error():
    service = make_service(lambda request: httpx.Response(200, text="data: [DONE]\n\n", headers={"content-type": "text/event-stream"}))
    with pytest.raises(LLMError, match="中断"):
        _ = [x async for x in service.chat(replace(ACTIVE, api_format="responses"), [], BotSettings(stream=True))]
    await service.close()
