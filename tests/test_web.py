"""Tests for SSRF-safe URL summarization and dual-mode web search."""

from dataclasses import replace
import json
import socket

import httpx
import pytest
from aiogram.methods import DeleteMessage
from helpers import GROUP, MEMBER, OWNER
from test_admin_config import buttons, screens, spec
from test_image_generation import ACTIVE, make_service

from bot.handlers.admin_settings import SetCb
from bot.services.acl import Kind
from bot.services.settings import BotSettings
from bot.services.web import (
    FailedPage,
    FetchedPage,
    SearchResult,
    WebError,
    WebService,
    extract_html_text,
    extract_urls,
    is_url_only,
    parse_ddg_html,
    validate_public_url,
    validate_service_url,
)


# ---- Unit tests: URL extraction, HTML parsing, SSRF ----


def test_extract_urls_dedups_trims_and_caps():
    text = (
        "看看 https://example.com/a，还有 (https://en.wikipedia.org/wiki/Python_(programming_language)) "
        "重复 https://example.com/a，第三 https://example.org/3。第四 https://example.net/4"
    )
    urls = extract_urls(text)
    assert urls == [
        "https://example.com/a",
        "https://en.wikipedia.org/wiki/Python_(programming_language)",
        "https://example.org/3",
    ]
    assert is_url_only("https://example.com/a", ["https://example.com/a"])
    assert not is_url_only("帮我总结 https://example.com/a", ["https://example.com/a"])


def test_extract_html_text_prefers_article_and_strips_noise():
    raw = """
    <html>
      <head>
        <title>Test Article</title>
        <style>.x { color: red; }</style>
        <script>console.log("secret")</script>
      </head>
      <body>
        <nav>Home About Contact</nav>
        <article>
          <h1>Headline</h1>
          <p>""" + ("Important paragraph content. " * 15) + """</p>
        </article>
        <footer>Copyright footer</footer>
      </body>
    </html>
    """
    title, text = extract_html_text(raw)
    assert title == "Test Article"
    assert "Important paragraph content." in text
    assert "console.log" not in text
    assert "Home About Contact" not in text
    assert "Copyright footer" not in text


def test_extract_html_text_falls_back_to_meta_description():
    raw = """
    <html>
      <head>
        <meta property="og:title" content="OG Title">
        <meta name="description" content="Fallback summary from meta description.">
      </head>
      <body><div id="root"></div></body>
    </html>
    """
    title, text = extract_html_text(raw)
    assert title == "OG Title"
    assert "Fallback summary from meta description." in text


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://example.com/file",
        "http://user:pass@example.com/",
        "http://localhost:8080/admin",
        "http://127.0.0.1/secret",
        "http://10.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://service.local/",
        "http://intranet/",
    ],
)
async def test_validate_public_url_blocks_private_and_invalid(bad_url):
    with pytest.raises(WebError):
        await validate_public_url(bad_url)


async def test_validate_public_url_blocks_dns_rebinding_to_private(monkeypatch):
    async def fake_getaddrinfo(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", port))]

    import asyncio
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(WebError, match="内网"):
        await validate_public_url("https://rebind.example.com/page")


def test_validate_service_url_allows_self_hosted_searxng():
    assert validate_service_url("http://127.0.0.1:8080/") == "http://127.0.0.1:8080"
    assert validate_service_url("https://searx.example.com/sub/") == "https://searx.example.com/sub"
    with pytest.raises(ValueError):
        validate_service_url("ftp://searx.example.com")


# ---- Unit tests: WebService fetching & search backends ----


async def _public_dns(monkeypatch):
    async def fake_getaddrinfo(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    import asyncio
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_getaddrinfo)


async def test_fetch_page_follows_safe_redirect_and_blocks_ssrf_redirect(monkeypatch):
    await _public_dns(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://example.com/start":
            return httpx.Response(302, headers={"location": "https://example.com/final"})
        if str(request.url) == "https://example.com/final":
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text="<title>Hi</title><p>Hello world</p>")
        if str(request.url) == "https://example.com/evil":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8000/secret"})
        if str(request.url) == "https://example.com/bin":
            return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=b"\x00\x01")
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = WebService(client=client)
        page = await svc.fetch_page("https://example.com/start")
        assert page.title == "Hi"
        assert page.text == "Hello world"
        assert page.final_url == "https://example.com/final"

        with pytest.raises(WebError, match="内网"):
            await svc.fetch_page("https://example.com/evil")

        with pytest.raises(WebError, match="内容类型"):
            await svc.fetch_page("https://example.com/bin")


