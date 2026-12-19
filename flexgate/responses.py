"""OpenAI Responses API ⇄ Anthropic Messages API translation.

flexgate serves ``POST /v1/responses`` for two kinds of upstream:

* ``wire: responses`` providers expose a native Responses endpoint — the
  request and the answer are passed through untouched;
* every other provider (``wire: anthropic`` — zhipu, MiniMax, Xiaomi MiMo,
  DeepSeek, ...) speaks Anthropic Messages only. This module converts the
  Responses request into a Messages request and re-frames the upstream
  answer (JSON or SSE) as a Responses payload, so Codex CLI and OpenAI SDK
  clients can talk to those providers unchanged.

Mapping:

===============================  ==========================================
Responses request                 Anthropic request
===============================  ==========================================
``instructions``, system/developer ``system``
input items                      ``messages`` (adjacent same-role merged)
``max_output_tokens``            ``max_tokens`` (model-specific default)
``reasoning.effort``             ``output_config.effort`` on models that accept it
                                 (MiniMax-M4, DeepSeek-Flash)
``tools`` function/local_shell/  ``tools`` (``input_schema``)
custom
``tool_choice``                  ``tool_choice`` (``none`` drops the tools)
``parallel_tool_calls: false``   ``tool_choice.disable_parallel_tool_use``
``temperature`` / ``top_p``      same, temperature clamped to 0..1
===============================  ==========================================

===============================  ==========================================
Anthropic answer                 Responses answer
===============================  ==========================================
``text`` blocks                  ``message`` item with ``output_text``
``thinking`` blocks              ``reasoning`` item with ``summary_text``
``tool_use`` blocks              ``function_call`` item (custom tools:
                                 ``custom_tool_call``)
``stop_reason: max_tokens``      ``status: incomplete``
usage incl. cache tokens         ``usage`` with ``input_tokens_details``
===============================  ==========================================

Streaming re-frames the Anthropic event stream as the Responses event
stream (``response.created`` → per-item added/delta/done → ``response.completed``)
and always terminates with a terminal event, even when the upstream stream
is cut short.
"""

from __future__ import annotations

import base64
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any

from starlette.responses import JSONResponse, StreamingResponse

logger = logging.getLogger("flexgate.responses")

# Anthropic requires max_tokens; Responses clients may omit max_output_tokens.
DEFAULT_MAX_TOKENS = 8192
# Models whose Anthropic endpoint accepts `output_config.effort` (reasoning.effort
# is forwarded to them) and a large output budget: MiniMax-M4 and DeepSeek-Flash
# (served by both MiniMax and the official DeepSeek API).
_EFFORT_MODELS = {"minimax-m4", "deepseek-flash"}
_MODEL_OUTPUT_BUDGETS = {
    **dict.fromkeys(_EFFORT_MODELS, 65536),
    "glm-5.4": 32768,
    "glm-5.3": 32768,
    "glm-5.3-flash": 32768,
}


def default_max_tokens(model: str) -> int:
    """Messages requires a budget even when the Responses client leaves it unset."""
    return _MODEL_OUTPUT_BUDGETS.get(model.casefold(), DEFAULT_MAX_TOKENS)

# Anthropic tool names are restricted to this shape.
_LOCAL_SHELL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "command": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Command argv to execute.",
        },
        "workdir": {"type": "string", "description": "Working directory."},
        "timeout_ms": {"type": "integer", "description": "Timeout in milliseconds."},
        "with_escalated_permissions": {"type": "boolean"},
        "justification": {"type": "string"},
    },
    "required": ["command"],
    "additionalProperties": False,
}

_SSE_HEADERS = {
    "content-type": "text/event-stream",
    "cache-control": "no-cache",
    "connection": "keep-alive",
}


class TranslationError(ValueError):
    """The Responses request cannot be expressed as an Anthropic request."""


