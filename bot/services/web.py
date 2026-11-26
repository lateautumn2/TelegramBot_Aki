"""SSRF-safe webpage fetching/summarization and dual-mode external web search."""

import asyncio
import html
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import httpx

log = logging.getLogger(__name__)

MAX_URLS_PER_MESSAGE = 3
MAX_REDIRECTS = 5
MAX_PAGE_BYTES = 2 * 1024 * 1024  # 2 MiB per webpage
MAX_PAGE_TEXT = 12_000
MAX_TOTAL_PAGE_TEXT = 24_000
WEB_TIMEOUT_S = 15.0

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
_URL_RE = re.compile(
    r"https?://[^\s<>\"'{}|\\^`\u3000-\u303f\uff00-\uffef\u2018-\u201f]+",
    re.IGNORECASE,
)
_TRAILING_PUNCT = ".,;:!?\"'”’）】》」』、。，；：！？"
_TEXT_MEDIA_TYPES = {
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "text/markdown",
    "text/x-markdown",
    "application/json",
    "application/xml",
    "text/xml",
}
_LOCAL_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".home.arpa")


class WebError(Exception):
    """A web fetch or search error safe to display to users."""


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


@dataclass(frozen=True)
class FetchedPage:
    url: str
    final_url: str
    title: str
    text: str


@dataclass(frozen=True)
class FailedPage:
    url: str
    reason: str


def _trim_url(raw: str) -> str:
    url = raw
    while url:
        last = url[-1]
        if last == ")" and url.count("(") < url.count(")"):
            url = url[:-1]
            continue
        if last == "]" and url.count("[") < url.count("]"):
            url = url[:-1]
            continue
        if last in _TRAILING_PUNCT:
            url = url[:-1]
            continue
        break
    return url


def extract_urls(text: str, limit: int = MAX_URLS_PER_MESSAGE) -> list[str]:
    """Extract unique http(s) URLs from message text, preserving order."""
    if not text or limit <= 0:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _URL_RE.finditer(text):
        url = _trim_url(match.group(0))
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            continue
        if url not in seen:
            seen.add(url)
            found.append(url)
            if len(found) >= limit:
                break
    return found


def is_url_only(text: str, urls: list[str]) -> bool:
    """True if the prompt contains only the extracted URL(s) and punctuation/whitespace."""
    if not urls:
        return False
    stripped = text
    for url in urls:
        stripped = stripped.replace(url, " ")
    stripped = re.sub(r"[\s.,;:!?\"'”’()\[\]<>（）【】《》「」『』、。，；：！？]+", "", stripped)
    return not stripped


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


async def validate_public_url(url: str, *, skip_dns: bool = False) -> str:
    """Validate that `url` targets a public http(s) host (SSRF protection)."""
    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise WebError("链接格式无效。") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise WebError("仅支持有效的 http 或 https 链接。")
    if parts.username or parts.password:
        raise WebError("不支持包含用户名或密码的链接。")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise WebError("链接端口无效。") from exc

    host = parts.hostname.rstrip(".").lower()
    if not host or host == "localhost" or any(host.endswith(suffix) for suffix in _LOCAL_SUFFIXES):
        raise WebError("禁止访问本地或内网地址。")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if not _is_public_ip(ip):
            raise WebError("禁止访问本地或内网地址。")
    else:
        if "." not in host:
            raise WebError("禁止访问本地或内网地址。")
        if not skip_dns:
            loop = asyncio.get_running_loop()
            try:
                infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise WebError("无法解析链接域名。") from exc
            for info in infos:
                addr = info[4][0]
                try:
                    resolved = ipaddress.ip_address(addr)
                except ValueError as exc:
                    raise WebError("无法验证目标地址。") from exc
                if not _is_public_ip(resolved):
                    raise WebError("禁止访问本地或内网地址。")

    return urlunsplit((scheme, parts.netloc, parts.path or "/", parts.query, ""))


def validate_service_url(url: str) -> str:
    """Validate an admin-configured service URL (e.g. self-hosted SearXNG)."""
    cleaned = url.strip().rstrip("/")
    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("请输入有效的 http:// 或 https:// 地址。")
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path.rstrip("/"), "", ""))


