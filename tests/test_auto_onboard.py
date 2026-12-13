import asyncio
import base64
import hashlib
import json
import struct
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from auto_register import main as cli_main
from auto_register import onboard_single_account, parse_credential_lines
from gptgodpool.browser_assist import MinimalCDPClient, build_react_fill_js, find_chromium_executable
from gptgodpool.email_pool import (
    CloudflareTempMailService,
    OutlookPoolService,
    extract_gptgod_verification_code,
    generate_strong_password,
)
from gptgodpool.god_client import hash_gptgod_password
from gptgodpool.main import create_app
from gptgodpool.proxy_pool import parse_proxy_pool_text
from gptgodpool.store import Store, today_cst_date


class MockAutoGodState:
    def __init__(self, *, fail_app_auth_token: bool = False):
        self.fail_app_auth_token = fail_app_auth_token
        self.created_keys: list[dict] = []
        self.rotated_ids: list[str] = []
        self.logins: list[dict] = []
        self.qr_approved_codes: list[str] = []
        self.credits: dict[str, float] = {}
        self.checked_in: set[str] = set()
        self.reject_emails: set[str] = set()

    def make_transport(self, account_id: str) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            body = json.loads(request.content.decode("utf-8")) if request.content else {}

            if path.endswith("/user/login"):
                self.logins.append(body)
                if body.get("email") in self.reject_emails:
                    return httpx.Response(200, json={"code": -1, "msg": "邮箱或密码错误"})
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"email": body.get("email")}})

            if path.endswith("/user/app-auth-token"):
                if self.fail_app_auth_token:
                    return httpx.Response(200, json={"code": -3, "msg": "disabled"})
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"token": f"APP_{account_id[:6]}"}})

            if path.endswith("/user/qr-auth/create"):
                return httpx.Response(
                    200,
                    json={"code": 0, "msg": "ok", "data": {"code": "QRAUTH99", "secret": "SEC99", "expires_in": 180}},
                )

            if path.endswith("/user/qr-auth/approve"):
                self.qr_approved_codes.append(str(body.get("code") or ""))
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"status": "approved"}})

            if path.endswith("/user/qr-auth/poll"):
                return httpx.Response(
                    200,
                    json={"code": 0, "msg": "ok", "data": {"status": "approved", "token": f"QRTOK_{account_id[:6]}"}},
                )

            if path.endswith("/user/app-token-login"):
                assert body.get("token")
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {}})

            if path.endswith("/user/app-refresh-token"):
                return httpx.Response(
                    200, json={"code": 0, "msg": "ok", "data": {"refresh_token": f"RT_AUTO_{account_id[:8]}"}}
                )

            if path.endswith("/user/app-refresh-login"):
                return httpx.Response(
                    200, json={"code": 0, "msg": "ok", "data": {"refresh_token": f"RT_ROT_{account_id[:8]}"}}
                )

            if path.endswith("/user/logins/describe"):
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {}})

            if path.endswith("/god-agent/info"):
                bal = self.credits.get(account_id, 2000.0)
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": {
                            "uid": f"u_{account_id[:6]}",
                            "email": self.logins[-1]["email"] if self.logins else f"{account_id[:6]}@outlook.com",
                            "tokens": bal,
                            "checkin_credits": {"god_agent": 5000},
                        },
                    },
                )

            if path.endswith("/user/api/list"):
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": {
                            "rows": [
                                {
                                    "id": 77,
                                    "title": "Existing Masked Key",
                                    "secret_hint": "sk-abcd••••wxyz",
                                    "group_code": "default",
                                    "status": 1,
                                }
                            ],
                            "total": 1,
                        },
                    },
                )

            if path.endswith("/user/api/create"):
                self.created_keys.append(body)
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": {
                            "id": 101 + len(self.created_keys),
                            "secret": f"sk-created-{account_id[:6]}-{len(self.created_keys)}",
                            "warning": "",
                        },
                    },
                )

            if path.endswith("/user/api/rotate"):
                self.rotated_ids.append(str(body.get("id")))
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": {"secret": f"sk-rotated-{body.get('id')}-{account_id[:6]}"},
                    },
                )

            if path.endswith("/user/device/token"):
                return httpx.Response(
                    200, json={"code": 0, "msg": "ok", "data": {"token": "DEV_TOK_AUTO", "expires_in": 3600}}
                )

            if path.endswith("/user/checkin"):
                self.checked_in.add(account_id)
                self.credits[account_id] = self.credits.get(account_id, 2000.0) + 5000.0
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"credits": 5000}})

            return httpx.Response(404, json={"code": -3, "msg": f"unhandled {path}"})

        return httpx.MockTransport(handler)