@dataclass
class TranslationContext:
    """Per-request state shared by the request and answer translators."""

    model: str = ""
    request: dict = field(default_factory=dict)
    # Names of Responses ``custom`` tools: their calls come back as
    # ``custom_tool_call`` items instead of ``function_call``.
    custom_tools: set[str] = field(default_factory=set)
    created_at: int = field(default_factory=lambda: int(time.time()))


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _response_id(anthropic_id: Any) -> str:
    if isinstance(anthropic_id, str) and anthropic_id:
        return "resp_" + anthropic_id.removeprefix("msg_")
    return _new_id("resp")


def _loads(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


# ── request: Responses → Anthropic ──────────────────────────────────


def _iter_input_items(value: Any) -> list[dict]:
    if value is None:
        return []
    if isinstance(value, str):
        return [{"type": "message", "role": "user", "content": value}]
    if isinstance(value, dict):
        return [value]
    if not isinstance(value, list):
        return []
    items: list[dict] = []
    for item in value:
        if isinstance(item, str):
            items.append({"type": "message", "role": "user", "content": item})
        elif isinstance(item, dict):
            items.append(item)
    return items


def _image_block(part: dict) -> dict | None:
    url = part.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    if isinstance(url, str) and url.startswith("data:"):
        header, _, data = url[5:].partition(",")
        media_type = header.split(";")[0] or "image/png"
        if not data:
            return None
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data},
        }
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    if part.get("file_id"):
        return {"type": "text", "text": "[flexgate] image input by file_id is not supported here"}
    return None


def _file_block(part: dict) -> dict | None:
    name = part.get("filename") or "file"
    data = part.get("file_data")
    if isinstance(data, str) and data.startswith("data:"):
        header, _, payload = data[5:].partition(",")
        media_type = header.split(";")[0] or "application/octet-stream"
        if "base64" in header and media_type == "application/pdf" and payload:
            return {
                "type": "document",
                "source": {"type": "base64", "media_type": media_type, "data": payload},
            }
        if "base64" in header and media_type.startswith("text/") and payload:
            try:
                text = base64.b64decode(payload).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - malformed payload, degrade to a note
                return None
            return {"type": "text", "text": f"[flexgate] file {name}:\n{text}"}
    return {"type": "text", "text": f"[flexgate] file input '{name}' is not supported here"}


