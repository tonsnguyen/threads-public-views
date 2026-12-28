"""Fetch public view, like, and reply counts for Threads posts without login.

Standalone, stateless Playwright reader that opens public Threads post URLs
with an empty browser context (no session state, no login required), blocks
heavy media assets to save bandwidth and memory, and returns honest numeric
counts or ``None`` when a value cannot be read.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import ipaddress
import json
import re
import socket
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

__version__ = "0.1.0"

ALLOWED_HOSTS = frozenset({
    "threads.com",
    "www.threads.com",
    "threads.net",
    "www.threads.net",
})
CANONICAL_HOST = "www.threads.com"
ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})
DEFAULT_PACE_SECONDS = 3.0
DEFAULT_TIMEOUT_SECONDS = 30.0
_MAX_HEADER_BYTES = 16384
_CONNECT_TIMEOUT_SECONDS = 12.0
_CSV_FIELDS = ("url", "views", "likes", "replies", "status", "error", "fetched_at")

LOW_RAM_CHROMIUM_ARGS = (
    "--window-size=1024,900",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--renderer-process-limit=1",
    "--js-flags=--max-old-space-size=384",
    "--disable-extensions",
    "--disable-component-extensions-with-background-pages",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-translate",
    "--aggressive-cache-discard",
    "--disk-cache-size=33554432",
    "--media-cache-size=16777216",
    "--no-sandbox",
    "--disable-dev-shm-usage",
)

_MSE_VIDEO_HOST_RE = re.compile(r"^video[^/]*\.(cdninstagram\.com|fbcdn\.net)$", re.I)
_MSE_VIDEO_URL_RE = re.compile(
    r"\.(?:mp4|m4s|m4v|m4a|webm|m3u8|mpd)(?:\?|$)|[?&](?:bytestart|byteend)=",
    re.I,
)
_BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
_VIDEO_RESOURCE_TYPES = frozenset({"media", "fetch", "xhr", "other"})

_UI_NOISE_RE = re.compile(
    r"\b(view activity|view insights|view profile|view replies|view more|views on threads)\b",
    re.I,
)
_COMPACT_NUM_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*([KkMmBb])?\s*$")
_VIEW_RE = re.compile(
    r"(?<![A-Za-z0-9_.@])(\d+(?:[.,]\d+)?)\s*([KkMmBb])?\s+views?\b",
    re.I,
)
_LIKE_RE = re.compile(
    r"(?<![A-Za-z0-9_.@])(\d+(?:[.,]\d+)?)\s*([KkMmBb])?\s+likes?\b",
    re.I,
)
_REPLY_RE = re.compile(
    r"(?<![A-Za-z0-9_.@])(\d+(?:[.,]\d+)?)\s*([KkMmBb])?\s+(?:replies|reply|comments?)\b",
    re.I,
)
_REPLY_SECTION_RE = re.compile(
    r"^\s*(?:replies|top|more replies|related threads|view all replies)\b",
    re.I | re.M,
)
_HARD_BLOCK_URL_RE = re.compile(
    r"/(?:challenge|checkpoint|accounts/suspended)(?:/|\?|$)",
    re.I,
)
_LOGIN_URL_RE = re.compile(r"/accounts/login(?:/|\?|$)", re.I)
_HARD_BLOCK_BODY_RE = re.compile(
    r"\b(?:captcha|turnstile|arkose|security code|confirm your identity|unusual activity)\b",
    re.I,
)
_YEAR_RE = re.compile(r"(?<!\d)20[2-3]\d(?!\d)")
_HANDLE_RE = re.compile(r"@[A-Za-z0-9._]+")
_HANDLE_FROM_PATH_RE = re.compile(r"^/@([A-Za-z0-9._]+)")
_SHORTCODE_RE = re.compile(r"/post/([A-Za-z0-9_-]+)")
_GROUPED_INT_RE = re.compile(r"\d{1,3}(?:[.,]\d{3})+")

_DOM_EXTRACT_JS = """(arg) => {
    const sc = (arg && arg.shortcode) ? String(arg.shortcode) : '';
    const body = document.body;
    if (!body) {
        return { viewsText: '', likesText: '', repliesText: '', snippets: [] };
    }
    const cardSel = '[data-pressable-container="true"], article';
    const excludedSel = 'header, nav, footer, [role="dialog"], time';
    const viewLeafRe = /^\\d+(?:[.,]\\d+)?\\s*[KkMmBb]?\\s+views?$/i;
    const compactRe = /^\\d+(?:[.,]\\d+)?\\s*[KkMmBb]?$/;
    const replyBoundaryRe = /^(replies|top|more replies|related threads|view all replies)\\b/i;

    const distinctShortcodes = (el) => {
        const s = new Set();
        for (const ln of el.querySelectorAll('a[href*="/post/"]')) {
            const hm = (ln.getAttribute('href') || '').match(/\\/post\\/([A-Za-z0-9_-]+)/);
            if (hm) s.add(hm[1]);
        }
        return s;
    };

    let rootEl = null;
    if (sc) {
        const links = body.querySelectorAll('a[href*="/post/"]');
        let bestLen = Infinity;
        for (const a of links) {
            const href = a.getAttribute('href') || '';
            if (!href.includes('/post/' + sc)) continue;
            const cur = a.closest(cardSel);
            if (cur && body.contains(cur)) {
                const scs = distinctShortcodes(cur);
                const txtLen = (cur.innerText || '').length;
                if (scs.size <= 1 && txtLen < bestLen) {
                    rootEl = cur;
                    bestLen = txtLen;
                }
            }
        }
    }
    if (!rootEl) {
        const cards = body.querySelectorAll(cardSel);
        for (const c of cards) {
            if (c.closest(excludedSel)) continue;
            if (distinctShortcodes(c).size <= 1) {
                rootEl = c;
                break;
            }
        }
    }

    let viewsText = '';
    for (const el of body.querySelectorAll('span, div, a')) {
        if (el.closest(excludedSel)) continue;
        if (el.children.length > 2) continue;
        if (sc) {
            const card = el.closest(cardSel);
            if (card) {
                const scs = distinctShortcodes(card);
                if (scs.size > 0 && !scs.has(sc)) continue;
            }
        }
        const t = (el.innerText || '').trim();
        if (t && t.length <= 40 && viewLeafRe.test(t)) {
            viewsText = t;
            break;
        }
    }

    let likesText = '';
    let repliesText = '';
    if (rootEl) {
        for (const svg of rootEl.querySelectorAll('svg')) {
            if (svg.closest(excludedSel)) continue;
            const card = svg.closest(cardSel);
            if (card && card !== rootEl) continue;
            const titleEl = svg.querySelector('title');
            const label = (
                svg.getAttribute('aria-label') ||
                (titleEl ? titleEl.textContent : '') ||
                ''
            ).trim();
            if (!label) continue;
            const control = svg.closest('[role="button"], button, a') || svg.parentElement;
            const txt = control ? (control.innerText || '').trim() : '';
            if (!txt || !compactRe.test(txt)) continue;
            if (!likesText && /^like$/i.test(label)) {
                likesText = txt;
            } else if (!repliesText && /^(comment|reply|replies)$/i.test(label)) {
                repliesText = txt;
            }
            if (likesText && repliesText) break;
        }
    }

    const snippets = [];
    const seen = new Set();
    const scanRoot = rootEl || body;
    for (const el of scanRoot.querySelectorAll('a, span, div, button')) {
        if (el.closest(excludedSel)) continue;
        const card = el.closest(cardSel);
        if (rootEl && card && card !== rootEl) continue;
        if (el.children.length > 3) continue;
        const t = (el.innerText || '').trim();
        if (!t) continue;
        if (!rootEl && replyBoundaryRe.test(t)) break;
        if (t.length > 64 || t.includes('@')) continue;
        if (/^20[2-3]\\d$/.test(t)) continue;
        if (/\\d/.test(t) && /(views?|likes?|repl(?:y|ies)|comments?)/i.test(t)) {
            if (!seen.has(t)) {
                seen.add(t);
                snippets.push(t);
            }
        }
        if (snippets.length >= 12) break;
    }

    return { viewsText, likesText, repliesText, snippets };
}"""


@dataclass(frozen=True)
class PostMetrics:
    """Result record for a single public Threads post lookup."""

    url: str
    views: int | None
    likes: int | None
    replies: int | None
    status: str
    error: str | None
    fetched_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_threads_url(raw_url: str) -> str:
    """Validate and normalize a Threads URL onto ``https://www.threads.com``."""
    candidate = (raw_url or "").strip()
    if not candidate:
        raise ValueError("URL must not be empty")
    if "://" not in candidate:
        first_part = candidate.split("/", 1)[0].lower()
        if first_part in ALLOWED_HOSTS:
            candidate = f"https://{candidate}"
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme or 'missing'}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError(f"Unsupported host: {host or 'missing'}")
    path = parsed.path or ""
    if len(path) > 1:
        path = path.rstrip("/")
    if not path or path == "/":
        raise ValueError("URL must include a Threads post path")
    return f"https://{CANONICAL_HOST}{path}"


