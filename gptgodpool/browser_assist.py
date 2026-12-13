"""Visible Chrome/Edge CDP helper that autofills non-CAPTCHA registration fields on gptgod.online.

This module intentionally does NOT solve, click, or bypass any image CAPTCHA (/user/bot/code)
or anti-bot challenge. It launches a normal visible Chrome/Edge window with an isolated temporary
profile, fills #email, #password, #password_confirm (and #code once the email verification code
arrives from the user's mailbox pool), avoids honeypot inputs (#website, #phone), and waits for
the user to complete the CAPTCHA and submit registration manually.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .god_client import GPTGOD_SITE_ORIGIN


class BrowserAssistError(Exception):
    """Raised when launching or communicating with the local visible browser fails."""


def find_chromium_executable(explicit_path: str = "") -> str:
    """Locate a local Chrome or Edge binary without downloading external runtimes."""
    candidates: list[str] = []
    for raw in (explicit_path, os.getenv("GPTGODPOOL_BROWSER_PATH", "")):
        cleaned = raw.strip().strip('"')
        if cleaned:
            candidates.append(cleaned)

    if os.name == "nt":
        program_files = os.getenv("ProgramFiles", r"C:\Program Files")
        program_files_x86 = os.getenv("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app_data = os.getenv("LOCALAPPDATA", "")
        candidates.extend(
            [
                str(Path(program_files) / "Google" / "Chrome" / "Application" / "chrome.exe"),
                str(Path(program_files_x86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
                str(Path(local_app_data) / "Google" / "Chrome" / "Application" / "chrome.exe"),
                str(Path(program_files_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
                str(Path(program_files) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            ]
        )
    else:
        candidates.extend(
            [
                "/usr/bin/google-chrome",
                "/usr/bin/google-chrome-stable",
                "/usr/bin/chromium",
                "/usr/bin/chromium-browser",
                "/usr/bin/microsoft-edge",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ]
        )

    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    for cmd in ("chrome", "google-chrome", "msedge", "chromium", "chromium-browser"):
        found = shutil.which(cmd)
        if found:
            return found
    raise BrowserAssistError(
        "未找到本机 Chrome 或 Edge 浏览器，请安装 Chrome/Edge 或通过 GPTGODPOOL_BROWSER_PATH 指定可执行文件路径"
    )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_react_fill_js(fields: dict[str, str]) -> str:
    """Build safe JS that sets React-controlled Ant Design inputs without touching honeypots."""
    # Only allow verified gptgod.online register form IDs (never #website or #phone honeypots).
    allowed = {"email", "password", "password_confirm", "code", "invite_code"}
    clean_fields = {k: str(v) for k, v in fields.items() if k in allowed and v is not None}
    payload_json = json.dumps(clean_fields, ensure_ascii=False)
    return (
        "(() => {"
        f"  const values = {payload_json};"
        "  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;"
        "  const filled = [];"
        "  const missing = [];"
        "  for (const [id, val] of Object.entries(values)) {"
        "    const el = document.getElementById(id) || document.querySelector(`input[name=\"${id}\"]`);"
        "    if (!el || el.disabled) { missing.push(id); continue; }"
        "    el.focus();"
        "    setter.call(el, val);"
        "    el.dispatchEvent(new Event('input', { bubbles: true }));"
        "    el.dispatchEvent(new Event('change', { bubbles: true }));"
        "    el.dispatchEvent(new Event('blur', { bubbles: true }));"
        "    filled.push(id);"
        "  }"
        "  return { filled, missing, href: window.location.href, pathname: window.location.pathname };"
        "})()"
    )


class MinimalCDPClient:
    """Minimal RFC 6455 asyncio WebSocket client for loopback Chrome DevTools Protocol."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._reader = reader
        self._writer = writer
        self._seq = 0
        self._lock = asyncio.Lock()
        self._closed = False

    @classmethod
    async def connect(cls, ws_url: str, *, timeout: float = 10.0) -> MinimalCDPClient:
        parsed = urlsplit(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1(f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode("ascii")).digest()
        ).decode("ascii")

        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        writer.write(req.encode("ascii"))
        await writer.drain()

        header_bytes = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
        header_text = header_bytes.decode("latin-1", errors="replace")
        lines = header_text.split("\r\n")
        if not lines or "101" not in lines[0]:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            raise BrowserAssistError(f"CDP WebSocket 握手失败: {lines[0] if lines else 'empty'}")

        accept_ok = False
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() == "sec-websocket-accept" and v.strip() == expected_accept:
                    accept_ok = True
                    break
        if not accept_ok:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            raise BrowserAssistError("CDP WebSocket Sec-WebSocket-Accept 校验失败")
        return cls(reader, writer)

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise BrowserAssistError("CDP 连接已关闭")
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._writer.write(bytes(header) + masked)
        await self._writer.drain()

    async def _recv_message(self, *, timeout: float = 15.0) -> str:
        fragments: list[bytes] = []
        while True:
            head = await asyncio.wait_for(self._reader.readexactly(2), timeout=timeout)
            fin = bool(head[0] & 0x80)
            opcode = head[0] & 0x0F
            masked = bool(head[1] & 0x80)
            length = head[1] & 0x7F
            if length == 126:
                ext = await asyncio.wait_for(self._reader.readexactly(2), timeout=timeout)
                length = struct.unpack("!H", ext)[0]
            elif length == 127:
                ext = await asyncio.wait_for(self._reader.readexactly(8), timeout=timeout)
                length = struct.unpack("!Q", ext)[0]
            mask_key = (
                await asyncio.wait_for(self._reader.readexactly(4), timeout=timeout) if masked else b""
            )
            data = (
                await asyncio.wait_for(self._reader.readexactly(length), timeout=timeout)
                if length
                else b""
            )
            if masked and mask_key:
                data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # Close
                self._closed = True
                raise BrowserAssistError("浏览器页面已关闭")
            if opcode == 0x9:  # Ping -> Pong
                await self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x0, 0x1, 0x2):
                fragments.append(data)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        async with self._lock:
            self._seq += 1
            call_id = self._seq
            msg = json.dumps({"id": call_id, "method": method, "params": params or {}}, ensure_ascii=False)
            await self._send_frame(0x1, msg.encode("utf-8"))
            deadline = time.monotonic() + timeout
            while True:
                remaining = max(0.1, deadline - time.monotonic())
                raw = await self._recv_message(timeout=remaining)
                parsed = json.loads(raw)
                if parsed.get("id") == call_id:
                    if "error" in parsed:
                        raise BrowserAssistError(f"CDP {method} 失败: {parsed['error']}")
                    return parsed.get("result") or {}

    async def evaluate(self, expression: str, *, timeout: float = 15.0) -> Any:
        result = await self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            raise BrowserAssistError(f"页面脚本执行异常: {result['exceptionDetails']}")
        return (result.get("result") or {}).get("value")

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            await self._send_frame(0x8, b"")
        with contextlib.suppress(Exception):
            self._writer.close()
            await self._writer.wait_closed()