def test_parse_ddg_html_unwraps_redirect():
    sample = """
    <div class="result">
      <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2F&amp;rut=abc">Python 3 Docs</a>
      <a class="result__snippet">Official Python documentation.</a>
    </div>
    <div class="result">
      <a class="result__a" href="https://example.com/two">Second Item</a>
      <div class="result__snippet">Second snippet text.</div>
    </div>
    """
    results = parse_ddg_html(sample, max_results=5)
    assert results == [
        SearchResult("Python 3 Docs", "https://docs.python.org/3/", "Official Python documentation."),
        SearchResult("Second Item", "https://example.com/two", "Second snippet text."),
    ]


async def test_search_backends_duckduckgo_tavily_and_searxng():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "html.duckduckgo.com":
            html = '<a class="result__a" href="https://ddg.test/1">DDG 1</a><a class="result__snippet">DDG desc</a>'
            return httpx.Response(200, text=html)
        if request.url.host == "api.tavily.com":
            body = json.loads(request.content)
            assert body["api_key"] == "tvly-secret-key"
            assert body["query"] == "ai news"
            return httpx.Response(200, json={"results": [{"title": "T1", "url": "https://t.test/1", "content": "Tavily text"}]})
        if request.url.host == "searx.local":
            assert request.url.params["q"] == "rust"
            assert request.url.params["format"] == "json"
            return httpx.Response(200, json={"results": [{"title": "S1", "url": "https://s.test/1", "content": "SearX text"}]})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = WebService(client=client)
        assert await svc.search("hello", engine="duckduckgo") == [SearchResult("DDG 1", "https://ddg.test/1", "DDG desc")]
        assert await svc.search("ai news", engine="tavily", tavily_api_key="tvly-secret-key") == [
            SearchResult("T1", "https://t.test/1", "Tavily text")
        ]
        assert await svc.search("rust", engine="searxng", searxng_url="http://searx.local") == [
            SearchResult("S1", "https://s.test/1", "SearX text")
        ]
        with pytest.raises(WebError, match="Tavily API Key"):
            await svc.search("x", engine="tavily", tavily_api_key="")
        with pytest.raises(WebError, match="SearXNG 地址"):
            await svc.search("x", engine="searxng", searxng_url="")


# ---- Unit tests: native web_search tool injection in LLMService ----


async def test_native_web_search_tool_for_responses_and_anthropic():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        if request.url.path.endswith("/responses"):
            return httpx.Response(
                200,
                json={
                    "id": "r",
                    "object": "response",
                    "created_at": 0,
                    "model": "m",
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "ok", "annotations": []}],
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"content": [{"type": "server_tool_use", "name": "web_search"}, {"type": "text", "text": "claude answer"}]})

    service = make_service(handler)
    settings = BotSettings(stream=False, use_native_web_search=True, web_search_max_results=4)
    out_r = [x async for x in service.chat(replace(ACTIVE, api_format="responses"), [{"role": "user", "content": "latest news"}], settings)]
    out_a = [x async for x in service.chat(replace(ACTIVE, api_format="anthropic_messages"), [{"role": "user", "content": "latest news"}], settings)]
    assert out_r == ["ok"]
    assert out_a == ["claude answer"]
    assert seen[0][1]["tools"] == [{"type": "web_search"}]
    assert seen[1][1]["tools"] == [{"type": "web_search_20250305", "name": "web_search", "max_uses": 4}]
    await service.close()


# ---- End-to-end tests: URL auto-summary & /search in chat ----


async def test_url_auto_summary_and_history_hygiene(h):
    h.web.pages["https://example.com/post"] = FetchedPage(
        url="https://example.com/post",
        final_url="https://example.com/post",
        title="Great Post",
        text="Secret fetched article body",
    )
    await h.send(OWNER, "https://example.com/post")
    assert h.web.fetch_calls == [["https://example.com/post"]]
    sent_prompt = h.llm.last_prompt
    assert "请阅读并总结上述网页内容" in sent_prompt
    assert "Great Post" in sent_prompt
    assert "Secret fetched article body" in sent_prompt

    # Fetched webpage body must NOT be persisted in chat history.
    session = await h.repo.get_or_create_session(f"p:{OWNER}", 60)
    history = await h.repo.load_history(session.id, 20)
    assert "Secret fetched article body" not in str(history)
    assert "https://example.com/post" in str(history)


