#!/usr/bin/env python3
"""Export rendered Reveal.js HTML slides in _site/slides/ to 16:9 PDFs via Chromium CDP."""

import argparse
import base64
import functools
import glob
import http.server
import json
import os
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_chrome_binary() -> str:
    env_bin = os.environ.get("CHROME_BIN")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin

    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found

    home = Path.home()
    patterns = [
        str(home / ".cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"),
        str(home / ".cache/ms-playwright/chromium-*/chrome-linux64/chrome"),
    ]
    for pattern in patterns:
        matches = sorted(glob.glob(pattern), reverse=True)
        for path in matches:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path

    raise RuntimeError(
        "Chrome/Chromium binary not found. Install google-chrome/chromium or set CHROME_BIN."
    )


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


class WSClient:
    """Minimal RFC 6455 WebSocket client using only Python stdlib."""

    def __init__(self, ws_url: str) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        self.sock = socket.create_connection((host, port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("WebSocket handshake failed")
            buf += chunk
        self.extra = buf.split(b"\r\n\r\n", 1)[1]
        self.msg_id = 0

    def _recv_exact(self, n: int) -> bytes:
        chunks = []
        have = 0
        if self.extra:
            take = min(n, len(self.extra))
            chunks.append(self.extra[:take])
            self.extra = self.extra[take:]
            have += take
        while have < n:
            data = self.sock.recv(n - have)
            if not data:
                raise EOFError("WebSocket closed")
            chunks.append(data)
            have += len(data)
        return b"".join(chunks)

    def _send_frame(self, opcode: int, data: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise EOFError("WebSocket close frame received")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode in (0x1, 0x2):
                return payload.decode("utf-8")

    def call(self, method: str, params: dict | None = None) -> dict:
        self.msg_id += 1
        cid = self.msg_id
        self._send_frame(0x1, json.dumps({"id": cid, "method": method, "params": params or {}}).encode("utf-8"))
        while True:
            msg = json.loads(self.recv_text())
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP error for {method}: {msg['error']}")
                return msg.get("result", {})

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


READY_JS = """
(() => {
  const isPrint = document.documentElement.classList.contains('print-pdf');
  const expectedPages = document.querySelectorAll('.reveal .slides section:not(.stack)').length;
  const pages = document.querySelectorAll('.pdf-page').length;
  const expectedBars = document.querySelectorAll('.pdf-page section[data-topic]').length;
  const bars = document.querySelectorAll('.pdf-page .topic-progress-bar').length;
  const imgsDone = Array.from(document.images).every(img => img.complete && img.naturalWidth > 0);
  return { isPrint, expectedPages, pages, expectedBars, bars, imgsDone };
})()
"""


def export_one(ws: WSClient, url: str, out_pdf: Path, timeout_sec: float = 20.0) -> int:
    ws.call("Page.navigate", {"url": url})
    deadline = time.monotonic() + timeout_sec
    last_state = None
    while time.monotonic() < deadline:
        res = ws.call("Runtime.evaluate", {"expression": READY_JS, "returnByValue": True})
        state = res.get("result", {}).get("value")
        last_state = state
        if (
            state
            and state.get("isPrint")
            and state.get("expectedPages", 0) > 0
            and state.get("pages", 0) >= state["expectedPages"]
            and state.get("bars") == state.get("expectedBars")
            and state.get("imgsDone")
        ):
            break
        time.sleep(0.1)
    else:
        raise TimeoutError(f"Timed out waiting for {url} to become pdf-ready: {last_state}")

    time.sleep(0.3)
    pdf_res = ws.call(
        "Page.printToPDF",
        {
            "preferCSSPageSize": True,
            "printBackground": True,
            "marginTop": 0,
            "marginBottom": 0,
            "marginLeft": 0,
            "marginRight": 0,
        },
    )
    pdf_bytes = base64.b64decode(pdf_res["data"])
    out_pdf.write_bytes(pdf_bytes)
    print(
        f"Exported {out_pdf} ({last_state['pages']} pages, {len(pdf_bytes)} bytes)"
    )
    return int(last_state["pages"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Export Reveal.js HTML slides to 16:9 PDFs.")
    parser.add_argument(
        "targets",
        nargs="*",
        help="Optional slide HTML files inside --site-dir (defaults to all _site/slides/*.html).",
    )
    parser.add_argument(
        "--site-dir",
        default="_site",
        help="Rendered Quarto site directory (default: _site).",
    )
    parser.add_argument(
        "--allow-remote-fonts",
        action="store_true",
        help="Do not block Google Fonts requests during PDF export.",
    )
    args = parser.parse_args()

    site_dir = Path(args.site_dir).resolve()
    if not site_dir.is_dir():
        print(f"Error: site directory not found: {site_dir}", file=sys.stderr)
        return 1

    if args.targets:
        html_files = [Path(t).resolve() for t in args.targets]
    else:
        html_files = sorted((site_dir / "slides").glob("*.html"))

    if not html_files:
        print(f"No slide HTML files found in {site_dir / 'slides'}")
        return 0

    for html_file in html_files:
        if not html_file.is_file():
            print(f"Error: slide HTML not found: {html_file}", file=sys.stderr)
            return 1

    chrome_bin = find_chrome_binary()
    http_port = find_free_port()
    cdp_port = find_free_port()

    handler = functools.partial(QuietHandler, directory=str(site_dir))
    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("127.0.0.1", http_port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    with tempfile.TemporaryDirectory(prefix="slide-pdf-") as tmpdir:
        tmp_path = Path(tmpdir)
        profile_dir = tmp_path / "profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        env = dict(
            os.environ,
            HOME=str(tmp_path),
            XDG_CONFIG_HOME=str(tmp_path),
            XDG_CACHE_HOME=str(tmp_path),
        )

        cmd = [chrome_bin]
        if "headless-shell" not in Path(chrome_bin).name:
            cmd.append("--headless=new")
        cmd.extend(
            [
                "--disable-gpu",
                "--no-sandbox",
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1280,720",
                "about:blank",
            ]
        )

        log_path = tmp_path / "chrome.log"
        log_file = log_path.open("w+", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=log_file)
        ws = None
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            targets = None
            cdp_deadline = time.monotonic() + 30.0
            while time.monotonic() < cdp_deadline:
                try:
                    with opener.open(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1) as resp:
                        targets = json.loads(resp.read().decode("utf-8"))
                    if targets:
                        break
                except Exception:
                    if proc.poll() is not None:
                        log_file.flush()
                        log_file.seek(0)
                        raise RuntimeError(
                            f"Chrome exited early ({proc.returncode}): {log_file.read()}"
                        )
                    time.sleep(0.2)

            if not targets:
                log_file.flush()
                log_file.seek(0)
                raise RuntimeError(f"Timed out waiting for Chrome CDP endpoint:\n{log_file.read()}")

            page_target = next((t for t in targets if t.get("type") == "page"), targets[0])
            ws = WSClient(page_target["webSocketDebuggerUrl"])
            ws.call("Page.enable")
            ws.call("Network.enable")
            if not args.allow_remote_fonts:
                ws.call(
                    "Network.setBlockedURLs",
                    {"urls": ["https://fonts.googleapis.com/*", "https://fonts.gstatic.com/*"]},
                )

            for html_file in html_files:
                rel = html_file.relative_to(site_dir).as_posix()
                url = f"http://127.0.0.1:{http_port}/{rel}?print-pdf"
                out_pdf = html_file.with_suffix(".pdf")
                export_one(ws, url, out_pdf)
        finally:
            if ws:
                ws.close()
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            httpd.shutdown()
            httpd.server_close()
            log_file.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