def test_extract_gptgod_verification_code_formats():
    # Plain Chinese email
    assert extract_gptgod_verification_code("Subject: GPT-GOD 注册验证码\n\n您的验证码为：A7K9，5分钟内有效。") == "A7K9"
    # HTML email with year 2026 noise
    html_mail = "<html><body><p>GPT-GOD © 2026</p><p>Your verification code is: <b>4829</b></p></body></html>"
    assert extract_gptgod_verification_code(html_mail) == "4829"
    # Base64 MIME body
    b64 = base64.b64encode("GPT-GOD 注册验证码: 9X2B".encode()).decode("ascii")
    mime = f"Content-Type: text/plain\r\nContent-Transfer-Encoding: base64\r\n\r\n{b64}\r\n"
    assert extract_gptgod_verification_code(mime) == "9X2B"
    # Non-GPT-GOD newsletter ignored
    assert extract_gptgod_verification_code("Weekly digest 2026 news 1234") is None


def test_generate_strong_password_matches_gptgod_rule():
    for _ in range(20):
        pwd = generate_strong_password(16)
        assert len(pwd) >= 12
        assert any(c.isalpha() for c in pwd)
        assert any(c.isdigit() for c in pwd)


def test_auto_oauth_create_and_rotate_upstream_apikey(tmp_path: Path):
    mock = MockAutoGodState()
    app = create_app(tmp_path, god_transport_factory=mock.make_transport, enable_schedulers=False)
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}

        # 1. Auto-onboard creates account, runs password login (MD5), auto-OAuth, creates official API key, and checks in
        res = client.post(
            "/api/accounts/auto-onboard",
            headers=admin,
            json={
                "email": "alice@outlook.com",
                "password": "MyPassword123!",
                "auto_create_apikey": True,
                "api_key_title": "pool-key",
                "auto_checkin": True,
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["created_account"] is True
        assert data["api_key_created"] is True
        acct = data["account"]
        assert acct["email"] == "alice@outlook.com"
        assert acct["oauth_authorized"] is True
        assert acct["has_api_key"] is True
        assert acct["state"] == "ready"
        assert acct["credits"] == 7000.0
        assert acct["last_checkin_date"] == today_cst_date()

        # Verify password was MD5-hashed per gptgod.online frontend module 61521
        assert mock.logins[0]["password"] == hash_gptgod_password("MyPassword123!")
        # Verify exact /user/api/create payload fields
        assert mock.created_keys[0] == {
            "title": "pool-key",
            "group_code": "default",
            "models": "",
            "tokens": None,
            "expire_time": "",
            "is_admin": 0,
            "ip_whitelist": "",
        }

        # 2. List upstream API keys reads `rows` + `secret_hint`
        listed = client.get(f"/api/accounts/{acct['id']}/apikeys", headers=admin)
        assert listed.status_code == 200
        keys = listed.json()["keys"]
        assert len(keys) == 1
        assert keys[0]["id"] == "77"
        assert keys[0]["secret_hint"] == "sk-abcd••••wxyz"

        # 3. Create another official API key explicitly via POST /api/accounts/{id}/apikeys
        created = client.post(
            f"/api/accounts/{acct['id']}/apikeys",
            headers=admin,
            json={"title": "second-key", "bind": True},
        )
        assert created.status_code == 201
        assert created.json()["key_item"]["key"].startswith("sk-created-")

        # 4. Rotate existing masked upstream key & bind
        rotated = client.post(
            f"/api/accounts/{acct['id']}/apikeys/77/rotate",
            headers=admin,
            json={"bind": True},
        )
        assert rotated.status_code == 200
        assert rotated.json()["key_item"]["key"].startswith("sk-rotated-77-")
        assert app.state.store.account_api_key(acct["id"]).startswith("sk-rotated-77-")


def test_auto_oauth_qr_self_approve_fallback_and_orphan_cleanup(tmp_path: Path):
    mock = MockAutoGodState(fail_app_auth_token=True)
    mock.reject_emails.add("bad@outlook.com")
    app = create_app(tmp_path, god_transport_factory=mock.make_transport, enable_schedulers=False)
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}

        # Batch auto-onboard: one fails login (cleaned up), one succeeds via QR self-approve fallback
        batch = client.post(
            "/api/accounts/auto-onboard/batch",
            headers=admin,
            json={
                "items": [
                    {"email": "bad@outlook.com", "password": "WrongPassword1"},
                    {"email": "bob@outlook.com", "password": "GoodPassword123!"},
                ]
            },
        )
        assert batch.status_code == 200
        body = batch.json()
        assert body["succeeded"] == 1 and body["failed"] == 1
        assert mock.qr_approved_codes == ["QRAUTH99"]
        # Failed brand-new account was cleaned up; only bob remains
        accounts = app.state.store.accounts()
        assert len(accounts) == 1
        assert accounts[0]["email"] == "bob@outlook.com"
        assert accounts[0]["state"] == "ready"


def test_email_pool_outlook_cloudflare_and_blacklist(tmp_path: Path):
    outlook_file = tmp_path / "outlook_accounts.txt"
    outlook_file.write_text(
        "# comment line\n"
        "first@outlook.com----pass1----cid1----rt1\n"
        "second@outlook.com----pass2----cid2----rt2\n"
        "invalid-line\n",
        encoding="utf-8",
    )
    pool = OutlookPoolService(
        account_file=outlook_file,
        blacklist_file=tmp_path / "data" / "outlook_email_blacklist.json",
    )

    def cf_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/admin/new_address":
            return httpx.Response(200, json={"address": "tmp123@demo.test", "jwt": "CF_JWT_1"})
        if request.url.path == "/api/mails":
            return httpx.Response(
                200,
                json={"results": [{"raw": "From: noreply@gptgod.online\n\n您的 GPT-GOD 验证码：Z4P8"}]},
            )
        return httpx.Response(404)

    cf_mail = CloudflareTempMailService(
        worker_domain="mail.demo.test",
        email_domain="demo.test",
        admin_password="secret",
        transport=httpx.MockTransport(cf_handler),
    )

    app = create_app(
        tmp_path / "data",
        outlook_pool=pool,
        cf_mail_service=cf_mail,
        enable_schedulers=False,
    )
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}

        st = client.get("/api/email-pool/status", headers=admin).json()
        assert st["outlook"]["total"] == 2
        assert st["outlook"]["pending"] == 2
        assert st["cloudflare_configured"] is True

        # Pick next Outlook email
        nxt = client.post("/api/email-pool/next", headers=admin, json={"provider": "outlook"}).json()
        assert nxt["email"] == "first@outlook.com"
        assert len(nxt["password"]) >= 12

        # Blacklist first@outlook.com -> next pending becomes second@outlook.com
        bl = client.post(
            "/api/email-pool/blacklist",
            headers=admin,
            json={"email": "first@outlook.com", "reason": "bad_token"},
        )
        assert bl.status_code == 200
        nxt2 = client.post("/api/email-pool/next", headers=admin, json={"provider": "outlook"}).json()
        assert nxt2["email"] == "second@outlook.com"

        # Cloudflare Temp Mail create + poll verification code
        cf_next = client.post("/api/email-pool/next", headers=admin, json={"provider": "cloudflare"}).json()
        assert cf_next["email"] == "tmp123@demo.test" and cf_next["token"] == "CF_JWT_1"
        polled = client.post(
            "/api/email-pool/poll-code",
            headers=admin,
            json={"email": cf_next["email"], "provider": "cloudflare", "token": cf_next["token"], "timeout": 10, "interval": 1},
        )
        assert polled.status_code == 200
        assert polled.json()["code"] == "Z4P8"


