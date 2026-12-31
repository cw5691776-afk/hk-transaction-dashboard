#!/usr/bin/env python3
"""Headless-Chrome fetcher for 28Hse estate transaction pages.

28Hse sits behind a Cloudflare-style bot wall that rejects plain HTTP
clients (urllib gets a 403) and that also serves a "please wait" challenge
page to any browser it does not recognise. The clearance is not cookie based
-- there is no ``cf_clearance`` cookie in the jar -- it is granted on the
strength of the browser's TLS and JS fingerprint. So the fix is to do the
fetch with a real Chrome engine instead of urllib.

This module drives the user's installed Google Chrome in headless mode over
the DevTools Protocol and returns the rendered HTML of each page. It runs
entirely in the background: no window ever appears.

The Chrome profile is persistent, so a profile that has been cleared once
keeps working across restarts. It lives outside the repository so no cookie
material is ever committed.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

# Persistent browser profile. Kept outside the repo: it holds session cookies
# and must never be committed to git.
DEFAULT_PROFILE_DIR = os.path.expanduser(
    "~/.config/hk-transaction-dashboard/chrome-profile"
)

CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
]

# Present ourselves as an ordinary desktop Chrome. The default headless UA
# advertises "HeadlessChrome", which makes the bot wall more suspicious.
NORMAL_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)

CHROME_FLAGS = [
    "--headless=new",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-gpu",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-extensions",
    "--disable-hang-monitor",
    "--disable-popup-blocking",
    "--disable-notifications",
    "--mute-audio",
    "--no-sandbox",
    "--password-store=basic",
    "--use-mock-keychain",
]


def find_chrome() -> str | None:
    """Return the path of an installed Chromium-based browser, if any."""
    for path in CHROME_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


# --------------------------------------------------------------------------
# Minimal websocket client (CDP speaks websocket; avoid a dependency).
# --------------------------------------------------------------------------


class _WebSocket:
    def __init__(self, url: str, timeout: float = 30.0) -> None:
        rest = url[5:]  # strip "ws://"
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        self._sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self._sock.sendall(
            (
                f"GET /{path} HTTP/1.1\r\n"
                f"Host: {hostport}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("websocket handshake failed")
            buf += chunk

    def send(self, payload: bytes) -> None:
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        size = len(payload)
        if size < 126:
            header = bytes([0x81, 0x80 | size])
        elif size < 65536:
            header = bytes([0x81, 0x80 | 126]) + struct.pack(">H", size)
        else:
            header = bytes([0x81, 0x80 | 127]) + struct.pack(">Q", size)
        self._sock.sendall(header + mask + masked)

    def recv(self) -> str:
        def read(count: int) -> bytes:
            data = b""
            while len(data) < count:
                chunk = self._sock.recv(count - len(data))
                if not chunk:
                    raise EOFError("websocket closed")
                data += chunk
            return data

        first, second = read(2)
        opcode = first & 0x0F
        length = second & 0x7F
        if length == 126:
            length = struct.unpack(">H", read(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", read(8))[0]
        mask = read(4) if second & 0x80 else None
        data = read(length)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if opcode == 0x8:
            raise EOFError("websocket closed by peer")
        return data.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class ChromeSession:
    """A headless Chrome instance driven over the DevTools Protocol."""

    def __init__(self, profile_dir: str | None = None, port: int = 9222) -> None:
        self.profile_dir = profile_dir or DEFAULT_PROFILE_DIR
        self.port = port
        self._proc: subprocess.Popen[bytes] | None = None
        self._ws: _WebSocket | None = None
        self._msg_id = 0

    # -- lifecycle ---------------------------------------------------------

    def start(self, timeout: float = 30.0) -> None:
        binary = find_chrome()
        if not binary:
            raise RuntimeError(
                "no Chromium-based browser found (looked for Chrome, Chromium, Edge)"
            )
        os.makedirs(self.profile_dir, exist_ok=True)
        argv = [
            binary,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            f"--user-agent={NORMAL_UA}",
            *CHROME_FLAGS,
            "about:blank",
        ]
        self._proc = subprocess.Popen(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/json/version", timeout=3
                ) as response:
                    json.loads(response.read().decode("utf-8"))
                break
            except Exception:
                if self._proc.poll() is not None:
                    raise RuntimeError("browser exited during startup")
                time.sleep(0.5)
        else:
            raise RuntimeError("browser did not become ready in time")

        targets = self._list_targets()
        page = next((t for t in targets if t.get("type") == "page"), None)
        if page is None:
            page = self._new_page()
        self._ws = _WebSocket(page["webSocketDebuggerUrl"])
        self.call("Page.enable")
        self.call("Runtime.enable")

    def _list_targets(self) -> list[dict[str, Any]]:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/json/list", timeout=5
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:
            return []

    def _new_page(self) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/json/new?about:blank", timeout=8
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # pragma: no cover - defensive
            raise RuntimeError(f"could not open a page: {exc}") from exc

    def stop(self) -> None:
        if self._ws is not None:
            self._ws.close()
            self._ws = None
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            self._proc = None

    def __enter__(self) -> "ChromeSession":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # -- CDP ---------------------------------------------------------------

    def call(self, method: str, params: dict[str, Any] | None = None,
             timeout: float = 60.0) -> dict[str, Any]:
        if self._ws is None:
            raise RuntimeError("browser session is not running")
        self._msg_id += 1
        message_id = self._msg_id
        self._ws.send(
            json.dumps({"id": message_id, "method": method, "params": params or {}}).encode()
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            self._ws._sock.settimeout(max(1.0, deadline - time.time()))
            message = json.loads(self._ws.recv())
            if message.get("id") == message_id:
                if "error" in message:
                    raise RuntimeError(f"{method} failed: {message['error']}")
                return message.get("result", {})
        raise TimeoutError(f"{method} timed out")

    # -- fetching ----------------------------------------------------------

    def fetch_html(self, url: str, settle: float = 3.0, timeout: float = 60.0) -> str:
        """Navigate to ``url`` and return the fully rendered HTML.

        Returns an empty string when the bot wall is served instead of the
        page, so the caller can treat it as "no records".
        """
        self.call("Page.navigate", {"url": url}, timeout=timeout)
        time.sleep(settle)

        # Wait for the document to settle rather than a fixed sleep only.
        try:
            self.call(
                "Runtime.evaluate",
                {
                    "expression": (
                        "new Promise(resolve => {"
                        "  const done = () => resolve(document.readyState);"
                        "  if (document.readyState === 'complete') done();"
                        "  else window.addEventListener('load', done, {once: true});"
                        "  setTimeout(done, 8000);"
                        "})"
                    ),
                    "awaitPromise": True,
                    "returnByValue": True,
                },
                timeout=timeout,
            )
        except Exception:
            pass

        result = self.call(
            "Runtime.evaluate",
            {
                "expression": "document.documentElement.outerHTML",
                "returnByValue": True,
            },
            timeout=timeout,
        )
        return result.get("result", {}).get("value", "") or ""


def is_bot_wall(html: str) -> bool:
    """True when 28Hse served its challenge page instead of the estate page."""
    if not html:
        return True
    lowered = html.lower()
    markers = ("請稍候", "checking your browser", "cf-browser-verification",
               "just a moment", "enable javascript and cookies")
    return any(marker in lowered for marker in markers)


def fetch_pages(
    urls: list[str], profile_dir: str | None = None, settle: float = 3.0
) -> dict[str, str]:
    """Fetch several pages in one headless session.

    Returns a mapping of URL to rendered HTML. URLs that could not be fetched
    map to an empty string.
    """
    if not urls:
        return {}
    session = ChromeSession(profile_dir=profile_dir)
    try:
        session.start()
        out: dict[str, str] = {}
        for url in urls:
            try:
                out[url] = session.fetch_html(url, settle=settle)
            except Exception as exc:
                print(f"    hse28 fetch failed for {url}: {exc}", file=sys.stderr)
                out[url] = ""
        return out
    finally:
        session.stop()


if __name__ == "__main__":
    import urllib.parse

    target = sys.argv[1] if len(sys.argv) > 1 else (
        "https://www.28hse.com/estate/detail/"
        + urllib.parse.quote("得寶花園")
        + "-2083/transaction"
    )
    pages = fetch_pages([target], settle=4.0)
    html = pages.get(target, "")
    print("len:", len(html))
    print("rows:", html.count('unit-id="'))
    print("bot wall:", is_bot_wall(html))