class BrowserRegisterSession:
    """Manages one visible Chrome/Edge window for human-in-the-loop GPT-GOD registration."""

    def __init__(
        self,
        *,
        email: str,
        password: str,
        invite_code: str = "",
        proxy: str = "",
        browser_path: str = "",
        site_origin: str = "",
        window_position: tuple[int, int] | None = None,
        window_size: tuple[int, int] = (920, 820),
    ):
        self.email = email.strip()
        self.password = password
        self.invite_code = invite_code.strip()
        self.proxy = proxy.strip()
        self.browser_path = browser_path.strip()
        self.site_origin = (site_origin or GPTGOD_SITE_ORIGIN).rstrip("/")
        self.window_position = window_position
        self.window_size = window_size
        self._port = 0
        self._profile_dir: Path | None = None
        self._proc: subprocess.Popen | None = None
        self._cdp: MinimalCDPClient | None = None

    @property
    def register_url(self) -> str:
        if self.invite_code:
            return f"{self.site_origin}/register/{quote(self.invite_code, safe='')}"
        return f"{self.site_origin}/register"

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    async def start(self, *, form_wait_seconds: float = 30.0) -> dict[str, Any]:
        """Launch visible Chrome/Edge, wait for the register form, and autofill email & password."""
        exe = find_chromium_executable(self.browser_path)
        self._port = _find_free_port()
        self._profile_dir = Path(tempfile.mkdtemp(prefix="gptgodpool-reg-"))

        win_w, win_h = self.window_size
        cmd = [
            exe,
            f"--remote-debugging-port={self._port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={self._profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            f"--window-size={win_w},{win_h}",
        ]
        if self.window_position is not None:
            pos_x, pos_y = self.window_position
            cmd.append(f"--window-position={pos_x},{pos_y}")
        # Only pass unauthenticated proxy flags directly to Chrome (Chrome does not accept user:pass in --proxy-server)
        if self.proxy and "@" not in self.proxy:
            cmd.append(f"--proxy-server={self.proxy}")
        cmd.append(self.register_url)

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        ws_url = await self._wait_for_page_ws(timeout=15.0)
        self._cdp = await MinimalCDPClient.connect(ws_url, timeout=10.0)
        await self._cdp.call("Runtime.enable")

        # Wait until Ant Design register form inputs (#email, #password, #password_confirm) mount
        deadline = time.monotonic() + form_wait_seconds
        ready = False
        while time.monotonic() < deadline:
            if not self.is_running:
                raise BrowserAssistError("浏览器在表单加载完成前已关闭")
            check = await self._cdp.evaluate(
                "Boolean(document.getElementById('email') && document.getElementById('password') && document.getElementById('password_confirm'))"
            )
            if check:
                ready = True
                break
            await asyncio.sleep(0.4)

        if not ready:
            raise BrowserAssistError("等待 gptgod.online 注册表单加载超时，请检查网络或代理状态")

        fields = {
            "email": self.email,
            "password": self.password,
            "password_confirm": self.password,
        }
        if self.invite_code:
            fields["invite_code"] = self.invite_code
        fill_result = await self._cdp.evaluate(build_react_fill_js(fields))
        # Focus email / keep page visible; never touch CAPTCHA or honeypots
        return fill_result if isinstance(fill_result, dict) else {"filled": list(fields.keys())}

    async def _wait_for_page_ws(self, *, timeout: float = 15.0) -> str:
        deadline = time.monotonic() + timeout
        url = f"http://127.0.0.1:{self._port}/json/list"
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                if not self.is_running:
                    raise BrowserAssistError("启动浏览器进程失败或提前退出")
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        targets = resp.json()
                        if isinstance(targets, list):
                            # Prefer the gptgod.online page tab, fallback to any page target
                            for target in targets:
                                if (
                                    isinstance(target, dict)
                                    and target.get("type") == "page"
                                    and "gptgod" in str(target.get("url") or "").lower()
                                    and target.get("webSocketDebuggerUrl")
                                ):
                                    return str(target["webSocketDebuggerUrl"])
                            for target in targets:
                                if (
                                    isinstance(target, dict)
                                    and target.get("type") == "page"
                                    and target.get("webSocketDebuggerUrl")
                                ):
                                    return str(target["webSocketDebuggerUrl"])
                except Exception:
                    pass
                await asyncio.sleep(0.25)
        raise BrowserAssistError("连接本机浏览器 DevTools 调试端口超时")

    async def fill_verification_code(self, code: str) -> dict[str, Any]:
        """Autofill the 4-character email verification code into #code once received from mailbox."""
        if self._cdp is None or not self.is_running:
            raise BrowserAssistError("浏览器会话未处于运行状态")
        clean_code = code.strip()
        if not clean_code:
            raise BrowserAssistError("验证码不能为空")
        res = await self._cdp.evaluate(build_react_fill_js({"code": clean_code}))
        return res if isinstance(res, dict) else {"filled": ["code"]}

    async def submit_registration(self) -> dict[str, Any]:
        """Click the register form's submit button once email, 4-char code, and passwords are all filled."""
        if self._cdp is None or not self.is_running:
            raise BrowserAssistError("浏览器会话未处于运行状态")
        js = (
            "(() => {"
            "  const emailEl = document.getElementById('email');"
            "  const codeEl = document.getElementById('code');"
            "  const pwdEl = document.getElementById('password');"
            "  const confirmEl = document.getElementById('password_confirm');"
            "  const btn = document.querySelector('form button[type=\"submit\"]') || document.querySelector('button[type=\"submit\"]');"
            "  if (!btn) return { clicked: false, reason: 'submit_button_not_found' };"
            "  if (btn.disabled) return { clicked: false, reason: 'submit_button_disabled' };"
            "  const codeVal = (codeEl && codeEl.value || '').trim();"
            "  if (!emailEl || !emailEl.value.trim() || !pwdEl || !pwdEl.value || !confirmEl || !confirmEl.value) {"
            "    return { clicked: false, reason: 'required_fields_incomplete' };"
            "  }"
            "  if (codeEl && codeVal.length !== 4) {"
            "    return { clicked: false, reason: 'verification_code_incomplete' };"
            "  }"
            "  btn.click();"
            "  return { clicked: true, reason: 'ok' };"
            "})()"
        )
        res = await self._cdp.evaluate(js)
        return res if isinstance(res, dict) else {"clicked": False, "reason": "invalid_eval_result"}

    async def current_location(self) -> dict[str, str]:
        if self._cdp is None or not self.is_running:
            return {"href": "", "pathname": ""}
        res = await self._cdp.evaluate(
            "({ href: window.location.href || '', pathname: window.location.pathname || '' })"
        )
        if isinstance(res, dict):
            return {"href": str(res.get("href") or ""), "pathname": str(res.get("pathname") or "")}
        return {"href": "", "pathname": ""}

    async def is_registration_completed(self) -> bool:
        """Detect when gptgod.online finishes registration and navigates away from /register."""
        loc = await self.current_location()
        href = loc.get("href", "").lower()
        pathname = loc.get("pathname", "").lower()
        if not href or "gptgod.online" not in href:
            return False
        return not pathname.startswith("/register") and not pathname.startswith("/login")

    async def wait_until_registered(self, *, timeout: float = 300.0, poll_interval: float = 1.0) -> bool:
        """Wait until the human finishes CAPTCHA & submits registration (redirecting off /register)."""
        deadline = time.monotonic() + max(5.0, timeout)
        while time.monotonic() < deadline:
            if not self.is_running:
                return False
            try:
                if await self.is_registration_completed():
                    return True
            except BrowserAssistError:
                return False
            await asyncio.sleep(poll_interval)
        return False

    async def close(self) -> None:
        if self._cdp is not None:
            await self._cdp.close()
            self._cdp = None
        if self._proc is not None:
            if self._proc.poll() is None:
                with contextlib.suppress(Exception):
                    self._proc.terminate()
                try:
                    await asyncio.get_running_loop().run_in_executor(
                        None, lambda: self._proc and self._proc.wait(timeout=5)
                    )
                except Exception:
                    with contextlib.suppress(Exception):
                        self._proc.kill()
            self._proc = None
        if self._profile_dir is not None:
            shutil.rmtree(self._profile_dir, ignore_errors=True)
            self._profile_dir = None