async def test_cli_helpers_and_check_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    pairs = parse_credential_lines(
        "# header\n"
        "a@example.com----PassWord123!\n"
        "b@example.com:AnotherPass456!\n"
        "A@example.com----DuplicateIgnored1\n"
    )
    assert pairs == [("a@example.com", "PassWord123!"), ("b@example.com", "AnotherPass456!")]

    mock = MockAutoGodState()
    store = Store(tmp_path / "cli_data")
    try:
        res = await onboard_single_account(
            store,
            email="cli@outlook.com",
            password="CliPassword123!",
            auto_checkin=True,
            transport=mock.make_transport("cli"),
        )
        assert res["account"]["oauth_authorized"] is True
        assert res["account"]["has_api_key"] is True
        assert res["account"]["credits"] == 7000.0
    finally:
        store.close()

    rc = cli_main(["--check", "--data-dir", str(tmp_path / "cli_data")])
    assert rc == 0
    out = json.loads(capsys.readouterr().out.strip())
    assert out["db_accounts"] == 1
    assert out["captcha_bypass"] is False


def test_build_react_fill_js_strips_honeypots_and_detects_local_browser():
    js = build_react_fill_js(
        {
            "email": "u@example.com",
            "password": "PassWord123!",
            "password_confirm": "PassWord123!",
            "website": "http://honeypot.invalid",
            "phone": "13800000000",
        }
    )
    assert "u@example.com" in js
    assert "password_confirm" in js
    assert "honeypot.invalid" not in js
    assert "13800000000" not in js
    exe = find_chromium_executable()
    assert Path(exe).is_file()


