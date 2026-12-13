"""Concurrent multi-browser assisted registration coordinator for GPTGodPool.

Spawns up to `concurrency` tiled visible Chrome/Edge windows, claims unique pending emails from
the Outlook / Cloudflare pool, autofills email & password, waits for the user to manually complete
the image CAPTCHA and click Send, then automatically polls the mailbox for the 4-character email
verification code, autofills #code, clicks the registration submit button, runs Auto-OAuth +
Official API Key creation, and advances each worker slot to the next pending email until
`target_count` accounts succeed or the pool is exhausted.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .browser_assist import BrowserAssistError, BrowserRegisterSession
from .email_pool import (
    CloudflareTempMailService,
    EmailInbox,
    EmailPoolError,
    OutlookAccount,
    OutlookPoolService,
    SecretsLedger,
)
from .proxy_pool import ProxyEntry, ProxyPool, mask_proxy_url


def compute_window_layout(slot_index: int, concurrency: int) -> tuple[tuple[int, int], tuple[int, int]]:
    """Return ((x, y), (width, height)) so concurrent browser windows tile cleanly on screen."""
    if concurrency <= 1:
        return (120, 50), (1040, 860)
    if concurrency == 2:
        return (20 + (slot_index % 2) * 930, 40), (900, 860)
    col = slot_index % 3
    row = slot_index // 3
    return (15 + col * 630, 30 + row * 120), (620, 780)


@dataclass
class BatchAssistConfig:
    target_count: int = 1
    concurrency: int = 2
    provider: str = "outlook"  # "outlook" or "cloudflare"
    invite_code: str = ""
    proxy: str = ""
    use_proxy_pool: bool = True
    browser_path: str = ""
    auto_submit: bool = True
    auto_create_apikey: bool = True
    auto_checkin: bool = False
    mail_timeout: int = 180
    mail_interval: int = 3
    register_timeout: int = 360


class BatchBrowserAssistCoordinator:
    """Manages a concurrent multi-browser registration queue with auto-advance."""

    def __init__(
        self,
        *,
        outlook_pool: OutlookPoolService,
        cf_mail: CloudflareTempMailService,
        secrets_ledger: SecretsLedger,
        get_registered_emails: Callable[[], list[str]],
        onboard_callback: Callable[..., Awaitable[dict[str, Any]]],
        proxy_pool: ProxyPool | None = None,
        browser_session_factory=BrowserRegisterSession,
    ):
        self._outlook_pool = outlook_pool
        self._cf_mail = cf_mail
        self._ledger = secrets_ledger
        self._get_registered_emails = get_registered_emails
        self._onboard_callback = onboard_callback
        self._proxy_pool = proxy_pool
        self._browser_session_factory = browser_session_factory

        self._pool_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._slot_sessions: dict[int, BrowserRegisterSession] = {}
        self._slot_skip_events: dict[int, asyncio.Event] = {}
        self._slot_blacklist_flags: dict[int, bool] = {}

        self._claimed_emails: set[str] = set()
        self._claimed_proxies: set[str] = set()
        self._proxy_exhausted: bool = False
        self._active_attempts: int = 0
        self._state: dict[str, Any] = self._idle_state()

    @staticmethod
    def _idle_state() -> dict[str, Any]:
        return {
            "running": False,
            "phase": "idle",
            "target_count": 0,
            "concurrency": 1,
            "provider": "outlook",
            "auto_submit": True,
            "succeeded": 0,
            "failed": 0,
            "skipped": 0,
            "started_at": None,
            "finished_at": None,
            "message": "",
            "slots": [],
            "history": [],
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            **self._state,
            "slots": [dict(s) for s in self._state.get("slots", [])],
            "history": [dict(h) for h in self._state.get("history", [])[-50:]],
        }

    @property
    def is_running(self) -> bool:
        return bool(self._state.get("running"))

    async def start(self, config: BatchAssistConfig) -> dict[str, Any]:
        await self.stop()

        target = max(1, min(100, int(config.target_count)))
        conc = max(1, min(6, int(config.concurrency), target))

        self._stop_event = asyncio.Event()
        self._claimed_emails = set()
        self._claimed_proxies = set()
        self._proxy_exhausted = False
        self._active_attempts = 0
        self._slot_sessions = {}
        self._slot_skip_events = {}
        self._slot_blacklist_flags = {}

        slots = [
            {
                "slot_id": i + 1,
                "phase": "idle",
                "email": "",
                "password": "",
                "proxy": "",
                "proxy_label": "",
                "code": "",
                "message": "等待分配邮箱…",
                "error": "",
            }
            for i in range(conc)
        ]
        self._state = {
            "running": True,
            "phase": "running",
            "target_count": target,
            "concurrency": conc,
            "provider": config.provider,
            "auto_submit": bool(config.auto_submit),
            "succeeded": 0,
            "failed": 0,
            "skipped": 0,
            "started_at": time.time(),
            "finished_at": None,
            "message": f"已启动 {conc} 个并发浏览器窗口，目标注册 {target} 个账号。",
            "slots": slots,
            "history": [],
        }

        async def _coordinator():
            workers = [
                asyncio.create_task(self._worker_loop(slot_idx, config))
                for slot_idx in range(conc)
            ]
            try:
                await asyncio.gather(*workers, return_exceptions=True)
            finally:
                for w in workers:
                    if not w.done():
                        w.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await w
                for sid in list(self._slot_sessions):
                    sess = self._slot_sessions.pop(sid, None)
                    if sess is not None:
                        with contextlib.suppress(Exception):
                            await sess.close()
                self._state["running"] = False
                self._state["finished_at"] = time.time()
                if self._stop_event.is_set():
                    self._state["phase"] = "stopped"
                    self._state["message"] = (
                        f"已停止批量任务：成功 {self._state['succeeded']}/{target}，失败 {self._state['failed']}，跳过 {self._state['skipped']}。"
                    )
                elif self._state["succeeded"] >= target:
                    self._state["phase"] = "completed"
                    self._state["message"] = f"已达成目标！成功注册并接入 {self._state['succeeded']}/{target} 个账号。"
                elif self._proxy_exhausted:
                    self._state["phase"] = "exhausted"
                    self._state["message"] = (
                        f"代理池中已无空闲独占代理节点：成功 {self._state['succeeded']}/{target}，失败 {self._state['failed']}，跳过 {self._state['skipped']}。"
                    )
                else:
                    self._state["phase"] = "exhausted"
                    self._state["message"] = (
                        f"邮箱池已无可用邮箱或任务结束：成功 {self._state['succeeded']}/{target}，失败 {self._state['failed']}，跳过 {self._state['skipped']}。"
                    )

        self._tasks = [asyncio.create_task(_coordinator())]
        return self.snapshot()

    async def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        for ev in self._slot_skip_events.values():
            ev.set()
        for sess in list(self._slot_sessions.values()):
            with contextlib.suppress(Exception):
                await sess.close()
        self._slot_sessions.clear()
        for task in self._tasks:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._tasks = []
        if self._state.get("running"):
            self._state["running"] = False
            self._state["phase"] = "stopped"
            self._state["finished_at"] = time.time()
        return self.snapshot()

    async def skip_slot(self, slot_id: int, *, blacklist: bool = False) -> dict[str, Any]:
        if blacklist:
            self._slot_blacklist_flags[slot_id] = True
        ev = self._slot_skip_events.get(slot_id)
        if ev is not None:
            ev.set()
        sess = self._slot_sessions.get(slot_id)
        if sess is not None:
            with contextlib.suppress(Exception):
                await sess.close()
        return self.snapshot()

    async def _claim_next_inbox(
        self, config: BatchAssistConfig
    ) -> tuple[str, str, OutlookAccount | None, EmailInbox | None, str, str] | None:
        async with self._pool_lock:
            if self._stop_event.is_set():
                return None
            if (self._state["succeeded"] + self._active_attempts) >= self._state["target_count"]:
                return None

            assigned_proxy = config.proxy.strip()
            assigned_label = ""
            picked_entry: ProxyEntry | None = None
            if not assigned_proxy and config.use_proxy_pool and self._proxy_pool is not None and self._proxy_pool.entries():
                picked_entry = self._proxy_pool.allocate_next(excluded=self._claimed_proxies)
                if picked_entry is None:
                    self._proxy_exhausted = True
                    return None
                assigned_proxy = picked_entry.url
                assigned_label = picked_entry.label

            if config.provider == "cloudflare":
                inbox = await self._cf_mail.create_email()
                email = inbox.address.strip()
                key = email.casefold()
                self._claimed_emails.add(key)
                if picked_entry is not None:
                    self._claimed_proxies.add(picked_entry.url)
                password = self._ledger.get_or_create(email)
                self._active_attempts += 1
                return email, password, None, inbox, assigned_proxy, assigned_label

            reg_emails = self._get_registered_emails()
            excluded = {e.strip().casefold() for e in reg_emails if e and e.strip()} | self._claimed_emails
            pending = self._outlook_pool.pending(excluded)
            if not pending:
                return None
            picked = pending[0]
            email = picked.address.strip()
            self._claimed_emails.add(email.casefold())
            if picked_entry is not None:
                self._claimed_proxies.add(picked_entry.url)
            password = self._ledger.get_or_create(email)
            self._active_attempts += 1
            return email, password, picked, None, assigned_proxy, assigned_label

    async def _release_attempt(self, *, succeeded: bool = False, proxy_url: str = "") -> None:
        async with self._pool_lock:
            self._active_attempts = max(0, self._active_attempts - 1)
            if proxy_url:
                self._claimed_proxies.discard(proxy_url)
            if succeeded:
                self._state["succeeded"] += 1

    async def _worker_loop(self, slot_idx: int, config: BatchAssistConfig) -> None:
        slot_id = slot_idx + 1
        slot = self._state["slots"][slot_idx]
        win_pos, win_size = compute_window_layout(slot_idx, self._state["concurrency"])

        while not self._stop_event.is_set():
            try:
                claimed = await self._claim_next_inbox(config)
            except EmailPoolError as exc:
                slot.update(phase="error", error=str(exc), message=f"获取邮箱失败：{exc}")
                self._state["failed"] += 1
                self._state["history"].append(
                    {"slot_id": slot_id, "email": "", "status": "failed", "error": str(exc), "time": time.time()}
                )
                return

            if claimed is None:
                done_msg = "代理池已无空闲独占节点" if self._proxy_exhausted else "该窗口已完成分配任务"
                slot.update(
                    phase="done",
                    email="",
                    password="",
                    proxy="",
                    proxy_label="",
                    code="",
                    error="",
                    message=done_msg,
                )
                return

            email, password, outlook_acc, cf_inbox, assigned_proxy, assigned_label = claimed
            skip_ev = asyncio.Event()
            self._slot_skip_events[slot_id] = skip_ev
            self._slot_blacklist_flags[slot_id] = False
            started_ts = time.time()
            succeeded = False
            session: BrowserRegisterSession | None = None
            poll_task: asyncio.Task | None = None

            proxy_display = mask_proxy_url(assigned_proxy) if assigned_proxy else "直连"
            slot.update(
                phase="launching",
                email=email,
                password=password,
                proxy=proxy_display,
                proxy_label=assigned_label,
                code="",
                error="",
                message=f"正在拉起浏览器窗口 #{slot_id} ({proxy_display}) 并自动填充 {email}…",
            )

            try:
                session = self._browser_session_factory(
                    email=email,
                    password=password,
                    invite_code=config.invite_code,
                    proxy=assigned_proxy,
                    browser_path=config.browser_path,
                    window_position=win_pos,
                    window_size=win_size,
                )
                self._slot_sessions[slot_id] = session
                await session.start()

                slot.update(
                    phase="waiting_captcha",
                    message=(
                        "已自动填好邮箱和密码！请在此窗口点击「发送验证码」并手动完成图形验证码；"
                        "收到 4 位邮箱验证码后将自动填入并自动点击创建账号。"
                        if config.auto_submit
                        else "已自动填好邮箱和密码！请手动过图形验证码发送邮件；收到 4 位验证码后将自动填入。"
                    ),
                )

                async def _poll_code_and_submit(
                    cur_session=session,
                    cur_email=email,
                    cur_outlook=outlook_acc,
                    cur_cf=cf_inbox,
                    cur_started=started_ts,
                    cur_skip=skip_ev,
                ):
                    try:
                        if cur_cf is not None:
                            code = await self._cf_mail.poll_verification_code(
                                cur_cf, timeout=config.mail_timeout, interval=config.mail_interval
                            )
                        elif cur_outlook is not None:
                            code = await self._outlook_pool.poll_verification_code(
                                cur_outlook,
                                timeout=config.mail_timeout,
                                interval=config.mail_interval,
                                min_timestamp=cur_started,
                            )
                        else:
                            return
                        slot["code"] = code
                        if not cur_session.is_running or cur_skip.is_set() or self._stop_event.is_set():
                            return
                        await cur_session.fill_verification_code(code)
                        if config.auto_submit:
                            await asyncio.sleep(0.35)
                            if cur_session.is_running and not cur_skip.is_set():
                                submit_res = await cur_session.submit_registration()
                                if submit_res.get("clicked"):
                                    slot.update(
                                        phase="submitting",
                                        message=f"已自动填入验证码 {code} 并点击创建账号，等待注册完成跳转…",
                                    )
                                else:
                                    slot.update(
                                        phase="code_filled",
                                        message=f"已填入验证码 {code}，自动提交未触发（{submit_res.get('reason', '')}），请手动点击创建账号。",
                                    )
                        else:
                            slot.update(
                                phase="code_filled",
                                message=f"已自动填入验证码 {code}，请点击创建账号完成注册。",
                            )
                    except (EmailPoolError, BrowserAssistError) as exc:
                        if slot["phase"] == "waiting_captcha":
                            slot["message"] = f"邮箱自动拉码失败（{exc}），可点击跳过/拉黑或手动填码。"

                poll_task = asyncio.create_task(_poll_code_and_submit())

                # Wait until registered, skipped, browser closed, or stopped
                deadline = time.monotonic() + float(config.register_timeout)
                registered = False
                while time.monotonic() < deadline:
                    if self._stop_event.is_set() or skip_ev.is_set():
                        break
                    if not session.is_running:
                        break
                    try:
                        if await session.is_registration_completed():
                            registered = True
                            break
                    except BrowserAssistError:
                        break
                    await asyncio.sleep(0.8)

                if poll_task is not None and not poll_task.done():
                    poll_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await poll_task

                await session.close()
                self._slot_sessions.pop(slot_id, None)

                if self._stop_event.is_set():
                    return

                if skip_ev.is_set():
                    if self._slot_blacklist_flags.get(slot_id) and outlook_acc is not None:
                        self._outlook_pool.blacklist(email, "batch_assist_manual_blacklist")
                    self._state["skipped"] += 1
                    self._state["history"].append(
                        {
                            "slot_id": slot_id,
                            "email": email,
                            "status": "blacklisted" if self._slot_blacklist_flags.get(slot_id) else "skipped",
                            "time": time.time(),
                        }
                    )
                    slot.update(phase="skipped", message=f"已跳过 {email}，正在切换下一个邮箱…")
                    continue

                if not registered:
                    self._state["failed"] += 1
                    err_msg = "浏览器已关闭或等待注册提交超时"
                    self._state["history"].append(
                        {"slot_id": slot_id, "email": email, "status": "failed", "error": err_msg, "time": time.time()}
                    )
                    slot.update(phase="failed", error=err_msg, message=f"{email} 未完成注册，自动切换下一个邮箱…")
                    continue

                slot.update(
                    phase="onboarding",
                    message=f"{email} 注册成功！正在自动 OAuth 授权并创建官方 API Key…",
                )
                onboard_res = await self._onboard_callback(
                    email=email,
                    password=password,
                    proxy=assigned_proxy,
                    auto_create_apikey=config.auto_create_apikey,
                    auto_checkin=config.auto_checkin,
                )
                succeeded = True
                acct = onboard_res.get("account") or {}
                self._state["history"].append(
                    {
                        "slot_id": slot_id,
                        "email": email,
                        "proxy": proxy_display,
                        "proxy_label": assigned_label,
                        "status": "success",
                        "account_id": acct.get("id", ""),
                        "api_key_created": bool(onboard_res.get("api_key_created")),
                        "credits": acct.get("credits"),
                        "time": time.time(),
                    }
                )
                slot.update(
                    phase="succeeded",
                    message=f"{email} 接入完成（积分 {acct.get('credits', '-')} · {proxy_display}），准备拉起下一个邮箱…",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._state["failed"] += 1
                err_msg = str(exc)[:300]
                self._state["history"].append(
                    {"slot_id": slot_id, "email": email, "status": "failed", "error": err_msg, "time": time.time()}
                )
                slot.update(phase="failed", error=err_msg, message=f"{email} 接入失败：{err_msg}")
            finally:
                if poll_task is not None and not poll_task.done():
                    poll_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await poll_task
                if session is not None:
                    self._slot_sessions.pop(slot_id, None)
                    with contextlib.suppress(Exception):
                        await session.close()
                await self._release_attempt(succeeded=succeeded, proxy_url=assigned_proxy)
                self._state["message"] = (
                    f"并发注册进行中：已完成 {self._state['succeeded']}/{self._state['target_count']} · "
                    f"失败 {self._state['failed']} · 跳过 {self._state['skipped']}"
                )

            if not self._stop_event.is_set():
                await asyncio.sleep(0.5)