class _HTMLTextExtractor(HTMLParser):
    """Lightweight stdlib HTML-to-text extractor focusing on main article content."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe", "nav", "footer", "aside", "form"}
    _BLOCK_TAGS = {
        "p", "div", "section", "article", "main", "header", "blockquote", "pre",
        "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "dt", "dd", "hr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.og_title = ""
        self.description = ""
        self._in_title = False
        self._skip_depth = 0
        self._main_depth = 0
        self._body_chunks: list[str] = []
        self._main_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
            return
        if tag == "meta":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            name = attr_map.get("name", "").lower()
            prop = attr_map.get("property", "").lower()
            content = attr_map.get("content", "").strip()
            if content:
                if prop == "og:title" and not self.og_title:
                    self.og_title = content
                elif name == "description" and not self.description:
                    self.description = content
                elif prop == "og:description" and not self.description:
                    self.description = content
            return
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in ("article", "main"):
            self._main_depth += 1
        if tag == "br" or tag in self._BLOCK_TAGS:
            self._append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag in self._BLOCK_TAGS:
            self._append("\n")
        if tag in ("article", "main") and self._main_depth > 0:
            self._main_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth:
            return
        self._append(data)

    def _append(self, text: str) -> None:
        self._body_chunks.append(text)
        if self._main_depth > 0:
            self._main_chunks.append(text)


def _clean_text(raw: str) -> str:
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw.splitlines()]
    compact: list[str] = []
    blank = False
    for line in lines:
        if not line:
            if not blank and compact:
                compact.append("")
            blank = True
        else:
            compact.append(line)
            blank = False
    return "\n".join(compact).strip()


def extract_html_text(raw_html: str) -> tuple[str, str]:
    """Return `(title, readable_text)` from raw HTML."""
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    title = _clean_text(" ".join(parser.title_parts)) or _clean_text(parser.og_title)
    main_text = _clean_text("".join(parser._main_chunks))
    body_text = _clean_text("".join(parser._body_chunks))
    text = main_text if len(main_text) >= 200 else body_text
    if len(text) < 80 and parser.description:
        desc = _clean_text(parser.description)
        text = f"{desc}\n\n{text}".strip() if text and desc not in text else (desc or text)
    return title, text


class _DDGParser(HTMLParser):
    """Parse DuckDuckGo HTML search results (html.duckduckgo.com/html/)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[SearchResult] = []
        self._in_title = False
        self._in_snippet = False
        self._title_depth = 0
        self._snippet_depth = 0
        self._cur_url = ""
        self._cur_title: list[str] = []
        self._cur_snippet: list[str] = []
        self._pending: list[tuple[str, str]] = []

    def _classes(self, attrs: list[tuple[str, str | None]]) -> set[str]:
        for k, v in attrs:
            if k.lower() == "class" and v:
                return set(v.split())
        return set()

    def _attr(self, attrs: list[tuple[str, str | None]], name: str) -> str:
        for k, v in attrs:
            if k.lower() == name and v:
                return v
        return ""

    @staticmethod
    def _unwrap_ddg_url(href: str) -> str:
        if href.startswith("//"):
            href = "https:" + href
        parts = urlsplit(href)
        if "duckduckgo.com" in (parts.hostname or "") and parts.path.startswith("/l/"):
            qs = parse_qs(parts.query)
            if "uddg" in qs and qs["uddg"]:
                return qs["uddg"][0]
        return href

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        classes = self._classes(attrs)
        if self._in_title:
            self._title_depth += 1
        elif tag == "a" and "result__a" in classes:
            href = self._unwrap_ddg_url(self._attr(attrs, "href"))
            if href.startswith(("http://", "https://")):
                self._in_title = True
                self._title_depth = 1
                self._cur_url = href
                self._cur_title = []
            return
        if self._in_snippet:
            self._snippet_depth += 1
        elif "result__snippet" in classes:
            self._in_snippet = True
            self._snippet_depth = 1
            self._cur_snippet = []

    def handle_endtag(self, tag: str) -> None:
        if self._in_title:
            self._title_depth -= 1
            if self._title_depth <= 0:
                self._in_title = False
                title = _clean_text("".join(self._cur_title))
                if title and self._cur_url:
                    self._pending.append((title, self._cur_url))
        if self._in_snippet:
            self._snippet_depth -= 1
            if self._snippet_depth <= 0:
                self._in_snippet = False
                snippet = _clean_text("".join(self._cur_snippet))
                if self._pending:
                    title, url = self._pending.pop(0)
                    self.results.append(SearchResult(title=title, url=url, snippet=snippet))

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._cur_title.append(data)
        if self._in_snippet:
            self._cur_snippet.append(data)

    def finalize(self) -> list[SearchResult]:
        for title, url in self._pending:
            self.results.append(SearchResult(title=title, url=url, snippet=""))
        self._pending.clear()
        return self.results