async def test_minimal_cdp_websocket_client_loopback():
    async def _ws_server(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        raw_hdr = await reader.readuntil(b"\r\n\r\n")
        key = ""
        for line in raw_hdr.decode("latin-1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(
            hashlib.sha1(f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode("ascii")).digest()
        ).decode("ascii")
        writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
        )
        await writer.drain()

        # Read one masked text frame from client
        head = await reader.readexactly(2)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", await reader.readexactly(2))[0]
        mask = await reader.readexactly(4)
        raw_payload = await reader.readexactly(length)
        req = json.loads(bytes(b ^ mask[i & 3] for i, b in enumerate(raw_payload)).decode("utf-8"))

        # Send a ping first to exercise Ping->Pong handling, then the matching JSON-RPC result
        writer.write(bytes([0x89, 0x02]) + b"hi")
        reply = json.dumps({"id": req["id"], "result": {"result": {"value": {"filled": ["email"]}}}}).encode("utf-8")
        if len(reply) < 126:
            frame = bytes([0x81, len(reply)]) + reply
        else:
            frame = bytes([0x81, 126]) + struct.pack("!H", len(reply)) + reply
        writer.write(frame)
        await writer.drain()
        # Drain client's pong / close gracefully
        await asyncio.sleep(0.05)
        writer.close()

    server = await asyncio.start_server(_ws_server, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        cdp = await MinimalCDPClient.connect(f"ws://127.0.0.1:{port}/devtools/page/test")
        try:
            val = await cdp.evaluate("1 + 1")
            assert val == {"filled": ["email"]}
        finally:
            await cdp.close()


def test_browser_assist_api_end_to_end_autofill_code_and_auto_onboard(tmp_path: Path):
    mock_god = MockAutoGodState()
    events: list[str] = []

    class FakeBrowserSession:
        def __init__(self, *, email: str, password: str, invite_code: str = "", proxy: str = "", **_kw):
            self.email = email
            self.password = password
            self.code_received = asyncio.Event()
            self.is_running = True

        async def start(self):
            events.append(f"start:{self.email}")
            return {"filled": ["email", "password", "password_confirm"]}

        async def fill_verification_code(self, code: str):
            events.append(f"fill_code:{code}")
            self.code_received.set()
            return {"filled": ["code"]}

        async def wait_until_registered(self, *, timeout: float = 300.0, poll_interval: float = 1.0):
            await asyncio.wait_for(self.code_received.wait(), timeout=5.0)
            events.append("registered")
            return True

        async def close(self):
            self.is_running = False
            events.append("closed")

    def cf_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/mails":
            return httpx.Response(
                200, json={"results": [{"raw": "From: noreply@gptgod.online\n\n您的 GPT-GOD 验证码：K8M2"}]}
            )
        return httpx.Response(404)

    cf_mail = CloudflareTempMailService(
        worker_domain="mail.demo.test",
        email_domain="demo.test",
        admin_password="secret",
        transport=httpx.MockTransport(cf_handler),
    )

    app = create_app(
        tmp_path / "data",
        god_transport_factory=mock_god.make_transport,
        cf_mail_service=cf_mail,
        browser_session_factory=FakeBrowserSession,
        enable_schedulers=False,
    )
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}
        start_res = client.post(
            "/api/email-pool/browser-assist/start",
            headers=admin,
            json={
                "email": "autofill@demo.test",
                "password": "StrongPassword123!",
                "provider": "cloudflare",
                "token": "CF_JWT_DEMO",
                "auto_create_apikey": True,
                "auto_checkin": True,
            },
        )
        assert start_res.status_code == 200

        st = {}
        for _ in range(40):
            st = client.get("/api/email-pool/browser-assist/status", headers=admin).json()
            if st["phase"] in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(0.1)

        assert st["phase"] == "succeeded", st
        assert st["code"] == "K8M2"
        assert "code" in st["filled_fields"]
        assert st["account"]["email"] == "autofill@demo.test"
        assert st["account"]["oauth_authorized"] is True
        assert st["account"]["has_api_key"] is True
        assert st["account"]["credits"] == 7000.0
        assert "start:autofill@demo.test" in events
        assert "fill_code:K8M2" in events
        assert "registered" in events


