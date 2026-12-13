"""General-purpose Proxy Pool with 1-to-1 account binding (supports Clash Verge multi-port listeners)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

from .store import Store

_MAX_PORT_RANGE_SPAN = 500
_TUPLE_PORT_RE = re.compile(r'^\(\s*(\d{1,5})\s*,\s*["\']([^"\']*)["\']\s*\)\s*,?$')
_PORT_RANGE_RE = re.compile(r"^(\d{1,5})\s*[-~]\s*(\d{1,5})(?:\s+(.+))?$")
_BARE_PORT_RE = re.compile(r"^(\d{1,5})(?:[\s,|:\t]+(.+))?$")


@dataclass(frozen=True)
class ProxyEntry:
    url: str
    label: str = ""


def mask_proxy_url(proxy_url: str) -> str:
    raw = proxy_url.strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    if parsed.username:
        return f"{parsed.scheme}://{parsed.username}:****@{host}{port}"
    return f"{parsed.scheme}://{host}{port}"


def normalize_proxy_url(proxy_url: str) -> str:
    raw = proxy_url.strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme and parsed.hostname and parsed.port:
        scheme = parsed.scheme.lower()
        host = parsed.hostname.lower()
        auth = ""
        if parsed.username is not None:
            user = parsed.username
            pwd = parsed.password or ""
            auth = f"{user}:{pwd}@" if pwd else f"{user}@"
        return f"{scheme}://{auth}{host}:{parsed.port}"
    return raw


def _valid_port(port: int) -> bool:
    return 1 <= port <= 65535


def parse_proxy_pool_text(
    text: str,
    *,
    default_scheme: str = "http",
    default_host: str = "127.0.0.1",
) -> list[ProxyEntry]:
    """Parse flexible proxy pool definitions into deduplicated ProxyEntry items.

    Supported line formats:
      - Standard URL: http://127.0.0.1:10001  or  socks5://127.0.0.1:10002  (optional `# label`)
      - Authenticated URL: http://user:pass@host:port
      - Webshare 4-part: host:port:user:pass
      - Host & port: host:port
      - Bare port (e.g. Clash Verge listener): 10001  or  10001 US Node  or  (10001, "US Node"),
      - Port range: 10001-10020
    """
    scheme = (default_scheme or "http").strip().lower()
    if scheme not in ("http", "https", "socks5", "socks5h"):
        scheme = "http"
    host = (default_host or "127.0.0.1").strip() or "127.0.0.1"

    out: list[ProxyEntry] = []
    seen: set[str] = set()

    def _add(url: str, label: str = "") -> None:
        norm = normalize_proxy_url(url)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(ProxyEntry(url=norm, label=label.strip()[:80]))

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        # 1. Python tuple style: (10001, "Label"),
        m_tuple = _TUPLE_PORT_RE.match(line)
        if m_tuple:
            port = int(m_tuple.group(1))
            if _valid_port(port):
                _add(f"{scheme}://{host}:{port}", m_tuple.group(2))
            continue

        # Strip optional inline `# label` for URL / host:port formats
        inline_label = ""
        if "://" in line:
            main_part, _, comment = line.partition("#")
            inline_label = comment.strip()
            tokens = main_part.strip().split(None, 1)
            url_cand = tokens[0]
            if len(tokens) > 1 and not inline_label:
                inline_label = tokens[1].strip()
            parsed = urlparse(url_cand)
            if parsed.scheme.lower() in ("http", "https", "socks5", "socks5h") and parsed.hostname and parsed.port:
                _add(url_cand, inline_label)
            continue

        # 2. Port range: 10001-10020
        m_range = _PORT_RANGE_RE.match(line)
        if m_range:
            start_p, end_p = int(m_range.group(1)), int(m_range.group(2))
            base_label = (m_range.group(3) or "").strip()
            if _valid_port(start_p) and _valid_port(end_p) and start_p <= end_p:
                if (end_p - start_p) <= _MAX_PORT_RANGE_SPAN:
                    for p in range(start_p, end_p + 1):
                        lbl = f"{base_label} :{p}".strip() if base_label else ""
                        _add(f"{scheme}://{host}:{p}", lbl)
            continue

        # 3. Bare port with optional label: 10001  or  10001 US Node  or  10001, US Node
        m_port = _BARE_PORT_RE.match(line)
        if m_port and ":" not in line.split()[0]:
            port = int(m_port.group(1))
            if _valid_port(port):
                _add(f"{scheme}://{host}:{port}", (m_port.group(2) or "").strip(" ,|-"))
            continue

        # 4. host:port:user:pass  or  host:port  (with optional trailing label)
        main_part, _, comment = line.partition("#")
        tokens = main_part.strip().split(None, 1)
        addr = tokens[0] if tokens else ""
        label = comment.strip() or (tokens[1].strip() if len(tokens) > 1 else "")
        parts = addr.split(":")
        if len(parts) == 4:
            h, p_str, user, pwd = (p.strip() for p in parts)
            if h and p_str.isdigit() and _valid_port(int(p_str)):
                _add(f"{scheme}://{quote(user, safe='')}:{quote(pwd, safe='')}@{h}:{int(p_str)}", label)
            continue
        if len(parts) == 2:
            h, p_str = (p.strip() for p in parts)
            if h and p_str.isdigit() and _valid_port(int(p_str)):
                _add(f"{scheme}://{h}:{int(p_str)}", label)
            continue

    return out


class ProxyPool:
    """Stores user-configured proxy pool in SQLite settings and allocates proxies 1-to-1 to accounts."""

    def __init__(self, store: Store):
        self.store = store

    @property
    def default_scheme(self) -> str:
        val = self.store.get_setting("proxy_pool_default_scheme", "http").strip().lower()
        return val if val in ("http", "https", "socks5", "socks5h") else "http"

    @property
    def default_host(self) -> str:
        return self.store.get_setting("proxy_pool_default_host", "127.0.0.1").strip() or "127.0.0.1"

    @property
    def exclusive(self) -> bool:
        return self.store.get_bool_setting("proxy_pool_exclusive", True)

    @property
    def raw_text(self) -> str:
        return self.store.get_setting("proxy_pool_raw", "")

    def entries(self) -> list[ProxyEntry]:
        raw_json = self.store.get_setting("proxy_pool_entries", "")
        if not raw_json:
            return []
        try:
            items = json.loads(raw_json)
            if isinstance(items, list):
                out: list[ProxyEntry] = []
                for it in items:
                    if isinstance(it, dict) and isinstance(it.get("url"), str) and it["url"].strip():
                        out.append(ProxyEntry(url=normalize_proxy_url(it["url"]), label=str(it.get("label") or "")))
                return out
        except ValueError:
            pass
        return []

    def save(
        self,
        *,
        raw_text: str,
        default_scheme: str = "http",
        default_host: str = "127.0.0.1",
        exclusive: bool = True,
    ) -> list[ProxyEntry]:
        scheme = default_scheme.strip().lower() if default_scheme.strip().lower() in ("http", "https", "socks5", "socks5h") else "http"
        host = default_host.strip() or "127.0.0.1"
        parsed = parse_proxy_pool_text(raw_text, default_scheme=scheme, default_host=host)
        self.store.set_setting("proxy_pool_default_scheme", scheme)
        self.store.set_setting("proxy_pool_default_host", host)
        self.store.set_setting("proxy_pool_exclusive", "1" if exclusive else "0")
        self.store.set_setting("proxy_pool_raw", raw_text)
        self.store.set_setting(
            "proxy_pool_entries",
            json.dumps([{"url": e.url, "label": e.label} for e in parsed], ensure_ascii=False),
        )
        return parsed

    def _binding_map(self) -> dict[str, list[str]]:
        bindings: dict[str, list[str]] = {}
        for acct in self.store.accounts():
            px = normalize_proxy_url(str(acct.get("proxy") or ""))
            if not px:
                continue
            bindings.setdefault(px, []).append(str(acct.get("name") or acct.get("email") or acct["id"][:8]))
        return bindings

    def allocate_next(
        self,
        *,
        excluded: set[str] | None = None,
        exclusive: bool | None = None,
    ) -> ProxyEntry | None:
        """Pick an unbound proxy entry (strict 1-to-1 when exclusive=True, else least-used)."""
        items = self.entries()
        if not items:
            return None
        use_exclusive = self.exclusive if exclusive is None else exclusive
        excl = {normalize_proxy_url(x) for x in (excluded or set()) if x and x.strip()}
        bindings = self._binding_map()

        # First pass: strictly unbound and not excluded
        for entry in items:
            if entry.url in excl:
                continue
            if not bindings.get(entry.url):
                return entry

        if use_exclusive:
            return None

        # Non-exclusive fallback: pick least-used entry (preferring ones not in excluded)
        candidates = [e for e in items if e.url not in excl] or items
        candidates.sort(key=lambda e: len(bindings.get(e.url, [])))
        return candidates[0]

    def assign_to_accounts(
        self,
        *,
        force_reassign: bool = False,
        exclusive: bool | None = None,
    ) -> dict[str, Any]:
        """Bind free proxies from the pool 1-to-1 onto existing accounts without proxies (or all if force)."""
        items = self.entries()
        if not items:
            return {"assigned": 0, "skipped": 0, "exhausted": 0, "updated_ids": []}
        use_exclusive = self.exclusive if exclusive is None else exclusive
        accounts = list(reversed(self.store.accounts()))  # oldest first for stable ordering
        assigned = 0
        skipped = 0
        exhausted = 0
        updated_ids: list[str] = []

        if force_reassign:
            for acct in accounts:
                if acct.get("proxy"):
                    self.store.patch_account(acct["id"], {"proxy": ""})
                    updated_ids.append(acct["id"])
            accounts = list(reversed(self.store.accounts()))

        for acct in accounts:
            if not force_reassign and str(acct.get("proxy") or "").strip():
                skipped += 1
                continue
            picked = self.allocate_next(exclusive=use_exclusive)
            if picked is None:
                exhausted += 1
                continue
            self.store.patch_account(acct["id"], {"proxy": picked.url})
            assigned += 1
            if acct["id"] not in updated_ids:
                updated_ids.append(acct["id"])

        return {
            "assigned": assigned,
            "skipped": skipped,
            "exhausted": exhausted,
            "updated_ids": updated_ids,
        }

    def summary(self) -> dict[str, Any]:
        items = self.entries()
        bindings = self._binding_map()
        detailed: list[dict[str, Any]] = []
        bound_count = 0
        for entry in items:
            bound = bindings.get(entry.url, [])
            if bound:
                bound_count += 1
            detailed.append(
                {
                    "url": entry.url,
                    "masked_url": mask_proxy_url(entry.url),
                    "label": entry.label,
                    "bound_accounts": bound,
                    "bound_count": len(bound),
                    "available": len(bound) == 0,
                }
            )
        return {
            "count": len(items),
            "bound_count": bound_count,
            "free_count": max(0, len(items) - bound_count),
            "exclusive": self.exclusive,
            "default_scheme": self.default_scheme,
            "default_host": self.default_host,
            "raw_text": self.raw_text,
            "entries": detailed,
        }
