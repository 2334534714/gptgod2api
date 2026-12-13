"""Email pool service (Outlook OAuth2 IMAP + Cloudflare Temp Mail) for GPTGodPool."""

from __future__ import annotations

import asyncio
import base64
import html
import imaplib
import json
import os
import re
import secrets
import string
import time
from contextlib import contextmanager
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx


class EmailPoolError(Exception):
    """Raised when email pool configuration, mailbox access, or code polling fails."""


@dataclass
class EmailInbox:
    address: str
    token: str
    service_type: str  # "outlook" or "cloudflare"
    created_at: float = 0.0


@dataclass(frozen=True)
class OutlookAccount:
    address: str
    password: str
    client_id: str
    refresh_token: str


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def resolve_path(path_str: str | Path, *, base_dir: Path | None = None) -> Path:
    path = Path(path_str)
    if path.is_absolute():
        return path
    return ((base_dir or project_root()) / path).resolve()


def save_json_atomic(path: Path, value: Any, *, chmod_600: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    if chmod_600:
        try:
            temp.chmod(0o600)
        except OSError:
            pass
    temp.replace(path)


@contextmanager
def run_lock(path: Path):
    """Cross-platform non-blocking file lock preventing concurrent batch CLI runs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    locked = False
    try:
        handle.seek(0)
        if not handle.read(1):
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
        yield
    finally:
        if locked:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def generate_strong_password(length: int = 16) -> str:
    """Generate a password satisfying GPT-GOD's >=10 char letter+digit requirement."""
    target_len = max(12, length)
    symbols = "!@#$%^&*"
    chars = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice(symbols),
    ]
    alphabet = string.ascii_letters + string.digits + symbols
    chars.extend(secrets.choice(alphabet) for _ in range(target_len - len(chars)))
    # Fisher-Yates shuffle with secrets.randbelow
    for i in range(len(chars) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        chars[i], chars[j] = chars[j], chars[i]
    return "".join(chars)


def load_outlook_accounts(path: str | Path, *, base_dir: Path | None = None) -> list[OutlookAccount]:
    account_path = resolve_path(path, base_dir=base_dir)
    if not account_path.is_file():
        return []
    accounts: list[OutlookAccount] = []
    for raw_line in account_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("----", 3)
        if len(parts) != 4 or not all(part.strip() for part in parts):
            continue
        address, password, client_id, refresh_token = (part.strip() for part in parts)
        if "@" in address:
            accounts.append(OutlookAccount(address, password, client_id, refresh_token))
    return accounts


def pending_outlook_accounts(
    accounts: list[OutlookAccount],
    registered_emails: list[str] | set[str],
    blacklist: dict[str, Any] | set[str],
) -> list[OutlookAccount]:
    excluded = {
        str(x).strip().casefold()
        for x in (*registered_emails, *(blacklist.keys() if isinstance(blacklist, dict) else blacklist))
        if str(x).strip()
    }
    result: list[OutlookAccount] = []
    for account in accounts:
        key = account.address.strip().casefold()
        if key and key not in excluded:
            result.append(account)
        excluded.add(key)
    return result


_STOPWORDS_4 = {
    "http",
    "html",
    "body",
    "head",
    "meta",
    "utf8",
    "code",
    "mail",
    "your",
    "from",
    "date",
    "mime",
    "text",
    "font",
    "size",
    "auto",
    "none",
    "span",
    "href",
    "true",
    "null",
    "rgba",
    "bold",
    "left",
    "line",
    "this",
    "that",
    "with",
    "have",
    "will",
    "only",
    "mins",
    "pass",
    "user",
}


def _strip_html(raw: str) -> str:
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"[ \t\r]+", " ", cleaned)