def test_real_checkin_delta_single_use_rt_rotation_and_ledger_self_heal(tmp_path: Path):
    """Verify: (1) zero-delta check-in reports 0 not fake 5000; (2) single-use RT rotation persists; (3) expired RT self-heals via saved password."""
    state = {"valid_rt": "RT_INIT", "credits": 10000.0, "refresh_calls": 0, "relogin_calls": 0}

    def transport_factory(_account_id: str) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            if path.endswith("/user/app-refresh-login"):
                state["refresh_calls"] += 1
                if body.get("refresh_token") != state["valid_rt"]:
                    return httpx.Response(200, json={"code": -4, "msg": "refresh token invalid or expired"})
                state["valid_rt"] = f"RT_V{state['refresh_calls']}"
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"refresh_token": state["valid_rt"]}})
            if path.endswith("/user/login"):
                state["relogin_calls"] += 1
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"email": body.get("email")}})
            if path.endswith("/user/app-auth-token"):
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"token": "HEAL_TOK"}})
            if path.endswith("/user/app-token-login"):
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {}})
            if path.endswith("/user/app-refresh-token"):
                state["valid_rt"] = "RT_HEALED"
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"refresh_token": "RT_HEALED"}})
            if path.endswith("/user/logins/describe"):
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {}})
            if path.endswith("/user/device/token"):
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"token": "DEV_1", "expires_in": 3600}})
            if path.endswith("/user/checkin"):
                # Upstream returns code=0 WITHOUT increasing credits (e.g. same-IP / register-day limit)
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {}})
            if path.endswith("/god-agent/info"):
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": {
                            "uid": "u_delta",
                            "email": "delta@outlook.com",
                            "tokens": state["credits"],
                            "checkin": True,
                        },
                    },
                )
            return httpx.Response(404, json={"code": -3, "msg": "not found"})

        return httpx.MockTransport(handler)

    app = create_app(tmp_path / "data", god_transport_factory=transport_factory, enable_schedulers=False)
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}
        acc = client.post("/api/accounts", headers=admin, json={"name": "delta"}).json()
        app.state.store.patch_account(acc["id"], {"email": "delta@outlook.com", "refresh_token": "RT_INIT"})
        app.state.secrets_ledger.get_or_create("delta@outlook.com", password="SavedPassword123!")

        # 1. Check-in when balance stays 10000 -> 10000 must report 0 (NOT fake 5000) and persist rotated RT
        ck = client.post(f"/api/accounts/{acc['id']}/checkin", headers=admin)
        assert ck.status_code == 200
        assert ck.json()["result"]["credits_earned"] == 0
        assert ck.json()["account"]["last_checkin_credits"] == 0
        assert app.state.store.account_refresh_token(acc["id"]) == "RT_V1"

        # 2. Second balance refresh reuses live session cookie without burning another refresh_token!
        state["credits"] = 9850.0
        ref = client.post(f"/api/accounts/{acc['id']}/refresh", headers=admin)
        assert ref.status_code == 200
        assert ref.json()["account"]["credits"] == 9850.0
        assert state["refresh_calls"] == 1  # No extra refresh-login call needed!

        # 3. Simulate externally invalidated RT + fresh client -> auto self-heals via secrets_ledger password
        state["valid_rt"] = "RT_CHANGED_EXTERNALLY"
        client.patch(f"/api/accounts/{acc['id']}", headers=admin, json={"proxy": ""})  # evicts client
        state["credits"] = 9700.0
        ref2 = client.post(f"/api/accounts/{acc['id']}/refresh", headers=admin)
        assert ref2.status_code == 200
        assert ref2.json()["account"]["credits"] == 9700.0
        assert state["relogin_calls"] == 1
        assert app.state.store.account_refresh_token(acc["id"]) == "RT_HEALED"