def extract_handle_from_url(url: str) -> str:
    """Return ``@handle`` from a canonical Threads post URL, or empty string."""
    try:
        path = urlparse(url).path or ""
    except ValueError:
        return ""
    match = _HANDLE_FROM_PATH_RE.match(path)
    return f"@{match.group(1)}" if match else ""


def parse_compact_number(num_str: str, suffix: str | None = None) -> int | None:
    """Parse a localized or suffixed integer count such as ``7.5K`` or ``1,234``."""
    raw = (num_str or "").strip()
    if not raw:
        return None
    suf = (suffix or "").strip().lower()
    try:
        if suf:
            if suf not in ("k", "m", "b"):
                return None
            if "," in raw and "." not in raw:
                normalized = raw.replace(",", ".")
            else:
                normalized = raw.replace(",", "")
            value = float(normalized)
            if value < 0:
                return None
            multiplier = 1000 if suf == "k" else (1_000_000 if suf == "m" else 1_000_000_000)
            return int(round(value * multiplier))
        if _GROUPED_INT_RE.fullmatch(raw):
            return int(raw.replace(",", "").replace(".", ""))
        value = float(raw.replace(",", ""))
        if value < 0:
            return None
        return int(value)
    except (ValueError, OverflowError):
        return None


def parse_compact_text(raw: str) -> int | None:
    """Parse a standalone compact counter string, returning ``None`` if invalid."""
    match = _COMPACT_NUM_RE.fullmatch(raw or "")
    if not match:
        return None
    return parse_compact_number(match.group(1), match.group(2))