def extract_gptgod_verification_code(raw: str) -> str | None:
    """Extract GPT-GOD's 4-character registration verification code from raw email content."""
    if not raw:
        return None

    decoded_chunks = [raw]
    for block in re.findall(r"Content-Transfer-Encoding:\s*base64\s*\r?\n\r?\n([A-Za-z0-9+/=\s]+)", raw, re.I):
        clean = re.sub(r"\s+", "", block)
        if not clean:
            continue
        try:
            decoded_chunks.append(base64.b64decode(clean).decode("utf-8", errors="replace"))
        except Exception:
            pass

    full_text = _strip_html("\n".join(decoded_chunks))
    lowered = full_text.lower()
    if not any(marker in lowered for marker in ("gptgod", "gpt-god", "验证码", "verification", "verify")):
        return None

    # 1. Explicit label near 4-character alphanumeric/digit code (GPT-GOD register uses 4-char codes)
    labeled_patterns = [
        r"(?:注册)?验证码[为是：:\s]*([A-Za-z0-9]{4})(?![A-Za-z0-9])",
        r"(?:verification|verify|register(?:ation)?)\s*code\s*(?:is)?\s*[:：\-]?\s*([A-Za-z0-9]{4})(?![A-Za-z0-9])",
        r"\bcode\s*[:：]\s*([A-Za-z0-9]{4})(?![A-Za-z0-9])",
    ]
    for pattern in labeled_patterns:
        match = re.search(pattern, full_text, flags=re.IGNORECASE)
        if match:
            cand = match.group(1).strip()
            if cand.lower() not in _STOPWORDS_4:
                return cand

    # 2. Standalone 4-digit code on its own line (ignoring common years 2020-2039)
    for line in full_text.splitlines():
        token = line.strip()
        if re.fullmatch(r"\d{4}", token) and not (2020 <= int(token) <= 2039):
            return token

    # 3. Fallback: standalone 4-char token containing at least one digit
    for line in full_text.splitlines():
        token = line.strip()
        if re.fullmatch(r"[A-Za-z0-9]{4}", token) and any(ch.isdigit() for ch in token):
            if token.lower() not in _STOPWORDS_4 and not (token.isdigit() and 2020 <= int(token) <= 2039):
                return token

    return None