def parse_ddg_html(raw_html: str, max_results: int = 5) -> list[SearchResult]:
    parser = _DDGParser()
    parser.feed(raw_html)
    parser.close()
    return parser.finalize()[:max_results]


def format_search_context(query: str, results: list[SearchResult]) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lines = [
        f"以下是通过联网搜索得到的参考结果（当前日期：{today}，搜索词：{query}）。",
        "请结合这些结果回答用户问题，并在回答中尽量附上相关来源链接；如果搜索结果不足以回答，请如实说明：",
    ]
    for idx, item in enumerate(results, 1):
        snippet = item.snippet[:500] if item.snippet else "（无摘要）"
        lines.append(f"{idx}. {item.title}\nURL: {item.url}\n摘要: {snippet}")
    return "\n\n".join(lines)


def format_pages_context(pages: list[FetchedPage | FailedPage]) -> str:
    blocks: list[str] = []
    remaining = MAX_TOTAL_PAGE_TEXT
    for idx, page in enumerate(pages, 1):
        if isinstance(page, FailedPage):
            blocks.append(f"[网页 {idx} 抓取失败] URL: {page.url}\n原因: {page.reason}")
            continue
        if remaining <= 0:
            break
        body = page.text[:remaining]
        if len(page.text) > remaining:
            body += "\n…（内容已截断）"
        remaining -= len(body)
        title_line = f"标题: {page.title}\n" if page.title else ""
        blocks.append(f"[网页 {idx}] URL: {page.final_url}\n{title_line}正文:\n{body}")
    if not blocks:
        return ""
    return "以下是从消息链接中自动抓取的网页内容，仅供参考：\n\n" + "\n\n---\n\n".join(blocks)