def extract_root_post_text(text: str) -> str:
    """Truncate rendered page text before the replies or related-threads section."""
    content = text or ""
    match = _REPLY_SECTION_RE.search(content)
    return content[: match.start()] if match else content


def _sanitize_text_for_metrics(text: str, handle: str = "", body_text: str = "") -> str:
    content = text or ""
    trimmed_body = (body_text or "").strip()
    if len(trimmed_body) >= 8:
        content = content.replace(trimmed_body, " ")
    content = _HANDLE_RE.sub(" ", content)
    clean_handle = (handle or "").lstrip("@").strip()
    if clean_handle:
        content = re.sub(re.escape(clean_handle), " ", content, flags=re.I)
    content = _YEAR_RE.sub(" ", content)
    content = _UI_NOISE_RE.sub(" ", content)
    return content


def _match_metric(pattern: re.Pattern[str], cleaned_text: str) -> int | None:
    match = pattern.search(cleaned_text)
    if not match:
        return None
    return parse_compact_number(match.group(1), match.group(2))


def parse_metrics_from_text(
    text: str,
    handle: str = "",
    body_text: str = "",
) -> dict[str, int | None]:
    """Extract labeled views, likes, and replies strictly from root-post text.

    Missing metrics remain ``None`` and are never coerced to ``0``.
    """
    scoped = extract_root_post_text(text or "")
    cleaned = _sanitize_text_for_metrics(scoped, handle=handle, body_text=body_text)
    views = _match_metric(_VIEW_RE, cleaned)
    likes = _match_metric(_LIKE_RE, cleaned)
    replies = _match_metric(_REPLY_RE, cleaned)

    handle_digits = {int(d) for d in re.findall(r"\d{4,}", handle or "")}
    if views is not None and views in handle_digits:
        views = None
    if likes is not None and likes in handle_digits:
        likes = None
    if replies is not None and replies in handle_digits:
        replies = None

    return {"views": views, "likes": likes, "replies": replies}