def test_concurrent_batch_assist_auto_submit_and_auto_advance(tmp_path: Path):
    outlook_file = tmp_path / "outlook_accounts.txt"
    outlook_file.write_text(
        "u1@outlook.com----p1----c1----r1\n"
        "u2@outlook.com----p2----c2----r2\n"
        "u3@outlook.com----p3----c3----r3\n"
        "u4@outlook.com----p4----c4----r4\n",
        encoding="utf-8",
    )
    pool = OutlookPoolService(
        account_file=outlook_file,
        blacklist_file=tmp_path / "data" / "outlook_email_blacklist.json",
    )

    async def fake_poll(account, **_kw):
        await asyncio.sleep(0.05)
        return f"C{account.address[1]}99"

    pool.poll_verification_code = fake_poll  # type: ignore[method-assign]

    mock_god = MockAutoGodState()
    seen_emails: list[str] = []
    positions: list[tuple[int, int] | None] = []
    submitted: list[str] = []

    class FakeConcurrentBrowser:
        def __init__(self, *, email: str, password: str, window_position=None, **_kw):
            self.email = email
            self.password = password
            self.window_position = window_position
            self.is_running = True
            self._submitted = False

        async def start(self):
            seen_emails.append(self.email)
            positions.append(self.window_position)
            return {"filled": ["email", "password", "password_confirm"]}

        async def fill_verification_code(self, code: str):
            assert len(code) == 4
            return {"filled": ["code"]}

        async def submit_registration(self):
            self._submitted = True
            submitted.append(self.email)
            return {"clicked": True, "reason": "ok"}

        async def is_registration_completed(self):
            return self._submitted

        async def close(self):
            self.is_running = False

    app = create_app(
        tmp_path / "data",
        god_transport_factory=mock_god.make_transport,
        outlook_pool=pool,
        browser_session_factory=FakeConcurrentBrowser,
        enable_schedulers=False,
    )
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}
        res = client.post(
            "/api/email-pool/batch-assist/start",
            headers=admin,
            json={
                "target_count": 3,
                "concurrency": 2,
                "provider": "outlook",
                "auto_submit": True,
                "auto_create_apikey": True,
                "auto_checkin": False,
            },
        )
        assert res.status_code == 200
        assert res.json()["concurrency"] == 2

        st = {}
        for _ in range(80):
            st = client.get("/api/email-pool/batch-assist/status", headers=admin).json()
            if not st["running"]:
                break
            time.sleep(0.1)

        assert st["phase"] == "completed", st
        assert st["succeeded"] == 3 and st["failed"] == 0
        # Exact target_count=3 processed without duplicate claims; u4 remains untouched
        assert sorted(seen_emails) == ["u1@outlook.com", "u2@outlook.com", "u3@outlook.com"]
        assert sorted(submitted) == ["u1@outlook.com", "u2@outlook.com", "u3@outlook.com"]
        assert len({p for p in positions if p is not None}) == 2
        accounts = app.state.store.accounts()
        assert len(accounts) == 3
        assert all(a["oauth_authorized"] and a["has_api_key"] and a["state"] == "ready" for a in accounts)
        # Remaining pending in Outlook pool is exactly u4
        rem = pool.pending([a["email"] for a in accounts])
        assert [a.address for a in rem] == ["u4@outlook.com"]


def test_batch_assist_slot_blacklist_advances_to_next_email(tmp_path: Path):
    outlook_file = tmp_path / "outlook_accounts.txt"
    outlook_file.write_text(
        "bad1@outlook.com----p1----c1----r1\n"
        "good2@outlook.com----p2----c2----r2\n",
        encoding="utf-8",
    )
    pool = OutlookPoolService(
        account_file=outlook_file,
        blacklist_file=tmp_path / "data" / "outlook_email_blacklist.json",
    )

    async def fake_poll(account, **_kw):
        if account.address == "bad1@outlook.com":
            await asyncio.sleep(30)
            return "0000"
        await asyncio.sleep(0.05)
        return "OK77"

    pool.poll_verification_code = fake_poll  # type: ignore[method-assign]
    mock_god = MockAutoGodState()

    class FakeSkipBrowser:
        def __init__(self, *, email: str, **_kw):
            self.email = email
            self.is_running = True
            self._done = False

        async def start(self):
            return {"filled": ["email", "password", "password_confirm"]}

        async def fill_verification_code(self, code: str):
            return {"filled": ["code"]}

        async def submit_registration(self):
            self._done = True
            return {"clicked": True, "reason": "ok"}

        async def is_registration_completed(self):
            return self._done

        async def close(self):
            self.is_running = False

    app = create_app(
        tmp_path / "data",
        god_transport_factory=mock_god.make_transport,
        outlook_pool=pool,
        browser_session_factory=FakeSkipBrowser,
        enable_schedulers=False,
    )
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}
        assert (
            client.post(
                "/api/email-pool/batch-assist/start",
                headers=admin,
                json={"target_count": 1, "concurrency": 1, "provider": "outlook", "auto_submit": True},
            ).status_code
            == 200
        )

        # Wait until slot #1 picks bad1@outlook.com, then blacklist it
        for _ in range(30):
            st = client.get("/api/email-pool/batch-assist/status", headers=admin).json()
            if st["slots"] and st["slots"][0]["email"] == "bad1@outlook.com" and st["slots"][0]["phase"] == "waiting_captcha":
                break
            time.sleep(0.05)
        assert (
            client.post("/api/email-pool/batch-assist/slots/1/blacklist", headers=admin).status_code == 200
        )

        st = {}
        for _ in range(60):
            st = client.get("/api/email-pool/batch-assist/status", headers=admin).json()
            if not st["running"]:
                break
            time.sleep(0.1)

        assert st["phase"] == "completed", st
        assert st["succeeded"] == 1 and st["skipped"] == 1
        assert "bad1@outlook.com" in pool.blacklist_map
        accounts = app.state.store.accounts()
        assert len(accounts) == 1 and accounts[0]["email"] == "good2@outlook.com"