def _decode_mime_message(raw_bytes: bytes) -> tuple[str, float]:
    msg = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    msg_ts = 0.0
    date_hdr = msg.get("Date")
    if date_hdr:
        try:
            msg_ts = parsedate_to_datetime(date_hdr).timestamp()
        except Exception:
            msg_ts = 0.0

    parts: list[str] = []
    for hdr in ("Subject", "From"):
        val = msg.get(hdr)
        if val:
            parts.append(str(val))
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html"):
                payload = part.get_payload(decode=True)
                if payload:
                    parts.append(payload.decode("utf-8", errors="replace"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            parts.append(payload.decode("utf-8", errors="replace"))
    parts.append(raw_bytes.decode("utf-8", errors="replace"))
    return "\n".join(parts), msg_ts


class SecretsLedger:
    """Persists generated per-email registration passwords inside data/auto-register/."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k).strip().lower(): str(v) for k, v in data.items() if str(k).strip() and v}
        except (OSError, ValueError):
            pass
        return {}

    def get_or_create(self, email: str, *, password: str = "") -> str:
        key = email.strip().lower()
        data = self.load()
        if password.strip():
            data[key] = password.strip()
            save_json_atomic(self.path, data, chmod_600=True)
            return data[key]
        if key not in data:
            data[key] = generate_strong_password(16)
            save_json_atomic(self.path, data, chmod_600=True)
        return data[key]

    def get(self, email: str) -> str:
        return self.load().get(email.strip().lower(), "")


class CloudflareTempMailService:
    """Optional Cloudflare Temp Mail worker client (requires explicit env configuration)."""

    def __init__(
        self,
        *,
        worker_domain: str = "",
        email_domain: str = "",
        admin_password: str = "",
        proxy: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.worker_domain = (
            worker_domain
            or os.getenv("GPTGODPOOL_CF_WORKER_DOMAIN", "")
            or os.getenv("WORKER_DOMAIN", "")
        ).strip()
        self.email_domain = (
            email_domain
            or os.getenv("GPTGODPOOL_CF_EMAIL_DOMAIN", "")
            or os.getenv("EMAIL_DOMAIN", "")
        ).strip()
        self.admin_password = (
            admin_password
            or os.getenv("GPTGODPOOL_CF_ADMIN_PASSWORD", "")
            or os.getenv("ADMIN_PASSWORD", "")
        ).strip()
        self.proxy = (proxy or os.getenv("GPTGODPOOL_PROXY", "")).strip()
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self.worker_domain and self.email_domain and self.admin_password)

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {"timeout": 20.0, "trust_env": False}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        elif self.proxy:
            kwargs["proxy"] = self.proxy
        return httpx.AsyncClient(**kwargs)

    @staticmethod
    def _random_local_part() -> str:
        p1 = "".join(secrets.choice(string.ascii_lowercase) for _ in range(6))
        nums = "".join(secrets.choice(string.digits) for _ in range(3))
        p2 = "".join(secrets.choice(string.ascii_lowercase) for _ in range(3))
        return f"{p1}{nums}{p2}"

    async def create_email(self) -> EmailInbox:
        if not self.configured:
            raise EmailPoolError(
                "Cloudflare 临时邮箱未配置：请设置 GPTGODPOOL_CF_WORKER_DOMAIN / GPTGODPOOL_CF_EMAIL_DOMAIN / GPTGODPOOL_CF_ADMIN_PASSWORD"
            )
        url = f"https://{self.worker_domain}/admin/new_address"
        payload = {
            "enablePrefix": True,
            "name": self._random_local_part(),
            "domain": self.email_domain,
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Content-Type": "application/json",
            "x-admin-auth": self.admin_password,
        }
        async with self._client() as client:
            resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code != 200:
            raise EmailPoolError(f"Cloudflare 创建邮箱失败 (HTTP {resp.status_code}): {resp.text[:200]}")
        data = resp.json()
        jwt = str(data.get("jwt") or "").strip()
        address = str(data.get("address") or "").strip()
        if not jwt or not address:
            raise EmailPoolError("Cloudflare 临时邮箱响应缺少 address 或 jwt")
        return EmailInbox(address=address, token=jwt, service_type="cloudflare", created_at=time.time())

    async def poll_verification_code(
        self,
        inbox: EmailInbox,
        *,
        timeout: int = 120,
        interval: int = 3,
    ) -> str:
        if not self.worker_domain:
            raise EmailPoolError("Cloudflare 临时邮箱 WORKER_DOMAIN 未配置")
        url = f"https://{self.worker_domain}/api/mails"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Authorization": f"Bearer {inbox.token}",
        }
        deadline = time.monotonic() + max(1, timeout)
        async with self._client() as client:
            while time.monotonic() < deadline:
                resp = await client.get(url, params={"limit": 10, "offset": 0}, headers=headers)
                if resp.status_code == 200:
                    results = resp.json().get("results") or []
                    for item in results:
                        raw = str(item.get("raw") or "")
                        code = extract_gptgod_verification_code(raw)
                        if code:
                            return code
                await asyncio.sleep(max(0.1, interval))
        raise EmailPoolError(f"等待 Cloudflare 临时邮箱验证码超时: {inbox.address}")


class OutlookPoolService:
    """Outlook OAuth2 IMAP mailbox pool (4-column format: email----password----client_id----refresh_token)."""

    def __init__(
        self,
        *,
        account_file: str | Path | None = None,
        blacklist_file: str | Path | None = None,
        base_dir: Path | None = None,
        token_url: str = "",
        imap_hosts: list[str] | None = None,
        imap_port: int = 993,
        imap_timeout: int = 20,
        proxy: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._base_dir = base_dir or project_root()
        raw_acc_file = (
            account_file
            or os.getenv("GPTGODPOOL_OUTLOOK_FILE", "")
            or os.getenv("OUTLOOK_ACCOUNT_FILE", "")
            or "outlook_accounts.txt"
        )
        raw_bl_file = (
            blacklist_file
            or os.getenv("GPTGODPOOL_OUTLOOK_BLACKLIST_FILE", "")
            or os.getenv("OUTLOOK_BLACKLIST_FILE", "")
            or "data/outlook_email_blacklist.json"
        )
        self.account_path = resolve_path(raw_acc_file, base_dir=self._base_dir)
        self.blacklist_path = resolve_path(raw_bl_file, base_dir=self._base_dir)
        self.token_url = (
            token_url
            or os.getenv("OUTLOOK_TOKEN_URL", "")
            or "https://login.microsoftonline.com/common/oauth2/v2.0/token"
        ).strip()
        raw_hosts = os.getenv("OUTLOOK_IMAP_HOSTS", "outlook.office365.com,outlook.live.com")
        self.imap_hosts = imap_hosts or [h.strip() for h in raw_hosts.split(",") if h.strip()]
        self.imap_port = int(os.getenv("OUTLOOK_IMAP_PORT", str(imap_port)))
        self.imap_timeout = int(os.getenv("OUTLOOK_IMAP_TIMEOUT", str(imap_timeout)))
        self.proxy = (proxy or os.getenv("GPTGODPOOL_PROXY", "")).strip()
        self._transport = transport
        self._accounts: list[OutlookAccount] = []
        self._blacklist: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> None:
        self._accounts = load_outlook_accounts(self.account_path)
        if self.blacklist_path.is_file():
            try:
                loaded = json.loads(self.blacklist_path.read_text(encoding="utf-8"))
                self._blacklist = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                self._blacklist = {}
        else:
            self._blacklist = {}

    @property
    def accounts(self) -> list[OutlookAccount]:
        return list(self._accounts)

    @property
    def blacklist_map(self) -> dict[str, dict[str, Any]]:
        return dict(self._blacklist)

    def blacklist(self, email: str, reason: str) -> None:
        key = email.strip().lower()
        if not key:
            return
        self._blacklist[key] = {"reason": reason[:240], "timestamp": time.time()}
        save_json_atomic(self.blacklist_path, self._blacklist)

    def find_account(self, email: str) -> OutlookAccount | None:
        target = email.strip().casefold()
        for acc in self._accounts:
            if acc.address.strip().casefold() == target:
                return acc
        return None

    def pending(self, registered_emails: list[str] | set[str]) -> list[OutlookAccount]:
        self.reload()
        return pending_outlook_accounts(self._accounts, registered_emails, self._blacklist)

    def stats(self, registered_emails: list[str] | set[str]) -> dict[str, Any]:
        self.reload()
        reg_set = {e.strip().casefold() for e in registered_emails if e and e.strip()}
        pending_list = pending_outlook_accounts(self._accounts, reg_set, self._blacklist)
        return {
            "file": str(self.account_path),
            "exists": self.account_path.is_file(),
            "total": len(self._accounts),
            "blacklisted": len(self._blacklist),
            "registered": sum(1 for a in self._accounts if a.address.strip().casefold() in reg_set),
            "pending": len(pending_list),
        }

    async def get_access_token(self, account: OutlookAccount) -> str:
        data = {
            "client_id": account.client_id,
            "grant_type": "refresh_token",
            "refresh_token": account.refresh_token,
        }
        kwargs: dict[str, Any] = {"timeout": 20.0, "trust_env": False}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        elif self.proxy:
            kwargs["proxy"] = self.proxy
        async with httpx.AsyncClient(**kwargs) as client:
            resp = await client.post(
                self.token_url,
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        if resp.status_code == 200:
            token = str(resp.json().get("access_token") or "").strip()
            if token:
                return token
        if resp.status_code in (400, 401):
            self.blacklist(account.address, f"Outlook OAuth refresh HTTP {resp.status_code}")
        raise EmailPoolError(
            f"Outlook OAuth 刷新失败 (HTTP {resp.status_code}) for {account.address}: {resp.text[:180]}"
        )

    def _imap_poll_code_sync(
        self,
        account: OutlookAccount,
        access_token: str,
        *,
        timeout: int = 120,
        interval: int = 3,
        min_timestamp: float = 0.0,
    ) -> str:
        auth_string = f"user={account.address}\x01auth=Bearer {access_token}\x01\x01"
        conn: imaplib.IMAP4_SSL | None = None
        last_err = ""
        for host in self.imap_hosts:
            try:
                conn = imaplib.IMAP4_SSL(host, self.imap_port, timeout=self.imap_timeout)
                conn.authenticate("XOAUTH2", lambda _x: auth_string.encode("utf-8"))
                break
            except Exception as exc:
                last_err = str(exc)
                if conn is not None:
                    try:
                        conn.logout()
                    except Exception:
                        pass
                conn = None
        if conn is None:
            raise EmailPoolError(f"Outlook IMAP XOAUTH2 登录失败 ({account.address}): {last_err}")

        deadline = time.monotonic() + max(1, timeout)
        folders = ("INBOX", "Junk")
        try:
            while time.monotonic() < deadline:
                for folder in folders:
                    try:
                        status, _ = conn.select(f'"{folder}"', readonly=True)
                        if status != "OK":
                            status, _ = conn.select(folder, readonly=True)
                        if status != "OK":
                            continue
                        status, data = conn.search(None, "ALL")
                        if status != "OK" or not data or not data[0]:
                            continue
                        msg_ids = data[0].split()
                        for mid in reversed(msg_ids[-8:]):
                            status, mdata = conn.fetch(mid, "(RFC822)")
                            if status != "OK" or not mdata or not mdata[0]:
                                continue
                            raw_bytes = mdata[0][1]
                            if not isinstance(raw_bytes, (bytes, bytearray)):
                                continue
                            full_text, msg_ts = _decode_mime_message(bytes(raw_bytes))
                            if min_timestamp > 0 and msg_ts > 0 and msg_ts < (min_timestamp - 90.0):
                                continue
                            code = extract_gptgod_verification_code(full_text)
                            if code:
                                return code
                    except Exception:
                        continue
                time.sleep(max(0.2, interval))
        finally:
            try:
                conn.close()
            except Exception:
                pass
            try:
                conn.logout()
            except Exception:
                pass

        raise EmailPoolError(f"等待 Outlook 邮箱验证码超时: {account.address}")

    async def poll_verification_code(
        self,
        account: OutlookAccount,
        *,
        timeout: int = 120,
        interval: int = 3,
        min_timestamp: float = 0.0,
    ) -> str:
        token = await self.get_access_token(account)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            lambda: self._imap_poll_code_sync(
                account,
                token,
                timeout=timeout,
                interval=interval,
                min_timestamp=min_timestamp,
            ),
        )