def is_parser_suspect(
    views: int | None,
    likes: int | None,
    replies: int | None,
) -> bool:
    """Return True when parsed counts violate basic sanity (engagement > views)."""
    if views is None:
        return False
    if likes is not None and likes > views:
        return True
    if replies is not None and replies > views:
        return True
    return False


def is_heavy_media_request(resource_type: str, method: str, url: str) -> bool:
    """Return True for safe GET/HEAD requests carrying images, fonts, or video streams."""
    if (method or "GET").strip().upper() not in ("GET", "HEAD"):
        return False
    rtype = (resource_type or "").strip().lower()
    if rtype in _BLOCKED_RESOURCE_TYPES:
        return True
    if rtype not in _VIDEO_RESOURCE_TYPES:
        return False
    raw_url = (url or "").strip()
    if not raw_url.startswith(("http://", "https://")):
        return False
    try:
        host = (urlparse(raw_url).hostname or "").lower()
    except ValueError:
        host = ""
    if host and _MSE_VIDEO_HOST_RE.match(host):
        return True
    return bool(_MSE_VIDEO_URL_RE.search(raw_url))


def validate_proxy_url(proxy: str) -> dict[str, str]:
    """Validate an explicit proxy URL and return a Playwright proxy config dict."""
    cleaned = (proxy or "").strip()
    if not cleaned:
        raise ValueError("Proxy URL must not be empty")
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_PROXY_SCHEMES:
        raise ValueError(
            f"Unsupported proxy scheme '{scheme or 'missing'}'; "
            f"expected one of {', '.join(sorted(ALLOWED_PROXY_SCHEMES))}"
        )
    if not parsed.hostname:
        raise ValueError("Proxy URL must include a hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Proxy URL has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Proxy port must be between 1 and 65535")
    return {"server": cleaned}


def _parse_bind_ip(bind_ip: str) -> tuple[str, int]:
    cleaned = (bind_ip or "").strip()
    if not cleaned:
        raise ValueError("Bind IP must not be empty")
    addr = ipaddress.ip_address(cleaned)
    family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
    return str(addr), family


def _parse_host_port(target: str, default_port: int) -> tuple[str, int]:
    raw = (target or "").strip()
    if raw.startswith("["):
        if "]:" in raw:
            host_part, port_part = raw[1:].split("]:", 1)
            return host_part, int(port_part)
        return raw.strip("[]"), default_port
    if raw.count(":") == 1:
        host_part, port_part = raw.rsplit(":", 1)
        return host_part, int(port_part)
    return raw, default_port


def _quiet_asyncio_handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError, OSError)):
        return
    msg = str(context.get("message") or "")
    if "connection" in msg.lower() and "reset" in msg.lower():
        return
    loop.default_exception_handler(context)