def test_reconnect_oauth_autofills_saved_password_from_db_and_ledger(tmp_path: Path):
    mock = MockAutoGodState()
    app = create_app(tmp_path / "data", god_transport_factory=mock.make_transport, enable_schedulers=False)
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}

        # 1. Create account whose password only exists in registration-secrets.json initially
        acc = client.post("/api/accounts", headers=admin, json={"name": "reconnect_test"}).json()
        app.state.store.patch_account(acc["id"], {"email": "saved@hotmail.com"})
        app.state.secrets_ledger.get_or_create("saved@hotmail.com", password="LedgerPassword123!")

        # Opening OAuth dialog (/login) returns saved_password automatically
        login_res = client.post(f"/api/accounts/{acc['id']}/login", headers=admin)
        assert login_res.status_code == 200
        assert login_res.json()["has_saved_password"] is True
        assert login_res.json()["saved_password"] == "LedgerPassword123!"

        # 2. Calling auto-oauth with blank password resolves from ledger, logs in, and saves encrypted password_enc to DB
        oauth_res = client.post(
            f"/api/accounts/{acc['id']}/auto-oauth",
            headers=admin,
            json={"email": "saved@hotmail.com", "password": "", "auto_create_apikey": True},
        )
        assert oauth_res.status_code == 200, oauth_res.text
        assert oauth_res.json()["account"]["has_password"] is True
        assert oauth_res.json()["account"]["oauth_authorized"] is True
        assert app.state.store.account_password(acc["id"]) == "LedgerPassword123!"
        assert "password_enc" not in oauth_res.json()["account"]

        # 3. Even if secrets ledger is deleted, DB password_enc still auto-fills on next /login and works with blank password
        app.state.secrets_ledger.path.unlink()
        login_res2 = client.post(f"/api/accounts/{acc['id']}/login", headers=admin)
        assert login_res2.json()["saved_password"] == "LedgerPassword123!"
        oauth_res2 = client.post(
            f"/api/accounts/{acc['id']}/auto-oauth",
            headers=admin,
            json={"email": "", "password": "", "auto_create_apikey": False},
        )
        assert oauth_res2.status_code == 200


def test_proxy_pool_parsing_formats():
    raw = (
        "# comment\n"
        '(10001, "Region A"),\n'
        "10002 Region B\n"
        "10003-10005\n"
        "127.0.0.1:10006\n"
        "198.51.100.10:8080:user1:pass1 # Webshare\n"
        "socks5://127.0.0.1:10007 # Custom Socks\n"
        "10001 Duplicate Ignored\n"
    )
    entries = parse_proxy_pool_text(raw, default_scheme="http", default_host="127.0.0.1")
    urls = [e.url for e in entries]
    assert urls == [
        "http://127.0.0.1:10001",
        "http://127.0.0.1:10002",
        "http://127.0.0.1:10003",
        "http://127.0.0.1:10004",
        "http://127.0.0.1:10005",
        "http://127.0.0.1:10006",
        "http://user1:pass1@198.51.100.10:8080",
        "socks5://127.0.0.1:10007",
    ]
    assert entries[0].label == "Region A"
    assert entries[1].label == "Region B"
    assert entries[-1].label == "Custom Socks"


