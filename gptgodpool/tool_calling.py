"""Prompt-based Function Calling (injection + extraction + JSON Schema validation) for GPTGodPool."""

from __future__ import annotations

import copy
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator

from .models import ChatMessage

TOOL_CALL_BEGIN = "@@TOOL_CALL_BEGIN@@"
TOOL_CALL_END = "@@TOOL_CALL_END@@"
# Tolerate missing leading/trailing @@, missing/extra underscores/hyphens/spaces,
# hallucinated trailing letter (BEGINA / ENDA), and arbitrary letter casing.
_TOOL_BEGIN = re.compile(
    r"(?:@{1,3}|(?<![A-Za-z0-9_]))\s*TOOL[\s_-]*CALL[\s_-]*BEGIN[A-Z]?\s*(?:@{1,3}|(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
_TOOL_END = re.compile(
    r"(?:@{1,3}|(?<![A-Za-z0-9_]))\s*TOOL[\s_-]*CALL[\s_-]*END[A-Z]?\s*(?:@{1,3}|(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
_TOOL_BLOCK = re.compile(
    rf"{_TOOL_BEGIN.pattern}\s*(.*?)\s*{_TOOL_END.pattern}",
    re.DOTALL | re.IGNORECASE,
)


@dataclass(slots=True)
class ParsedToolOutput:
    clean_text: str
    calls: list[dict[str, Any]]
    truncated: bool = False


class ToolProtocolError(ValueError):
    pass


def function_spec(tool: dict[str, Any]) -> dict[str, Any]:
    value = tool.get("function") if isinstance(tool.get("function"), dict) else tool
    return value if isinstance(value, dict) else {}


def validate_tools_declaration(tools: list[dict[str, Any]] | None, tool_choice: str | dict[str, Any] | None):
    select_tools(tools, tool_choice)
    for tool in tools or []:
        spec = function_spec(tool)
        if not spec.get("name") or tool.get("type", "function") != "function":
            raise ToolProtocolError("每个 tool 必须声明合法的 function name")
        Draft202012Validator.check_schema(spec.get("parameters", {"type": "object"}))
    names = [function_spec(t).get("name") for t in tools or []]
    if len(names) != len(set(names)):
        raise ToolProtocolError("函数名不能重复")
    if tool_choice not in (None, "auto", "none", "required") and not isinstance(tool_choice, dict):
        raise ToolProtocolError("无效的 tool_choice")
    if tool_choice == "required" and not tools:
        raise ToolProtocolError("tool_choice=required 需要提供 tools")
    if isinstance(tool_choice, dict) and not tools:
        raise ToolProtocolError("指定函数的 tool_choice 需要提供 tools")


def select_tools(
    tools: list[dict[str, Any]] | None,
    tool_choice: str | dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], str, str | None]:
    declarations = copy.deepcopy(tools or [])
    if not declarations or tool_choice == "none":
        return [], "none", None
    if isinstance(tool_choice, dict):
        selected = function_spec(tool_choice)
        name = str(selected.get("name") or "").strip()
        if not name:
            raise ToolProtocolError("指定 tool_choice 必须提供函数名")
        filtered = [item for item in declarations if str(function_spec(item).get("name") or "") == name]
        if not filtered:
            raise ToolProtocolError(f"tool_choice 引用了未知函数: {name}")
        return filtered, "named", name
    if tool_choice == "required":
        return declarations, "required", None
    return declarations, "auto", None


def build_tool_system_prompt(tools: list[dict[str, Any]], mode: str = "auto", forced_name: str | None = None) -> str:
    declarations = [function_spec(tool) for tool in tools]
    declaration_json = json.dumps(declarations, ensure_ascii=False, separators=(",", ":"))
    if mode == "named" and forced_name:
        choice_rule = f"You must call {forced_name}."
    elif mode == "required":
        choice_rule = "You must call at least one listed function."
    else:
        choice_rule = "Call tools when needed; otherwise reply normally. Never invent missing required parameters."

    return (
        f"External tools (call format only; keep conversation style). {choice_rule}\n"
        "Use ONLY the listed external functions.\n"
        "Output one JSON object per block, no markdown code fences; markers on separate lines:\n"
        f'{TOOL_CALL_BEGIN}\n{{"name":"function_name","arguments":{{}}}}\n{TOOL_CALL_END}\n'
        "Use consecutive blocks for multiple calls and stop after the final block.\n"
        f"Functions: {declaration_json}"
    )


def normalise_message_for_upstream(message: ChatMessage) -> dict[str, Any]:
    role = "system" if message.role == "developer" else message.role
    if role in {"tool", "function"}:
        tool_name = message.name or message.tool_call_id or "tool"
        return {
            "role": "user",
            "content": (
                f"[函数 {tool_name} 的执行结果]\n"
                f"{message.text_content()}\n"
                "请基于该结果继续完成用户请求；已有结果足够时直接回答。"
            ),
            "images": [],
        }
    if role == "assistant" and message.tool_calls:
        summaries: list[str] = []
        if message.text_content():
            summaries.append(message.text_content())
        for call in message.tool_calls:
            fn = call.get("function") if isinstance(call, dict) else None
            fn = fn if isinstance(fn, dict) else {}
            summaries.append(
                "[助手此前请求函数调用] "
                + str(fn.get("name") or "unknown")
                + " arguments="
                + str(fn.get("arguments") or "{}")
            )
        return {"role": "assistant", "content": "\n".join(summaries), "images": []}
    return {"role": role, "content": message.text_content(), "images": message.image_urls()}


def prepare_tool_messages(
    messages: list[ChatMessage],
    tools: list[dict[str, Any]],
    mode: str,
    forced_name: str | None,
) -> list[dict[str, Any]]:
    normalized = [normalise_message_for_upstream(m) for m in messages]
    prompt = build_tool_system_prompt(tools, mode, forced_name)
    insert_at = 0
    while insert_at < len(normalized) and normalized[insert_at].get("role") == "system":
        insert_at += 1
    normalized.insert(insert_at, {"role": "system", "content": prompt, "images": []})
    return normalized


def _strip_code_fence(raw: str) -> str:
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s*```$", "", raw)
    return raw.strip()


def _parse_call_items(raw: str) -> list[dict[str, Any]]:
    cleaned = _strip_code_fence(raw.strip())
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ToolProtocolError(f"invalid tool call JSON: {exc.msg}") from exc
    values = value if isinstance(value, list) else [value]
    out: list[dict[str, Any]] = []
    for item in values:
        if not isinstance(item, dict):
            raise ToolProtocolError("tool call block must contain a JSON object")
        name = str(item.get("name") or "").strip()
        arguments = item.get("arguments", {})
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError as exc:
                raise ToolProtocolError("tool arguments string is invalid JSON") from exc
        if not isinstance(arguments, dict):
            raise ToolProtocolError("tool arguments must be a JSON object")
        out.append({"id": f"call_{uuid.uuid4().hex[:24]}", "name": name, "arguments": arguments})
    return out


def parse_tool_output(text: str) -> ParsedToolOutput:
    calls: list[dict[str, Any]] = []
    last_end = 0
    for match in _TOOL_BLOCK.finditer(text):
        calls.extend(_parse_call_items(match.group(1)))
        last_end = match.end()

    # Check if there is a trailing BEGIN marker without a matching END marker
    tail = text[last_end:]
    trailing_begin = _TOOL_BEGIN.search(tail)
    if trailing_begin is not None:
        raw_tail = tail[trailing_begin.end() :].strip()
        # Recover gracefully if the model forgot the closing END marker after valid complete JSON
        if raw_tail:
            try:
                calls.extend(_parse_call_items(raw_tail))
                clean_prefix = _TOOL_BLOCK.sub("", text[: last_end + trailing_begin.start()]).strip()
                return ParsedToolOutput(clean_text=clean_prefix, calls=calls, truncated=False)
            except ToolProtocolError:
                pass
        clean_prefix = _TOOL_BLOCK.sub("", text[: last_end + trailing_begin.start()]).strip()
        return ParsedToolOutput(clean_text=clean_prefix, calls=calls, truncated=True)

    clean = _TOOL_BLOCK.sub("", text).strip()
    return ParsedToolOutput(clean_text=clean, calls=calls)


def validate_tool_calls_against_schema(
    parsed: ParsedToolOutput,
    tools: list[dict[str, Any]],
    mode: str,
    parallel_tool_calls: bool = True,
) -> list[str]:
    errors: list[str] = []
    if parsed.truncated:
        errors.append("Tool call block was truncated; return complete JSON and both markers")
    specs = {str(function_spec(t).get("name") or ""): function_spec(t) for t in tools}
    for call in parsed.calls:
        name = call["name"]
        if name not in specs:
            errors.append(f"Unknown function: {name}")
            continue
        schema = specs[name].get("parameters", {"type": "object"})
        errors.extend(e.message for e in Draft202012Validator(schema).iter_errors(call["arguments"]))
    if mode in ("required", "named") and not parsed.calls:
        errors.append("A function call is required")
    if not parallel_tool_calls and len(parsed.calls) > 1:
        errors.append("Return exactly one function call")
    return errors