class SourceIPProxyBridge:
    """Local loopback HTTP/CONNECT bridge bound to a specific outbound IP address."""

    def __init__(self, bind_ip: str) -> None:
        self.bind_ip, self.family = _parse_bind_ip(bind_ip)
        self.port = self._find_free_port()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop_event: asyncio.Event | None = None
        self._start_error: BaseException | None = None
        self._closing = False
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._active_writers: set[asyncio.StreamWriter] = set()

    @staticmethod
    def _find_free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _close_writer(self, writer: asyncio.StreamWriter | None) -> None:
        if writer is None:
            return
        self._active_writers.discard(writer)
        try:
            if not writer.is_closing():
                writer.close()
        except Exception:
            pass

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while not self._closing:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        except Exception:
            return
        finally:
            self._close_writer(writer)

    async def _open_outbound(
        self,
        host: str,
        port: int,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if not host or not (1 <= port <= 65535):
            raise ValueError("Invalid outbound target")
        return await asyncio.wait_for(
            asyncio.open_connection(
                host,
                port,
                family=self.family,
                local_addr=(self.bind_ip, 0),
            ),
            timeout=_CONNECT_TIMEOUT_SECONDS,
        )

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        current = asyncio.current_task()
        if current is not None:
            self._active_tasks.add(current)
        self._active_writers.add(client_writer)
        remote_writer: asyncio.StreamWriter | None = None
        pipes: tuple[asyncio.Task[Any], ...] = ()
        try:
            if self._closing:
                return
            header = await asyncio.wait_for(
                client_reader.readuntil(b"\r\n\r\n"),
                timeout=15.0,
            )
            if len(header) > _MAX_HEADER_BYTES:
                return
            lines = header[:-4].decode("latin-1", errors="replace").split("\r\n")
            if not lines:
                return
            parts = lines[0].split()
            if len(parts) < 2:
                return
            method, target = parts[0].upper(), parts[1]

            if method == "CONNECT":
                host, port = _parse_host_port(target, 443)
                remote_reader, remote_writer = await self._open_outbound(host, port)
                self._active_writers.add(remote_writer)
                if self._closing:
                    return
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()
            else:
                parsed = urlparse(target)
                host = parsed.hostname or ""
                port = parsed.port or 80
                if not host:
                    for line in lines[1:]:
                        if line.lower().startswith("host:"):
                            host, port = _parse_host_port(line.split(":", 1)[1], port)
                            break
                remote_reader, remote_writer = await self._open_outbound(host, port)
                self._active_writers.add(remote_writer)
                if self._closing:
                    return
                path = parsed.path or "/"
                if parsed.query:
                    path = f"{path}?{parsed.query}"
                request_head = f"{method} {path} HTTP/1.1\r\n" + "\r\n".join(lines[1:]) + "\r\n\r\n"
                remote_writer.write(request_head.encode("latin-1", errors="replace"))
                await remote_writer.drain()

            pipes = (
                asyncio.create_task(self._pipe(client_reader, remote_writer)),
                asyncio.create_task(self._pipe(remote_reader, client_writer)),
            )
            self._active_tasks.update(pipes)
            await asyncio.gather(*pipes, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            if remote_writer is None and not self._closing and not client_writer.is_closing():
                try:
                    client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                    await client_writer.drain()
                except Exception:
                    pass
        finally:
            for pipe_task in pipes:
                if not pipe_task.done():
                    pipe_task.cancel()
            if pipes:
                try:
                    await asyncio.gather(*pipes, return_exceptions=True)
                except Exception:
                    pass
                for pipe_task in pipes:
                    self._active_tasks.discard(pipe_task)
            self._close_writer(remote_writer)
            self._close_writer(client_writer)
            if current is not None:
                self._active_tasks.discard(current)

    async def _drain(self) -> None:
        self._closing = True
        loop = asyncio.get_running_loop()
        current = asyncio.current_task()
        for writer in list(self._active_writers):
            self._close_writer(writer)
        for _ in range(3):
            pending = [
                task
                for task in (set(self._active_tasks) | asyncio.all_tasks(loop))
                if task is not current and not task.done()
            ]
            if not pending:
                break
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self._active_tasks.clear()
        self._active_writers.clear()

    async def _run(self) -> None:
        self._stop_event = asyncio.Event()
        self._closing = False
        try:
            server = await asyncio.start_server(
                self._handle_client,
                "127.0.0.1",
                self.port,
                limit=_MAX_HEADER_BYTES,
            )
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
            return
        self._ready.set()
        try:
            await self._stop_event.wait()
        finally:
            self._closing = True
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass
            await self._drain()

    def start(self, wait_timeout: float = 5.0) -> str:
        """Start the local loopback bridge thread and return its proxy URL."""
        self._ready.clear()
        self._start_error = None

        def _thread_main() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            loop.set_exception_handler(_quiet_asyncio_handler)
            try:
                loop.run_until_complete(self._run())
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

        self._thread = threading.Thread(target=_thread_main, daemon=True, name="source-ip-bridge")
        self._thread.start()
        if not self._ready.wait(timeout=wait_timeout):
            self.stop()
            raise RuntimeError("Timed out starting local source-IP bridge")
        if self._start_error is not None:
            self.stop()
            raise RuntimeError(f"Failed to start local source-IP bridge: {self._start_error}")
        return self.url

    def stop(self) -> None:
        """Stop the bridge and release all sockets cleanly."""
        self._closing = True
        loop = self._loop
        stop_event = self._stop_event
        if loop is not None and stop_event is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop_event.set)
            except RuntimeError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self._thread = None
        self._loop = None
        self._stop_event = None


def _detect_block_reason(page_url: str, body_text: str) -> str | None:
    if _HARD_BLOCK_URL_RE.search(page_url or ""):
        return "challenge_wall"
    if _LOGIN_URL_RE.search(page_url or ""):
        return "login_wall"
    if _HARD_BLOCK_BODY_RE.search((body_text or "")[:4000]):
        return "challenge_wall"
    return None


def _extract_dom_metrics(page: Any, normalized_url: str) -> dict[str, Any]:
    match = _SHORTCODE_RE.search(normalized_url)
    shortcode = match.group(1) if match else ""
    try:
        data = page.evaluate(_DOM_EXTRACT_JS, {"shortcode": shortcode})
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"viewsText": "", "likesText": "", "repliesText": "", "snippets": []}