async def test_url_summary_disabled_and_graceful_failure(h):
    h.web.pages["https://example.com/fail"] = FailedPage("https://example.com/fail", "抓取网页超时。")
    await h.send(OWNER, "看看 https://example.com/fail")
    assert "抓取失败" in h.llm.last_prompt
    assert "Hi" in h.last_text()

    h.web.fetch_calls.clear()
    await h.repo.set_setting("url_summary", False)
    await h.send(OWNER, "看看 https://example.com/skip")
    assert h.web.fetch_calls == []


async def test_search_command_external_and_native_routing(h):
    # Default provider is chat_completions -> auto engine falls back to duckduckgo.
    await h.send(OWNER, "/search Python 3.14 features")
    assert len(h.web.search_calls) == 1
    assert h.web.search_calls[0]["engine"] == "duckduckgo"
    assert h.web.search_calls[0]["query"] == "Python 3.14 features"
    assert "Snippet one" in h.llm.last_prompt
    assert h.llm.call_settings[-1].use_native_web_search is False

    # Search snippets must NOT be persisted in history.
    session = await h.repo.get_or_create_session(f"p:{OWNER}", 60)
    history = await h.repo.load_history(session.id, 20)
    assert "Snippet one" not in str(history)

    # Configure Tavily secret key -> auto engine prefers Tavily on chat_completions.
    await h.repo.set_secret_setting("tavily_api_key", "tvly-1234567890")
    await h.send(OWNER, "/search latest ai")
    assert h.web.search_calls[-1]["engine"] == "tavily"
    assert h.web.search_calls[-1]["tavily_api_key"] == "tvly-1234567890"

    # Switch provider to responses -> auto engine uses native web_search without calling external web.search.
    (provider, _), *_ = await h.repo.list_providers()
    await h.repo.set_provider_format(provider.id, "responses")
    before = len(h.web.search_calls)
    await h.send(OWNER, "/search responses test")
    assert len(h.web.search_calls) == before
    assert h.llm.call_settings[-1].use_native_web_search is True


async def test_search_mode_off_and_auto_degradation(h):
    await h.repo.set_setting("web_search_mode", "off")
    await h.send(OWNER, "/search hello")
    assert "已关闭" in h.last_text()
    assert not h.llm.calls

    # Auto mode runs on normal messages and degrades gracefully on search error.
    await h.repo.set_setting("web_search_mode", "auto")
    h.web.search_results = WebError("网络超时")
    await h.send(OWNER, "今天天气如何")
    assert len(h.web.search_calls) == 1
    assert len(h.llm.calls) == 1  # chat still succeeded despite search failure

    # Explicit /search reports the error directly.
    await h.send(OWNER, "/search 今天天气")
    assert "联网搜索失败：网络超时" in h.last_text()
    assert len(h.llm.calls) == 1


async def test_search_in_group_and_reply_quote(h):
    await h.acl.add(Kind.CHAT, GROUP)
    quoted = h.message(MEMBER, "OpenAI GPT-5 release date", GROUP)
    await h.send(MEMBER, "/search", GROUP, reply_to_message=quoted)
    assert h.web.search_calls[-1]["query"] == "OpenAI GPT-5 release date"
    assert len(h.llm.calls) == 1


async def test_settings_tavily_key_is_encrypted_and_deleted(h):
    await h.click(OWNER, SetCb(action="open", i=spec("tavily_api_key")).pack())
    key_msg = await h.send(OWNER, "tvly-super-secret-9999")
    assert key_msg.message_id in [d.message_id for d in h.session.of(DeleteMessage)]
    assert await h.repo.get_secret_setting("tavily_api_key") == "tvly-super-secret-9999"
    assert all("tvly-super-secret-9999" not in (r.text or "") for r in screens(h))
    assert "Tavily API Key：tvly****9999" in buttons(h)

    await h.click(OWNER, SetCb(action="open", i=spec("searxng_url")).pack())
    await h.send(OWNER, "ftp://bad")
    assert "有效的 http://" in h.last_text()
    await h.send(OWNER, "https://searx.example.com/")
    assert (await h.repo.get_settings()).searxng_url == "https://searx.example.com"