def test_proxy_pool_1to1_binding_for_existing_and_concurrent_registration(tmp_path: Path):
    outlook_file = tmp_path / "outlook_accounts.txt"
    outlook_file.write_text(
        "p1@outlook.com----pw1----c1----r1\n"
        "p2@outlook.com----pw2----c2----r2\n"
        "p3@outlook.com----pw3----c3----r3\n",
        encoding="utf-8",
    )
    mail_pool = OutlookPoolService(
        account_file=outlook_file,
        blacklist_file=tmp_path / "data" / "outlook_email_blacklist.json",
    )

    async def fake_poll(account, **_kw):
        await asyncio.sleep(0.05)
        return "P999"

    mail_pool.poll_verification_code = fake_poll  # type: ignore[method-assign]
    mock_god = MockAutoGodState()
    browser_proxies: list[str] = []

    class FakeProxyBrowser:
        def __init__(self, *, email: str, proxy: str = "", **_kw):
            self.email = email
            self.proxy = proxy
            self.is_running = True
            self._done = False

        async def start(self):
            browser_proxies.append(self.proxy)
            return {"filled": ["email", "password", "password_confirm"]}

        async def fill_verification_code(self, code: str):
            return {"filled": ["code"]}

        async def submit_registration(self):
            self._done = True
            return {"clicked": True, "reason": "ok"}

        async def is_registration_completed(self):
            return self._done

        async def close(self):
            self.is_running = False

    app = create_app(
        tmp_path / "data",
        god_transport_factory=mock_god.make_transport,
        outlook_pool=mail_pool,
        browser_session_factory=FakeProxyBrowser,
        enable_schedulers=False,
    )
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}

        # Fresh install has empty proxy pool (no hardcoded ports)
        initial_pp = client.get("/api/proxy-pool", headers=admin).json()
        assert initial_pp["count"] == 0

        # Save 3 ports (10011, 10012, 10013) in exclusive 1-to-1 mode
        saved_pp = client.put(
            "/api/proxy-pool",
            headers=admin,
            json={
                "raw_text": '(10011, "Node 1"),\n10012 Node 2\n10013 Node 3',
                "default_scheme": "http",
                "default_host": "127.0.0.1",
                "exclusive": True,
            },
        ).json()
        assert saved_pp["count"] == 3 and saved_pp["free_count"] == 3

        # Existing unbound account claims 10011 via /api/proxy-pool/assign
        existing = client.post("/api/accounts", headers=admin, json={"name": "old_acc"}).json()
        assign_res = client.post("/api/proxy-pool/assign", headers=admin, json={"force_reassign": False}).json()
        assert assign_res["assigned"] == 1
        assert app.state.store.account(existing["id"])["proxy"] == "http://127.0.0.1:10011"
        assert assign_res["summary"]["free_count"] == 2

        # Concurrent registration asks for target_count=3, concurrency=2 -> only 2 free ports remain (10012, 10013)
        start = client.post(
            "/api/email-pool/batch-assist/start",
            headers=admin,
            json={
                "target_count": 3,
                "concurrency": 2,
                "provider": "outlook",
                "use_proxy_pool": True,
                "auto_submit": True,
            },
        )
        assert start.status_code == 200

        st = {}
        for _ in range(80):
            st = client.get("/api/email-pool/batch-assist/status", headers=admin).json()
            if not st["running"]:
                break
            time.sleep(0.1)

        # Exactly 2 new accounts succeed on distinct ports 10012 & 10013; stops cleanly when pool is exhausted
        assert st["succeeded"] == 2
        assert st["phase"] == "exhausted"
        assert sorted(browser_proxies) == ["http://127.0.0.1:10012", "http://127.0.0.1:10013"]

        bound_proxies = sorted(a["proxy"] for a in app.state.store.accounts())
        assert bound_proxies == [
            "http://127.0.0.1:10011",
            "http://127.0.0.1:10012",
            "http://127.0.0.1:10013",
        ]
        # Next allocate returns 409 because exclusive pool has 0 free nodes
        assert client.post("/api/proxy-pool/allocate", headers=admin).status_code == 409


def test_manual_add_account_auto_assign_proxy_from_pool(tmp_path: Path):
    mock = MockAutoGodState()
    app = create_app(tmp_path / "data", god_transport_factory=mock.make_transport, enable_schedulers=False)
    with TestClient(app) as client:
        admin = {"Authorization": "Bearer " + app.state.store.admin_key}

        # Empty proxy pool + auto_assign_proxy -> 400
        empty_res = client.post(
            "/api/accounts",
            headers=admin,
            json={"name": "no_pool", "auto_assign_proxy": True},
        )
        assert empty_res.status_code == 400

        # Configure 2-port exclusive pool
        assert (
            client.put(
                "/api/proxy-pool",
                headers=admin,
                json={"raw_text": "10021-10022", "default_scheme": "http", "default_host": "127.0.0.1", "exclusive": True},
            ).status_code
            == 200
        )

        # Create two accounts with auto_assign_proxy=True -> get distinct ports 10021 and 10022
        a1 = client.post("/api/accounts", headers=admin, json={"name": "m1", "auto_assign_proxy": True})
        a2 = client.post("/api/accounts", headers=admin, json={"name": "m2", "auto_assign_proxy": True})
        assert a1.status_code == 201 and a1.json()["proxy"] == "http://127.0.0.1:10021"
        assert a2.status_code == 201 and a2.json()["proxy"] == "http://127.0.0.1:10022"

        # Pool exhausted in exclusive mode -> 409
        a3 = client.post("/api/accounts", headers=admin, json={"name": "m3", "auto_assign_proxy": True})
        assert a3.status_code == 409

        # Manual proxy still works even when pool is exhausted
        a4 = client.post(
            "/api/accounts",
            headers=admin,
            json={"name": "m4", "proxy": "http://127.0.0.1:19999", "auto_assign_proxy": False},
        )
        assert a4.status_code == 201 and a4.json()["proxy"] == "http://127.0.0.1:19999"