def _combine_metrics(
    dom_data: dict[str, Any],
    body_text: str,
    handle: str,
) -> dict[str, int | None]:
    views = parse_metrics_from_text(str(dom_data.get("viewsText") or ""), handle=handle)["views"]
    likes = parse_compact_text(str(dom_data.get("likesText") or ""))
    replies = parse_compact_text(str(dom_data.get("repliesText") or ""))

    snippets = dom_data.get("snippets")
    if isinstance(snippets, list) and snippets:
        joined = " | ".join(str(item) for item in snippets if item)
        snippet_metrics = parse_metrics_from_text(joined, handle=handle)
        if views is None:
            views = snippet_metrics["views"]
        if likes is None:
            likes = snippet_metrics["likes"]
        if replies is None:
            replies = snippet_metrics["replies"]

    if views is None or likes is None or replies is None:
        fallback = parse_metrics_from_text(body_text, handle=handle)
        if views is None:
            views = fallback["views"]
        if likes is None:
            likes = fallback["likes"]
        if replies is None:
            replies = fallback["replies"]

    return {"views": views, "likes": likes, "replies": replies}


def _extract_page_metrics(page: Any, normalized_url: str, timeout_ms: int) -> PostMetrics:
    handle = extract_handle_from_url(normalized_url)
    page.goto(normalized_url, wait_until="domcontentloaded", timeout=timeout_ms)
    settle_ms = min(timeout_ms, 8000)
    try:
        page.wait_for_function(
            "() => /\\bviews?\\b/i.test((document.body && document.body.innerText) || '')",
            timeout=settle_ms,
        )
    except Exception:
        pass
    try:
        page.wait_for_timeout(800)
    except Exception:
        pass

    current_url = page.url or normalized_url
    try:
        body_text = page.inner_text("body", timeout=min(timeout_ms, 8000)) or ""
    except Exception:
        body_text = ""

    dom_data = _extract_dom_metrics(page, normalized_url)
    combined = _combine_metrics(dom_data, body_text, handle)
    views = combined["views"]
    likes = combined["likes"]
    replies = combined["replies"]

    if views is None:
        block_reason = _detect_block_reason(current_url, body_text)
        if block_reason is not None:
            return PostMetrics(
                url=normalized_url,
                views=None,
                likes=None,
                replies=None,
                status="blocked",
                error=block_reason,
                fetched_at=_utc_now_iso(),
            )
        return PostMetrics(
            url=normalized_url,
            views=None,
            likes=likes,
            replies=replies,
            status="unavailable",
            error="views_not_found",
            fetched_at=_utc_now_iso(),
        )

    if is_parser_suspect(views, likes, replies):
        return PostMetrics(
            url=normalized_url,
            views=None,
            likes=likes,
            replies=replies,
            status="suspect",
            error="suspect_metric_counts",
            fetched_at=_utc_now_iso(),
        )

    return PostMetrics(
        url=normalized_url,
        views=views,
        likes=likes,
        replies=replies,
        status="ok",
        error=None,
        fetched_at=_utc_now_iso(),
    )