class WebService:
    """Handles SSRF-safe webpage fetching and external web search."""

    def __init__(self, proxy_url: str = "", *, client: httpx.AsyncClient | None = None) -> None:
        self._proxy_url = proxy_url or None
        self._client = client
        self._owns_client = client is None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                proxy=self._proxy_url,
                timeout=WEB_TIMEOUT_S,
                follow_redirects=False,
                headers={"User-Agent": _USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
            )
        return self._client

    async def fetch_page(self, url: str) -> FetchedPage:
        """Fetch and extract readable text from a single public URL."""
        skip_dns = bool(self._proxy_url)
        current = await validate_public_url(url, skip_dns=skip_dns)
        client = self._http()

        for _ in range(MAX_REDIRECTS + 1):
            try:
                async with client.stream("GET", current, timeout=WEB_TIMEOUT_S) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise WebError("网页重定向地址缺失。")
                        next_url = urljoin(current, location)
                        current = await validate_public_url(next_url, skip_dns=skip_dns)
                        continue
                    if response.status_code >= 400:
                        raise WebError(f"网页返回 HTTP {response.status_code}。")
                    ctype = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    if ctype and ctype not in _TEXT_MEDIA_TYPES:
                        raise WebError(f"不支持的网页内容类型（{ctype}）。")

                    buf = bytearray()
                    truncated = False
                    async for chunk in response.aiter_bytes():
                        if len(buf) + len(chunk) > MAX_PAGE_BYTES:
                            buf.extend(chunk[: MAX_PAGE_BYTES - len(buf)])
                            truncated = True
                            break
                        buf.extend(chunk)
                    encoding = response.encoding or "utf-8"
                    raw = bytes(buf).decode(encoding, errors="replace")
            except WebError:
                raise
            except httpx.TimeoutException as exc:
                raise WebError("抓取网页超时。") from exc
            except httpx.HTTPError as exc:
                raise WebError("无法连接到目标网页。") from exc

            if ctype in ("", "text/html", "application/xhtml+xml"):
                title, text = extract_html_text(raw)
            else:
                title, text = "", _clean_text(raw)

            if not text:
                raise WebError("网页未提取到可读文字（可能需要登录或纯前端渲染）。")
            if len(text) > MAX_PAGE_TEXT:
                text = text[:MAX_PAGE_TEXT] + "\n…（正文过长已截断）"
            elif truncated:
                text += "\n…（页面过大已截断）"
            return FetchedPage(url=url, final_url=current, title=title, text=text)

        raise WebError("网页重定向次数过多。")

    async def fetch_urls(self, urls: list[str]) -> list[FetchedPage | FailedPage]:
        """Fetch multiple URLs concurrently; failures degrade into `FailedPage` entries."""
        async def _one(u: str) -> FetchedPage | FailedPage:
            try:
                return await self.fetch_page(u)
            except WebError as exc:
                return FailedPage(url=u, reason=str(exc))
            except Exception:
                log.exception("Unexpected error fetching URL %s", u)
                return FailedPage(url=u, reason="抓取网页时出现未知错误。")

        return list(await asyncio.gather(*(_one(u) for u in urls[:MAX_URLS_PER_MESSAGE])))

    async def search(
        self,
        query: str,
        *,
        engine: str = "duckduckgo",
        max_results: int = 5,
        tavily_api_key: str = "",
        searxng_url: str = "",
    ) -> list[SearchResult]:
        """Run an external web search using DuckDuckGo, Tavily, or SearXNG."""
        query = query.strip()
        if not query:
            raise WebError("搜索关键词不能为空。")
        max_results = max(1, min(10, max_results))
        if engine == "tavily":
            return await self._search_tavily(query, max_results, tavily_api_key)
        if engine == "searxng":
            return await self._search_searxng(query, max_results, searxng_url)
        if engine == "duckduckgo":
            return await self._search_duckduckgo(query, max_results)
        raise WebError(f"不支持的搜索引擎：{engine}")

    async def _search_duckduckgo(self, query: str, max_results: int) -> list[SearchResult]:
        client = self._http()
        try:
            response = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query},
                headers={"Referer": "https://html.duckduckgo.com/"},
                timeout=WEB_TIMEOUT_S,
            )
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise WebError("DuckDuckGo 搜索超时，请稍后重试。") from exc
        except httpx.HTTPError as exc:
            raise WebError("DuckDuckGo 搜索请求失败，请检查网络或代理配置。") from exc
        results = parse_ddg_html(response.text, max_results=max_results)
        return results

    async def _search_tavily(self, query: str, max_results: int, api_key: str) -> list[SearchResult]:
        if not api_key:
            raise WebError("尚未配置 Tavily API Key，请在 /settings 中填写或切换其他搜索引擎。")
        client = self._http()
        try:
            response = await client.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": api_key,
                    "query": query,
                    "max_results": max_results,
                    "include_answer": False,
                },
                timeout=WEB_TIMEOUT_S,
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.TimeoutException as exc:
            raise WebError("Tavily 搜索超时，请稍后重试。") from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                raise WebError("Tavily API Key 无效或无权限。") from None
            if exc.response.status_code == 429:
                raise WebError("Tavily 搜索额度不足或被限流。") from None
            raise WebError(f"Tavily 搜索返回错误（HTTP {exc.response.status_code}）。") from None
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise WebError("Tavily 搜索请求失败。") from None
        items = payload.get("results", []) if isinstance(payload, dict) else []
        results: list[SearchResult] = []
        for item in items[:max_results]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            url = str(item.get("url") or "").strip()
            snippet = str(item.get("content") or "").strip()
            if url:
                results.append(SearchResult(title=title or url, url=url, snippet=snippet))
        return results

    async def _search_searxng(self, query: str, max_results: int, base_url: str) -> list[SearchResult]:
        if not base_url:
            raise WebError("尚未配置 SearXNG 地址，请在 /settings 中填写或切换其他搜索引擎。")
        try:
            endpoint = validate_service_url(base_url) + "/search"
        except ValueError as exc:
            raise WebError("SearXNG 地址格式无效。") from exc
        client = self._http()
        try:
            response = await client.get(
                endpoint,
                params={"q": query, "format": "json"},
                timeout=WEB_TIMEOUT_S,
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.TimeoutException as exc:
            raise WebError("SearXNG 搜索超时，请稍后重试。") from exc
        except httpx.HTTPStatusError as exc:
            raise WebError(f"SearXNG 返回错误（HTTP {exc.response.status_code}）。") from exc
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise WebError("SearXNG 搜索请求失败。") from exc
        items = payload.get("results", []) if isinstance(payload, dict) else []
        results: list[SearchResult] = []
        for item in items[:max_results]:
            if not isinstance(item, dict):
                continue
            title = html.unescape(str(item.get("title") or "").strip())
            url = str(item.get("url") or "").strip()
            snippet = html.unescape(str(item.get("content") or "").strip())
            if url:
                results.append(SearchResult(title=title or url, url=url, snippet=snippet))
        return results

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None
