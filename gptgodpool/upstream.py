"""Official GPT-GOD OpenAI-compatible API upstream forwarder with prompt-based Function Calling."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .god_client import GPTGOD_OPENAI_BASE, _fmt_http_error
from .models import ChatRequest
from .store import Store
from .tool_calling import (
    ToolProtocolError,
    normalise_message_for_upstream,
    parse_tool_output,
    prepare_tool_messages,
    select_tools,
    validate_tool_calls_against_schema,
)


class UpstreamError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        *,
        retry_after: float = 60.0,
        insufficient_credits: bool = False,
    ):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.insufficient_credits = insufficient_credits


def _build_wire_messages(normalized: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for msg in normalized:
        role = str(msg.get("role") or "user")
        text = str(msg.get("content") or "")
        imgs = [u for u in (msg.get("images") or []) if isinstance(u, str) and u.strip()]
        if imgs:
            parts: list[dict[str, Any]] = []
            if text:
                parts.append({"type": "text", "text": text})
            for url in imgs:
                parts.append({"type": "image_url", "image_url": {"url": url}})
            out.append({"role": role, "content": parts})
        else:
            out.append({"role": role, "content": text})
    return out


def _extract_error(status_code: int, raw_body: bytes, retry_after_hdr: str | None = None) -> UpstreamError:
    retry_after = 60.0
    if retry_after_hdr:
        with contextlib.suppress(ValueError):
            retry_after = max(5.0, float(retry_after_hdr))
    msg = ""
    code = ""
    with contextlib.suppress(ValueError, UnicodeDecodeError):
        parsed = json.loads(raw_body.decode("utf-8", "replace"))
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
                code = str(err.get("code") or err.get("type") or "")
            elif isinstance(err, str):
                msg = err
            if not msg and isinstance(parsed.get("msg"), str):
                msg = parsed["msg"]
    detail = msg or raw_body.decode("utf-8", "replace")[:240] or f"GPT-GOD 上游错误 (HTTP {status_code})"
    low = (detail + " " + code).lower()
    insufficient = (
        status_code == 402
        or "insufficient" in low
        or "积分不足" in detail
        or "quota" in low
        or "balance" in low
    )
    if insufficient:
        return UpstreamError(402, detail, retry_after=1800.0, insufficient_credits=True)
    if status_code == 429:
        return UpstreamError(429, detail, retry_after=max(retry_after, 60.0))
    if status_code in (401, 403):
        return UpstreamError(status_code, detail, retry_after=300.0)
    return UpstreamError(status_code if status_code >= 500 else 502, detail, retry_after=retry_after)


class Upstream:
    def __init__(self, store: Store, transport_factory=None):
        self.store = store
        self.tool_retries = int(os.getenv("GPTGODPOOL_TOOL_RETRIES", "2"))
        self._transport_factory = transport_factory

    def _make_client(self, account: dict[str, Any]) -> httpx.AsyncClient:
        proxy = str(account.get("proxy") or "").strip() or os.getenv("GPTGODPOOL_PROXY", "").strip()
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(connect=20.0, read=180.0, write=30.0, pool=10.0),
            "trust_env": False,
            "follow_redirects": False,
        }
        if self._transport_factory is not None:
            kwargs["transport"] = self._transport_factory(account["id"])
        elif proxy:
            kwargs["proxy"] = proxy
        return httpx.AsyncClient(**kwargs)

    async def stream_raw(
        self,
        account: dict[str, Any],
        model: str,
        normalized_messages: list[dict[str, Any]],
        *,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]:
        api_key = self.store.account_api_key(account["id"])
        if not api_key:
            raise UpstreamError(401, "账号未配置官方 API Key")

        body: dict[str, Any] = {
            "model": model,
            "messages": _build_wire_messages(normalized_messages),
            "stream": True,
        }
        if temperature is not None:
            body["temperature"] = temperature
        if top_p is not None:
            body["top_p"] = top_p
        if max_tokens is not None:
            body["max_tokens"] = max_tokens

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Include-Credits": "1",
        }

        emitted = False
        try:
            async with self._make_client(account) as client:
                async with client.stream(
                    "POST",
                    f"{GPTGOD_OPENAI_BASE}/chat/completions",
                    headers=headers,
                    json=body,
                ) as resp:
                    if resp.status_code != 200:
                        raw_err = await resp.aread()
                        raise _extract_error(resp.status_code, raw_err, resp.headers.get("retry-after"))

                    content_type = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" not in content_type:
                        raw_json = await resp.aread()
                        try:
                            data = json.loads(raw_json.decode("utf-8", "replace"))
                        except ValueError as exc:
                            raise UpstreamError(502, "GPT-GOD 返回了无效 JSON 响应") from exc
                        text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                        if text:
                            emitted = True
                            yield text
                        if not emitted:
                            raise UpstreamError(502, "GPT-GOD 未返回任何回复文本", retry_after=30.0)
                        return

                    async for line in resp.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            evt = json.loads(data_str)
                        except ValueError:
                            continue
                        if not isinstance(evt, dict):
                            continue
                        if evt.get("error"):
                            raise _extract_error(502, json.dumps({"error": evt["error"]}).encode("utf-8"))
                        choices = evt.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if isinstance(content, str) and content:
                            emitted = True
                            yield content
        except httpx.HTTPError as exc:
            raise UpstreamError(502, f"连接 GPT-GOD 官方 API 失败: {_fmt_http_error(exc)}", retry_after=30.0) from exc

        if not emitted:
            raise UpstreamError(502, "GPT-GOD 未返回任何回复文本", retry_after=30.0)

    async def complete_with_tools(
        self,
        account: dict[str, Any],
        request: ChatRequest,
        model: str,
    ) -> tuple[dict[str, Any], str]:
        tools, mode, forced_name = select_tools(request.tools, request.tool_choice)
        parallel = True if request.parallel_tool_calls is None else bool(request.parallel_tool_calls)
        if not tools:
            normalized = [normalise_message_for_upstream(m) for m in request.messages]
            text = "".join(
                [
                    d
                    async for d in self.stream_raw(
                        account,
                        model,
                        normalized,
                        temperature=request.temperature,
                        top_p=request.top_p,
                        max_tokens=request.max_tokens,
                    )
                ]
            )
            return {"role": "assistant", "content": text}, "stop"

        prepared = prepare_tool_messages(request.messages, tools, mode, forced_name)
        for attempt in range(self.tool_retries + 1):
            text = "".join(
                [
                    d
                    async for d in self.stream_raw(
                        account,
                        model,
                        prepared,
                        temperature=request.temperature,
                        top_p=request.top_p,
                        max_tokens=request.max_tokens,
                    )
                ]
            )
            parse_err: str | None = None
            try:
                parsed = parse_tool_output(text)
                errors = validate_tool_calls_against_schema(parsed, tools, mode, parallel_tool_calls=parallel)
            except ToolProtocolError as exc:
                parsed = None
                parse_err = str(exc)
                errors = [parse_err]

            if not errors and parsed is not None:
                if parsed.calls:
                    tool_calls = [
                        {
                            "id": c["id"],
                            "type": "function",
                            "function": {
                                "name": c["name"],
                                "arguments": json.dumps(c["arguments"], ensure_ascii=False, separators=(",", ":")),
                            },
                        }
                        for c in parsed.calls
                    ]
                    return {"role": "assistant", "content": parsed.clean_text or None, "tool_calls": tool_calls}, "tool_calls"
                return {"role": "assistant", "content": parsed.clean_text}, "stop"

            if attempt >= self.tool_retries:
                raise UpstreamError(502, f"工具调用输出校验失败: {'; '.join(errors)}")

            prepared = [
                *prepared,
                {"role": "assistant", "content": text, "images": []},
                {
                    "role": "user",
                    "content": (
                        "你的上一次工具调用格式未通过校验：\n"
                        + "\n".join(f"- {e}" for e in errors)
                        + "\n请严格按照 @@TOOL_CALL_BEGIN@@ 与 @@TOOL_CALL_END@@ 标记和 JSON Schema 重新输出。"
                    ),
                    "images": [],
                },
            ]
        raise UpstreamError(502, "工具调用重试耗尽")