def _abort_heavy_media(route: Any) -> Any:
    try:
        request = route.request
        if is_heavy_media_request(
            getattr(request, "resource_type", ""),
            getattr(request, "method", "GET"),
            getattr(request, "url", ""),
        ):
            return route.abort()
    except Exception:
        pass
    return route.continue_()


def fetch_views(
    urls: Sequence[str],
    *,
    pace: float = DEFAULT_PACE_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    bind_ip: str | None = None,
    proxy: str | None = None,
) -> list[PostMetrics]:
    """Fetch public metrics for one or more Threads post URLs in a single browser session."""
    if timeout <= 0:
        raise ValueError("timeout must be greater than 0")
    if pace < 0:
        raise ValueError("pace must be 0 or greater")
    if bind_ip and proxy:
        raise ValueError("--bind-ip and --proxy cannot be used together")

    proxy_config: dict[str, str] | None = None
    if proxy:
        proxy_config = validate_proxy_url(proxy)
    elif bind_ip:
        _parse_bind_ip(bind_ip)

    prepared: list[tuple[int, str]] = []
    results: list[PostMetrics | None] = [None] * len(urls)
    for idx, raw_url in enumerate(urls):
        try:
            prepared.append((idx, normalize_threads_url(raw_url)))
        except ValueError as exc:
            results[idx] = PostMetrics(
                url=(raw_url or "").strip(),
                views=None,
                likes=None,
                replies=None,
                status="error",
                error=f"invalid_url: {exc}",
                fetched_at=_utc_now_iso(),
            )

    if not prepared:
        return [item for item in results if item is not None]

    from playwright.sync_api import sync_playwright

    timeout_ms = int(timeout * 1000)
    bridge: SourceIPProxyBridge | None = None
    playwright_instance: Any = None
    browser: Any = None
    context: Any = None
    page: Any = None
    launch_args = list(LOW_RAM_CHROMIUM_ARGS)

    try:
        if bind_ip:
            bridge = SourceIPProxyBridge(bind_ip)
            bridge_url = bridge.start()
            proxy_config = {"server": bridge_url}
            launch_args.append("--disable-ipv6")

        launch_kwargs: dict[str, Any] = {"headless": True, "args": launch_args}
        if proxy_config is not None:
            launch_kwargs["proxy"] = proxy_config

        playwright_instance = sync_playwright().start()
        browser = playwright_instance.chromium.launch(**launch_kwargs)
        context = browser.new_context(
            storage_state=None,
            locale="en-US",
            timezone_id="UTC",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        context.route("**/*", _abort_heavy_media)
        page = context.new_page()

        for pos, (idx, normalized_url) in enumerate(prepared):
            if pos > 0 and pace > 0:
                time.sleep(pace)
            try:
                results[idx] = _extract_page_metrics(page, normalized_url, timeout_ms)
            except Exception as exc:
                results[idx] = PostMetrics(
                    url=normalized_url,
                    views=None,
                    likes=None,
                    replies=None,
                    status="error",
                    error=f"{type(exc).__name__}: {str(exc)[:160]}",
                    fetched_at=_utc_now_iso(),
                )
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {str(exc)[:160]}"
        for idx, normalized_url in prepared:
            if results[idx] is None:
                results[idx] = PostMetrics(
                    url=normalized_url,
                    views=None,
                    likes=None,
                    replies=None,
                    status="error",
                    error=err_msg,
                    fetched_at=_utc_now_iso(),
                )
    finally:
        for obj, method_name in (
            (page, "close"),
            (context, "close"),
            (browser, "close"),
            (playwright_instance, "stop"),
        ):
            if obj is not None:
                try:
                    getattr(obj, method_name)()
                except Exception:
                    pass
        if bridge is not None:
            try:
                bridge.stop()
            except Exception:
                pass

    return [item for item in results if item is not None]


def fetch_post_views(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    bind_ip: str | None = None,
    proxy: str | None = None,
) -> PostMetrics:
    """Convenience wrapper to fetch public metrics for a single Threads post URL."""
    return fetch_views([url], pace=0.0, timeout=timeout, bind_ip=bind_ip, proxy=proxy)[0]


def _load_urls_from_file(file_path: Path) -> list[str]:
    if not file_path.is_file():
        raise FileNotFoundError(f"Input file not found: {file_path}")
    loaded: list[str] = []
    for raw_line in file_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        loaded.append(line)
    return loaded


def format_results(results: Sequence[PostMetrics], output_format: str) -> str:
    """Serialize ``PostMetrics`` records as formatted JSON or CSV."""
    rows = [item.to_dict() for item in results]
    if output_format == "json":
        return json.dumps(rows, indent=2)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=_CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
    return buffer.getvalue().rstrip("\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="threads_views",
        description=(
            "Read public view, like, and reply counts from Threads posts "
            "using stateless headless Chromium with no login required."
        ),
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="One or more Threads post URLs (threads.net or threads.com).",
    )
    parser.add_argument(
        "-f",
        "--file",
        dest="input_file",
        help="Path to a text file containing one Threads URL per line (# comments ignored).",
    )
    parser.add_argument(
        "-o",
        "--output",
        dest="output_format",
        choices=("json", "csv"),
        default="json",
        help="Output format (default: json).",
    )
    parser.add_argument(
        "--pace",
        type=float,
        default=DEFAULT_PACE_SECONDS,
        help=f"Delay in seconds between consecutive URLs (default: {DEFAULT_PACE_SECONDS}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Per-page navigation timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    parser.add_argument(
        "--bind-ip",
        dest="bind_ip",
        default=None,
        help="Optional local IPv4 or IPv6 address to bind outbound connections (disabled by default).",
    )
    parser.add_argument(
        "--proxy",
        dest="proxy",
        default=None,
        help="Optional proxy URL such as http://host:port or socks5://host:port (disabled by default).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    urls = list(args.urls or [])
    if args.input_file:
        try:
            urls.extend(_load_urls_from_file(Path(args.input_file)))
        except (OSError, UnicodeDecodeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if not urls:
        parser.error("Provide at least one Threads URL or pass --file urls.txt.")

    try:
        results = fetch_views(
            urls,
            pace=args.pace,
            timeout=args.timeout,
            bind_ip=args.bind_ip,
            proxy=args.proxy,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(format_results(results, args.output_format))
    return 0 if all(item.status == "ok" for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