def _content_blocks(content: Any) -> list[dict]:
    """Responses message content (string or part list) → Anthropic blocks."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return []
    blocks: list[dict] = []
    for part in content:
        if isinstance(part, str):
            if part:
                blocks.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype in ("input_text", "output_text", "text", "summary_text"):
            text = part.get("text") or ""
            if text:
                blocks.append({"type": "text", "text": text})
        elif ptype == "refusal":
            text = part.get("refusal") or ""
            if text:
                blocks.append({"type": "text", "text": text})
        elif ptype == "input_image":
            block = _image_block(part)
            if block:
                blocks.append(block)
        elif ptype == "input_file":
            block = _file_block(part)
            if block:
                blocks.append(block)
        elif ptype == "input_audio":
            blocks.append({"type": "text", "text": "[flexgate] audio input is not supported here"})
        else:
            logger.debug("responses: dropping content part type %r", ptype)
    return blocks


def _blocks_to_text(blocks: list[dict]) -> str:
    return "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()


def _tool_result_content(output: Any) -> str | list[dict]:
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        blocks = _content_blocks(output)
        return blocks if blocks else ""
    if isinstance(output, dict):
        return json.dumps(output, ensure_ascii=False)
    return str(output)


def _append_message(messages: list[dict], role: str, blocks: list[dict]) -> None:
    """Append blocks, merging into the previous message when the role repeats.

    Anthropic requires alternating roles and wants every ``tool_result`` of a
    turn inside the single user message that follows the assistant turn.
    """
    if not blocks:
        return
    if messages and messages[-1]["role"] == role:
        messages[-1]["content"].extend(blocks)
    else:
        messages.append({"role": role, "content": list(blocks)})


def _call_id(item: dict) -> str:
    for key in ("call_id", "id"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return _new_id("call")


def _anthropic_tools(tools: Any, ctx: TranslationContext) -> list[dict]:
    if not isinstance(tools, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()

    def add(entry: dict) -> None:
        name = entry.get("name")
        if not isinstance(name, str) or not name or name in seen:
            return
        seen.add(name)
        out.append(entry)

    for tool in tools:
        if not isinstance(tool, dict):
            continue
        ttype = tool.get("type") or "function"
        if ttype == "function":
            spec = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            name = spec.get("name")
            if not isinstance(name, str) or not name:
                continue
            schema = spec.get("parameters") or spec.get("input_schema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            entry: dict = {"name": name, "input_schema": schema}
            description = spec.get("description")
            if isinstance(description, str) and description:
                entry["description"] = description
            add(entry)
        elif ttype == "custom":
            name = tool.get("name")
            if not isinstance(name, str) or not name:
                continue
            ctx.custom_tools.add(name)
            description = tool.get("description") or ""
            add({
                "name": name,
                "description": (
                    f"{description} Pass the complete tool input as one string in 'input'."
                ).strip(),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "input": {
                            "type": "string",
                            "description": "Raw tool input, exactly as the tool expects it.",
                        }
                    },
                    "required": ["input"],
                },
            })
        elif ttype == "local_shell":
            add({
                "name": "local_shell",
                "description": "Run a shell command on the local machine.",
                "input_schema": _LOCAL_SHELL_SCHEMA,
            })
        else:
            logger.debug("responses: dropping unsupported tool type %r", ttype)
    return out


def _anthropic_tool_choice(choice: Any) -> dict | None:
    if isinstance(choice, str):
        if choice == "auto":
            return {"type": "auto"}
        if choice == "required":
            return {"type": "any"}
        return None
    if not isinstance(choice, dict):
        return None
    ctype = choice.get("type")
    function = choice.get("function") if isinstance(choice.get("function"), dict) else {}
    name = choice.get("name") or function.get("name")
    if ctype in ("function", "custom") and isinstance(name, str) and name:
        return {"type": "tool", "name": name}
    if ctype == "required":
        return {"type": "any"}
    if ctype == "allowed_tools":
        return {"type": "any"} if choice.get("mode") == "required" else {"type": "auto"}
    if ctype == "auto":
        return {"type": "auto"}
    return None


def responses_request_to_anthropic(
    body: dict, *, model: str | None = None, forward_effort: bool = False
) -> tuple[dict, TranslationContext]:
    """Translate a Responses create request into an Anthropic Messages request."""
    if not isinstance(body, dict):
        raise TranslationError("request body must be a JSON object")

    ctx = TranslationContext(model=str(model or body.get("model") or ""), request=body)

    system_parts: list[str] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        system_parts.append(instructions.strip())
    elif isinstance(instructions, list):
        text = _blocks_to_text(_content_blocks(instructions))
        if text:
            system_parts.append(text)

    messages: list[dict] = []
    for item in _iter_input_items(body.get("input")):
        itype = item.get("type") or ("message" if "role" in item else "")
        if itype == "message":
            role = item.get("role") or "user"
            blocks = _content_blocks(item.get("content"))
            if role in ("system", "developer"):
                text = _blocks_to_text(blocks)
                if text:
                    system_parts.append(text)
                continue
            _append_message(messages, "assistant" if role == "assistant" else "user", blocks)
        elif itype == "function_call":
            name = item.get("name") or ""
            parsed = _loads(item.get("arguments"))
            tool_input = parsed if isinstance(parsed, dict) else {"input": parsed}
            _append_message(messages, "assistant", [{
                "type": "tool_use",
                "id": _call_id(item),
                "name": name,
                "input": tool_input,
            }])
        elif itype == "custom_tool_call":
            _append_message(messages, "assistant", [{
                "type": "tool_use",
                "id": _call_id(item),
                "name": item.get("name") or "",
                "input": {"input": item.get("input") or ""},
            }])
        elif itype in ("function_call_output", "custom_tool_call_output"):
            _append_message(messages, "user", [{
                "type": "tool_result",
                "tool_use_id": _call_id(item),
                "content": _tool_result_content(item.get("output")),
            }])
        elif itype == "reasoning":
            # Upstream thinking blocks need a signature to be replayed; drop them.
            continue
        else:
            logger.debug("responses: dropping input item type %r", itype)

    if not messages:
        raise TranslationError("'input' must contain at least one message")
    if messages[0]["role"] != "user":
        # Anthropic conversations start with a user turn.
        messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "Continue."}]})

    out: dict = {"model": ctx.model, "messages": messages}
    if system_parts:
        out["system"] = "\n\n".join(system_parts)

    max_tokens = body.get("max_output_tokens")
    if max_tokens is None:
        max_tokens = default_max_tokens(ctx.model)
    elif type(max_tokens) is not int or max_tokens <= 0:
        raise TranslationError("max_output_tokens must be a positive integer")
    out["max_tokens"] = max_tokens

    reasoning = body.get("reasoning")
    if (forward_effort or ctx.model.casefold() in _EFFORT_MODELS) and isinstance(reasoning, dict):
        effort = reasoning.get("effort")
        if effort is not None:
            if effort == "minimal":
                effort = "low"
            if effort not in ("low", "medium", "high", "xhigh", "max"):
                raise TranslationError(f"Unsupported reasoning.effort for {ctx.model}")
            out["output_config"] = {"effort": effort}

    tools = _anthropic_tools(body.get("tools"), ctx)
    choice = body.get("tool_choice")
    if isinstance(choice, str) and choice == "none":
        tools = []
    if tools:
        tool_choice = _anthropic_tool_choice(choice) or {"type": "auto"}
        if body.get("parallel_tool_calls") is False:
            tool_choice = {**tool_choice, "disable_parallel_tool_use": True}
        out["tools"] = tools
        out["tool_choice"] = tool_choice

    temperature = body.get("temperature")
    if isinstance(temperature, (int, float)) and not isinstance(temperature, bool):
        out["temperature"] = min(max(float(temperature), 0.0), 1.0)
    top_p = body.get("top_p")
    if isinstance(top_p, (int, float)) and not isinstance(top_p, bool):
        out["top_p"] = min(max(float(top_p), 0.0), 1.0)
    if body.get("stream"):
        out["stream"] = True

    return out, ctx


# ── answer: Anthropic → Responses ───────────────────────────────────


def _responses_usage(usage: dict) -> dict:
    """Anthropic usage → Responses usage (cache tokens folded into input)."""
    if not isinstance(usage, dict):
        usage = {}
    plain = _int(usage.get("input_tokens"))
    cache_read = _int(usage.get("cache_read_input_tokens"))
    cache_write = _int(usage.get("cache_creation_input_tokens"))
    output_tokens = _int(usage.get("output_tokens"))
    input_tokens = plain + cache_read + cache_write
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": cache_read},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": input_tokens + output_tokens,
    }


def _custom_tool_input(arguments: str) -> str:
    """Model arguments for a ``custom`` tool → the raw text the tool expects."""
    parsed = _loads(arguments)
    if isinstance(parsed, dict) and isinstance(parsed.get("input"), str):
        return parsed["input"]
    if isinstance(parsed, str):
        return parsed
    return arguments


def _tool_call_item(block: dict, ctx: TranslationContext) -> dict:
    call_id = block.get("id") or _new_id("call")
    name = block.get("name") or ""
    tool_input = block.get("input")
    if not isinstance(tool_input, dict):
        tool_input = {} if tool_input is None else {"input": tool_input}
    if name in ctx.custom_tools:
        raw = tool_input.get("input")
        return {
            "id": _new_id("ctc"),
            "type": "custom_tool_call",
            "status": "completed",
            "call_id": call_id,
            "name": name,
            "input": raw if isinstance(raw, str) else json.dumps(tool_input, ensure_ascii=False),
        }
    return {
        "id": _new_id("fc"),
        "type": "function_call",
        "status": "completed",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps(tool_input, ensure_ascii=False),
    }


def _output_items(content: Any, ctx: TranslationContext) -> list[dict]:
    if not isinstance(content, list):
        return []
    items: list[dict] = []
    texts: list[str] = []

    def flush_text() -> None:
        if not texts:
            return
        items.append({
            "id": _new_id("msg"),
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "".join(texts), "annotations": []}],
        })
        texts.clear()

    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = block.get("text") or ""
            if text:
                texts.append(text)
        elif btype == "thinking":
            flush_text()
            items.append({
                "id": _new_id("rs"),
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": block.get("thinking") or ""}],
            })
        elif btype == "tool_use":
            flush_text()
            items.append(_tool_call_item(block, ctx))
        elif btype == "redacted_thinking":
            continue
        else:
            logger.debug("responses: dropping answer block type %r", btype)
    flush_text()
    return items


def _status_from_stop(stop_reason: Any) -> tuple[str, dict | None]:
    if stop_reason == "max_tokens":
        return "incomplete", {"reason": "max_output_tokens"}
    return "completed", None


def _response_object(
    ctx: TranslationContext,
    *,
    response_id: str,
    status: str,
    output: list[dict],
    usage: dict,
    model: str | None = None,
    incomplete_details: dict | None = None,
    error: dict | None = None,
) -> dict:
    request = ctx.request
    return {
        "id": response_id,
        "object": "response",
        "created_at": ctx.created_at,
        "status": status,
        "error": error,
        "incomplete_details": incomplete_details,
        "instructions": request.get("instructions"),
        "max_output_tokens": request.get("max_output_tokens"),
        "model": model or ctx.model,
        "output": output,
        "parallel_tool_calls": request.get("parallel_tool_calls", True),
        "previous_response_id": request.get("previous_response_id"),
        "reasoning": request.get("reasoning") or {"effort": None, "summary": None},
        "store": request.get("store", False),
        "temperature": request.get("temperature"),
        "text": request.get("text") or {"format": {"type": "text"}},
        "tool_choice": request.get("tool_choice", "auto"),
        "tools": request.get("tools") or [],
        "top_p": request.get("top_p"),
        "truncation": request.get("truncation", "disabled"),
        "usage": usage,
        "user": request.get("user"),
        "metadata": request.get("metadata") or {},
    }


def anthropic_to_responses(data: dict, ctx: TranslationContext) -> dict:
    """Translate a non-streaming Anthropic message into a Responses object."""
    status, incomplete = _status_from_stop(data.get("stop_reason"))
    return _response_object(
        ctx,
        response_id=_response_id(data.get("id")),
        status=status,
        output=_output_items(data.get("content"), ctx),
        usage=_responses_usage(data.get("usage") or {}),
        model=data.get("model") or ctx.model,
        incomplete_details=incomplete,
    )


# ── streaming: Anthropic SSE → Responses SSE ────────────────────────


@dataclass
class _OpenItem:
    """One output item being built from an Anthropic content block."""

    kind: str  # message | reasoning | function_call | custom_tool_call | ignored
    output_index: int
    item_id: str
    name: str = ""
    call_id: str = ""
    text: str = ""
    arguments: str = ""

    def message_item(self, status: str) -> dict:
        return {
            "id": self.item_id,
            "type": "message",
            "status": status,
            "role": "assistant",
            "content": [{"type": "output_text", "text": self.text, "annotations": []}],
        }

    def reasoning_item(self) -> dict:
        return {
            "id": self.item_id,
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": self.text}],
        }

    def tool_item(self, status: str, arguments: str) -> dict:
        if self.kind == "custom_tool_call":
            return {
                "id": self.item_id,
                "type": "custom_tool_call",
                "status": status,
                "call_id": self.call_id,
                "name": self.name,
                "input": _custom_tool_input(arguments),
            }
        return {
            "id": self.item_id,
            "type": "function_call",
            "status": status,
            "call_id": self.call_id,
            "name": self.name,
            "arguments": arguments,
        }


class StreamTranslator:
    """Re-frame an Anthropic SSE stream as Responses SSE events."""

    def __init__(self, ctx: TranslationContext) -> None:
        self.ctx = ctx
        self.seq = 0
        self.response_id = _response_id(None)
        self.model = ctx.model
        self.usage: dict = {}
        self.stop_reason: Any = None
        self.output: list[dict] = []
        self.items: dict[int, _OpenItem] = {}
        self.next_output_index = 0
        self.started = False
        self.failed = False
        self.raw = b""

    # -- emission helpers --

    def _emit(self, event_type: str, payload: dict) -> bytes:
        self.seq += 1
        data = {"type": event_type, "sequence_number": self.seq, **payload}
        return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()

    def _response(self, status: str, **kwargs: Any) -> dict:
        return _response_object(
            self.ctx,
            response_id=self.response_id,
            status=status,
            output=kwargs.pop("output", self.output),
            usage=_responses_usage(self.usage),
            model=self.model,
            **kwargs,
        )

    def _merge_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        for key, value in usage.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            current = self.usage.get(key)
            if current is None or value > current:
                self.usage[key] = value

    # -- event handlers --

    def _on_message_start(self, data: dict) -> Iterator[bytes]:
        message = data.get("message") or {}
        self.response_id = _response_id(message.get("id"))
        self.model = message.get("model") or self.model
        self._merge_usage(message.get("usage"))
        self.started = True
        yield self._emit("response.created", {"response": self._response("in_progress", output=[])})
        yield self._emit("response.in_progress", {"response": self._response("in_progress", output=[])})

    def _on_content_block_start(self, data: dict) -> Iterator[bytes]:
        index = data.get("index", 0)
        block = data.get("content_block") or {}
        btype = block.get("type")
        output_index = self.next_output_index
        self.next_output_index += 1

        if btype == "text":
            item = _OpenItem("message", output_index, _new_id("msg"))
            self.items[index] = item
            yield self._emit(
                "response.output_item.added",
                {"output_index": output_index, "item": item.message_item("in_progress")},
            )
            yield self._emit(
                "response.content_part.added",
                {
                    "item_id": item.item_id,
                    "output_index": output_index,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                },
            )
            initial = block.get("text") or ""
            if initial:
                item.text += initial
                yield self._emit(
                    "response.output_text.delta",
                    {
                        "item_id": item.item_id,
                        "output_index": output_index,
                        "content_index": 0,
                        "delta": initial,
                    },
                )
        elif btype == "thinking":
            item = _OpenItem("reasoning", output_index, _new_id("rs"))
            self.items[index] = item
            yield self._emit(
                "response.output_item.added",
                {"output_index": output_index, "item": {"id": item.item_id, "type": "reasoning", "summary": []}},
            )
            yield self._emit(
                "response.reasoning_summary_part.added",
                {
                    "item_id": item.item_id,
                    "output_index": output_index,
                    "summary_index": 0,
                    "part": {"type": "summary_text", "text": ""},
                },
            )
            initial = block.get("thinking") or ""
            if initial:
                item.text += initial
                yield self._emit(
                    "response.reasoning_summary_text.delta",
                    {
                        "item_id": item.item_id,
                        "output_index": output_index,
                        "summary_index": 0,
                        "delta": initial,
                    },
                )
        elif btype == "tool_use":
            name = block.get("name") or ""
            kind = "custom_tool_call" if name in self.ctx.custom_tools else "function_call"
            prefix = "ctc" if kind == "custom_tool_call" else "fc"
            item = _OpenItem(
                kind, output_index, _new_id(prefix),
                name=name, call_id=block.get("id") or _new_id("call"),
            )
            self.items[index] = item
            yield self._emit(
                "response.output_item.added",
                {"output_index": output_index, "item": item.tool_item("in_progress", "")},
            )
            initial = block.get("input")
            if isinstance(initial, dict) and initial:
                item.arguments += json.dumps(initial, ensure_ascii=False)
        else:
            self.items[index] = _OpenItem("ignored", output_index, "")
            logger.debug("responses: ignoring streamed block type %r", btype)

    def _on_content_block_delta(self, data: dict) -> Iterator[bytes]:
        item = self.items.get(data.get("index", 0))
        if item is None or item.kind == "ignored":
            return
        delta = data.get("delta") or {}
        dtype = delta.get("type")
        if dtype == "text_delta" and item.kind == "message":
            text = delta.get("text") or ""
            if not text:
                return
            item.text += text
            yield self._emit(
                "response.output_text.delta",
                {
                    "item_id": item.item_id,
                    "output_index": item.output_index,
                    "content_index": 0,
                    "delta": text,
                },
            )
        elif dtype == "thinking_delta" and item.kind == "reasoning":
            text = delta.get("thinking") or ""
            if not text:
                return
            item.text += text
            yield self._emit(
                "response.reasoning_summary_text.delta",
                {
                    "item_id": item.item_id,
                    "output_index": item.output_index,
                    "summary_index": 0,
                    "delta": text,
                },
            )
        elif dtype == "input_json_delta" and item.kind in ("function_call", "custom_tool_call"):
            partial = delta.get("partial_json") or ""
            if not partial:
                return
            item.arguments += partial
            if item.kind == "function_call":
                yield self._emit(
                    "response.function_call_arguments.delta",
                    {"item_id": item.item_id, "output_index": item.output_index, "delta": partial},
                )

    def _close_item(self, item: _OpenItem) -> Iterator[bytes]:
        if item.kind == "message":
            yield self._emit(
                "response.output_text.done",
                {
                    "item_id": item.item_id,
                    "output_index": item.output_index,
                    "content_index": 0,
                    "text": item.text,
                },
            )
            yield self._emit(
                "response.content_part.done",
                {
                    "item_id": item.item_id,
                    "output_index": item.output_index,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": item.text, "annotations": []},
                },
            )
            final = item.message_item("completed")
        elif item.kind == "reasoning":
            yield self._emit(
                "response.reasoning_summary_text.done",
                {
                    "item_id": item.item_id,
                    "output_index": item.output_index,
                    "summary_index": 0,
                    "text": item.text,
                },
            )
            yield self._emit(
                "response.reasoning_summary_part.done",
                {
                    "item_id": item.item_id,
                    "output_index": item.output_index,
                    "summary_index": 0,
                    "part": {"type": "summary_text", "text": item.text},
                },
            )
            final = item.reasoning_item()
        elif item.kind == "function_call":
            yield self._emit(
                "response.function_call_arguments.done",
                {
                    "item_id": item.item_id,
                    "output_index": item.output_index,
                    "arguments": item.arguments,
                },
            )
            final = item.tool_item("completed", item.arguments)
        elif item.kind == "custom_tool_call":
            raw = _custom_tool_input(item.arguments)
            yield self._emit(
                "response.custom_tool_call_input.done",
                {"item_id": item.item_id, "output_index": item.output_index, "input": raw},
            )
            final = item.tool_item("completed", item.arguments)
        else:
            return
        self.output.append(final)
        yield self._emit(
            "response.output_item.done",
            {"output_index": item.output_index, "item": final},
        )

    def _on_content_block_stop(self, data: dict) -> Iterator[bytes]:
        item = self.items.pop(data.get("index", 0), None)
        if item is None:
            return
        yield from self._close_item(item)

    def _on_message_delta(self, data: dict) -> Iterator[bytes]:
        delta = data.get("delta") or {}
        if delta.get("stop_reason"):
            self.stop_reason = delta.get("stop_reason")
        self._merge_usage(data.get("usage"))

    def _on_error(self, data: dict) -> Iterator[bytes]:
        error = data.get("error") or {}
        self.failed = True
        yield self._emit(
            "error",
            {
                "code": error.get("type") or "upstream_error",
                "message": error.get("message") or "upstream stream error",
                "param": None,
            },
        )

    def _handle_event(self, raw: bytes) -> Iterator[bytes]:
        event_name = ""
        data_lines: list[str] = []
        for line in raw.decode("utf-8", "replace").splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            return
        try:
            data = json.loads("\n".join(data_lines))
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        etype = data.get("type") or event_name
        if etype == "message_start":
            yield from self._on_message_start(data)
        elif etype == "content_block_start":
            yield from self._on_content_block_start(data)
        elif etype == "content_block_delta":
            yield from self._on_content_block_delta(data)
        elif etype == "content_block_stop":
            yield from self._on_content_block_stop(data)
        elif etype == "message_delta":
            self._on_message_delta(data)  # state only, emits no event
        elif etype == "error":
            yield from self._on_error(data)

    def _finish(self) -> Iterator[bytes]:
        if not self.started:
            # The upstream answered 200 but not with Anthropic events (some
            # providers ignore stream=true): frame a plain JSON body instead.
            text = self.raw.decode("utf-8", "replace").strip()
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, dict) and ("content" in data or data.get("type") == "message"):
                payload = anthropic_to_responses(data, self.ctx)
                yield self._emit(
                    "response.created",
                    {"response": {**payload, "status": "in_progress", "output": []}},
                )
                terminal = "response.incomplete" if payload["status"] == "incomplete" else "response.completed"
                yield self._emit(terminal, {"response": payload})
                return
            message = text[:500] or "upstream returned no stream events"
            logger.warning("responses: untranslatable upstream stream: %s", message)
            yield self._emit(
                "response.failed",
                {
                    "response": self._response(
                        "failed",
                        output=[],
                        error={"code": "upstream_error", "message": message},
                    )
                },
            )
            return

        for index in sorted(self.items):
            item = self.items.pop(index)
            yield from self._close_item(item)

        if self.failed:
            yield self._emit("response.failed", {"response": self._response("failed")})
            return
        status, incomplete = _status_from_stop(self.stop_reason)
        if status == "incomplete":
            yield self._emit(
                "response.incomplete",
                {"response": self._response("incomplete", incomplete_details=incomplete)},
            )
        else:
            yield self._emit("response.completed", {"response": self._response("completed")})

    async def translate(self, source: AsyncIterator[bytes]) -> AsyncGenerator[bytes, None]:
        buffer = b""
        async for chunk in source:
            if not self.started:
                self.raw = (self.raw + chunk)[:1_048_576]
            buffer += chunk
            if buffer.endswith(b"\r"):
                continue  # wait for the next chunk before normalizing newlines
            buffer = buffer.replace(b"\r\n", b"\n")
            while b"\n\n" in buffer:
                raw, _, buffer = buffer.partition(b"\n\n")
                for event in self._handle_event(raw):
                    yield event
        if buffer.strip():
            for event in self._handle_event(buffer.replace(b"\r\n", b"\n")):
                yield event
        for event in self._finish():
            yield event


# ── response wrapper used by the server ─────────────────────────────


def translate_response(
    resp: JSONResponse | StreamingResponse, ctx: TranslationContext
) -> JSONResponse | StreamingResponse:
    """Re-frame a proxied Anthropic answer as a Responses answer."""
    if isinstance(resp, JSONResponse):
        if resp.status_code != 200:
            return resp  # upstream errors keep their status and body
        try:
            data = json.loads(resp.body)
        except ValueError:
            return resp
        if not isinstance(data, dict):
            return resp
        return JSONResponse(anthropic_to_responses(data, ctx))
    if isinstance(resp, StreamingResponse):
        translator = StreamTranslator(ctx)
        return StreamingResponse(
            translator.translate(resp.body_iterator),
            status_code=200,
            headers=dict(_SSE_HEADERS),
        )
    return resp
