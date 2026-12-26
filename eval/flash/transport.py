"""Local Responses relay with a durable reservation before each official request."""

from __future__ import annotations

import http.client
import json
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import UnixStreamServer
from threading import Thread
from typing import Any, cast

from eval.flash.budget import (
    OUTPUT_LIMIT,
    REQUEST_LIMIT,
    BudgetExhausted,
    Ledger,
    RequestKind,
    Usage,
)
from eval.flash.provider import (
    EFFORT,
    MODEL,
    PROVIDER_REJECTION,
    OfficialResponses,
    _DispatchConnection,
)
from eval.flash.synthetic import history_stages
from eval.pilot.gateway import (
    MAX_BODY,
    MAX_TOTAL_BODY,
    exact_first_prompt,
)
from eval.pilot.protocol import checksum

TOOLS = ("apply_patch", "exec_command", "view_image", "write_stdin")
_TOOL_ITEMS = {"function_call", "custom_tool_call"}
_OUTPUT_TO_CALL = {
    "function_call_output": "function_call",
    "custom_tool_call_output": "custom_tool_call",
}
_TERMINAL = {"response.completed", "response.incomplete", "response.failed"}
_PROVIDER_ITEMS = _TOOL_ITEMS | {"message", "reasoning"}
_TEXT_ITEMS = _PROVIDER_ITEMS | _OUTPUT_TO_CALL.keys()
_BLOCKED_DATA = {"input_image", "input_file", "image", "output_image"}
# Pin the exact control frames observed with Codex CLI 0.177.4.
_COMPACT_INSTRUCTION_SHA = (
    "ab0c334d4faca17e3afbb9b16967c1b2fdcc7242a9a0880af57949fa236d6d07"
)
_SUMMARY_PREFIX_SIZE = 400
_SUMMARY_PREFIX_SHA = "371aca20f23d546135443e5c289f62b304aea1a9ce21cfa0e80e17d4c6020fd0"
_CONTINUE_TASK = "Continue the original user task. Use the previous assistant output as historical context."


@dataclass(frozen=True, repr=False)
class _Compaction:
    summary: str
    output: tuple[dict[str, Any], ...]


class _RequestReason(StrEnum):
    SIZE = "request_size"
    DEADLINE = "request_deadline"
    STOPPING = "caller_interrupted"
    DENIED = "provider_authorization_or_balance"
    PROVIDER_STREAM = "provider_stream_failure"
    REQUEST_LIMIT = "budget_or_request_limit"
    BODY_READ = "request_body_read"
    JSON = "request_json"
    INPUT = "input_structure"
    SESSION = "model_or_session"
    TOOLS = "tool_inventory"
    PROMPT = "authorized_prompt"
    HISTORY = "prior_context"
    TRANSLATED_SIZE = "translated_size"
    TRIAL_BYTES = "trial_byte_budget"


class _ProviderError(StrEnum):
    REASONING_HISTORY = "reasoning_history"
    CONTINUATION_ORDER = "continuation_order"
    TOOL_PAIR = "tool_pair"
    CONTEXT_LENGTH = "context_length"
    INVALID_REQUEST = "invalid_request"
    HTTP_ERROR = "http_error"
    STREAM_ERROR = "stream_error"


def _provider_error(status: int, error: object) -> _ProviderError:
    if status != 400:
        return _ProviderError.HTTP_ERROR
    if not isinstance(error, dict):
        return _ProviderError.INVALID_REQUEST
    details = " ".join(
        value.casefold()
        for key in ("code", "type", "param", "message")
        if isinstance(value := error.get(key), str)
    )
    if "reasoning_content" in details or "reasoning history" in details:
        return _ProviderError.REASONING_HISTORY
    if ("last message" in details or "last input item" in details) and (
        "user" in details or "assistant" in details
    ):
        return _ProviderError.CONTINUATION_ORDER
    if any(
        term in details
        for term in ("call_id", "function_call_output", "custom_tool_call_output")
    ):
        return _ProviderError.TOOL_PAIR
    if (
        "context_length_exceeded" in details
        or "context window" in details
        or "maximum context length" in details
    ):
        return _ProviderError.CONTEXT_LENGTH
    return _ProviderError.INVALID_REQUEST


class _RequestRejected(ValueError):
    def __init__(self, reason: _RequestReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


class _HistoryIssue(StrEnum):
    MISSING = "missing_evidence"
    ORDER = "order_mismatch"
    IDENTIFIER = "identifier_mismatch"
    CONTENT = "content_mismatch"
    PAIR = "tool_pair_mismatch"
    STREAM_MISSING = "stream_missing_evidence"
    STREAM_CONFLICT = "stream_conflict"


class _HistoryRejected(_RequestRejected):
    def __init__(self, issue: _HistoryIssue) -> None:
        super().__init__(_RequestReason.HISTORY)
        self.issue = issue


def _contains_unapproved_data(value: Any) -> bool:
    if isinstance(value, dict):
        return value.get("type") in _BLOCKED_DATA or any(
            _contains_unapproved_data(nested) for nested in value.values()
        )
    if isinstance(value, list):
        return any(_contains_unapproved_data(item) for item in value)
    return False


def _single_text(item: dict[str, Any], role: str, block_type: str) -> str | None:
    content = item.get("content")
    if (
        item.get("type") == "message"
        and item.get("role") == role
        and isinstance(content, list)
        and len(content) == 1
        and isinstance(content[0], dict)
        and content[0].get("type") == block_type
        and isinstance(text := content[0].get("text"), str)
    ):
        return text
    return None


def _is_summary(item: dict[str, Any], summary: str) -> bool:
    text = _single_text(item, "user", "input_text")
    if text is None:
        return False
    encoded = text.encode()
    return (
        encoded[_SUMMARY_PREFIX_SIZE:] == summary.encode()
        and checksum(encoded[:_SUMMARY_PREFIX_SIZE]) == _SUMMARY_PREFIX_SHA
    )


def _identifiers(item: dict[str, Any]) -> frozenset[str]:
    keys = ("id", "call_id") if item["type"] in _TOOL_ITEMS else ("id",)
    identifiers = [item.get(key) for key in keys]
    if any(value is not None and not isinstance(value, str) for value in identifiers):
        raise _HistoryRejected(_HistoryIssue.IDENTIFIER)
    return frozenset(value for value in identifiers if value)


def _text_parts(value: Any, *kinds: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(
        not isinstance(part, dict)
        or part.get("type") not in kinds
        or not isinstance(part.get("text"), str)
        for part in value
    ):
        raise _HistoryRejected(_HistoryIssue.CONTENT)
    return tuple(part["text"] for part in value)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _tool_payload(item: dict[str, Any]) -> str | None:
    if item.get("namespace") not in (None, "") or item.get("name") not in TOOLS:
        raise _HistoryRejected(_HistoryIssue.CONTENT)
    if item["type"] == "custom_tool_call":
        text = item.get("input")
        if text is not None and not isinstance(text, str):
            raise _HistoryRejected(_HistoryIssue.CONTENT)
        return text
    arguments = item.get("arguments")
    if arguments is None:
        return None
    try:
        if isinstance(arguments, str):
            arguments = json.loads(arguments, object_pairs_hook=_unique_object)
        if not isinstance(arguments, dict):
            raise TypeError
        return json.dumps(arguments, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise _HistoryRejected(_HistoryIssue.CONTENT) from None


def _payload(item: dict[str, Any]) -> tuple[str, ...] | str | None:
    if item["type"] == "reasoning":
        content = item.get("content")
        return () if content is None else _text_parts(content, "reasoning_text")
    if item["type"] == "message":
        if item.get("role") != "assistant":
            raise _HistoryRejected(_HistoryIssue.CONTENT)
        return _text_parts(item.get("content"), "output_text", "input_text")
    return _tool_payload(item)


@dataclass(frozen=True, eq=False, repr=False)
class _AttestedItem:
    item: dict[str, Any]
    identifiers: frozenset[str]
    payload: tuple[str, ...] | str | None


_REASONING_FIELDS = {"id", "content", "summary", "encrypted_content", "status"}


def _reasoning_fields(item: dict[str, Any]) -> set[str]:
    if item.get("summary") is not None:
        _text_parts(item["summary"], "summary_text")
    for key in ("encrypted_content", "status"):
        if item.get(key) is not None and not isinstance(item[key], str):
            raise _HistoryRejected(_HistoryIssue.CONTENT)
    return {
        key
        for key, value in item.items()
        if key != "type" and value not in (None, "", [])
    }


def _matching_reasoning_fields(item: dict[str, Any], other: dict[str, Any]) -> bool:
    encrypted = item.get("encrypted_content")
    if (
        isinstance(encrypted, str)
        and encrypted.strip()
        and encrypted == other.get("encrypted_content")
    ):
        return True
    summary = item.get("summary")
    return bool(
        summary
        and summary == other.get("summary")
        and any(text.strip() for text in _text_parts(summary, "summary_text"))
    )


def _reasoning_issue(
    observed: _AttestedItem, other: _AttestedItem
) -> _HistoryIssue | None:
    shared = _reasoning_fields(observed.item) & _reasoning_fields(other.item)
    body, other_body = observed.payload, other.payload
    if (body and other_body and body != other_body) or any(
        observed.item[field] != other.item[field]
        for field in shared - {"id", "content"}
    ):
        return _HistoryIssue.STREAM_CONFLICT
    if (
        observed.identifiers & other.identifiers
        or (body == other_body and any(text.strip() for text in (body or ())))
        or _matching_reasoning_fields(observed.item, other.item)
    ):
        return None
    return _HistoryIssue.STREAM_MISSING


def _merge_reasoning(observed: _AttestedItem, other: _AttestedItem) -> dict[str, Any]:
    """Retain valid fields after the two views have been matched."""
    streamed = _reasoning_fields(observed.item)
    terminal = _reasoning_fields(other.item)
    if terminal <= streamed:
        return observed.item
    if streamed <= terminal:
        return other.item
    if (streamed ^ terminal) - _REASONING_FIELDS:
        raise _HistoryRejected(_HistoryIssue.STREAM_MISSING)
    return observed.item | {key: other.item[key] for key in terminal - streamed}


def _attest_items(
    done: dict[int, dict[str, Any]], terminal: list[dict[str, Any]]
) -> tuple[_AttestedItem, ...]:
    """Merge two authenticated views of one response, with an unambiguous order."""
    streamed = sorted(done)
    left = {
        index: _AttestedItem(item, _identifiers(item), _payload(item))
        for index, item in done.items()
    }
    right = [
        _AttestedItem(item, _identifiers(item), _payload(item)) for item in terminal
    ]
    positions: dict[str, int] = {}
    for index, entry in left.items():
        for identifier in entry.identifiers:
            if identifier in positions:
                raise _HistoryRejected(_HistoryIssue.STREAM_CONFLICT)
            positions[identifier] = index

    def mismatch(index: int, entry: _AttestedItem) -> _HistoryIssue | None:
        observed = left[index]
        kind = observed.item["type"]
        if kind != entry.item["type"] or any(
            positions.get(identifier, index) != index
            for identifier in entry.identifiers
        ):
            return _HistoryIssue.STREAM_CONFLICT
        if kind in _TOOL_ITEMS:
            if observed.item["name"] != entry.item["name"]:
                return _HistoryIssue.STREAM_CONFLICT
            if observed.payload is None or entry.payload is None:
                return (
                    None
                    if observed.identifiers & entry.identifiers
                    else _HistoryIssue.STREAM_CONFLICT
                )
        if kind == "reasoning":
            return _reasoning_issue(observed, entry)
        return (
            None if observed.payload == entry.payload else _HistoryIssue.STREAM_CONFLICT
        )

    def merge(observed: _AttestedItem, other: _AttestedItem) -> _AttestedItem:
        identifiers = observed.identifiers | other.identifiers
        if observed.item["type"] == "reasoning":
            item = _merge_reasoning(observed, other)
            return _AttestedItem(item, identifiers, _payload(item))
        canonical = observed
        if observed.item["type"] in _TOOL_ITEMS and (
            observed.payload is None or not observed.item.get("call_id")
        ):
            canonical = other
        return _AttestedItem(canonical.item, identifiers, canonical.payload)

    if len(right) >= len(left):
        # A full terminal list can attest positions with no item.done.
        merged = right.copy()
        for index in streamed:
            if index >= len(right):
                raise _HistoryRejected(_HistoryIssue.STREAM_MISSING)
            issue = mismatch(index, right[index])
            if issue is not None:
                raise _HistoryRejected(issue)
            merged[index] = merge(left[index], right[index])
    else:
        # A partial terminal list can only attest a unique subsequence of the stream.
        if streamed != list(range(len(streamed))):
            raise _HistoryRejected(_HistoryIssue.STREAM_MISSING)

        def align(
            indices: Iterator[int], entries: Iterator[_AttestedItem]
        ) -> list[int]:
            matched = []
            for entry in entries:
                index = next((i for i in indices if mismatch(i, entry) is None), None)
                if index is None:
                    raise _HistoryRejected(_HistoryIssue.STREAM_CONFLICT)
                matched.append(index)
            return matched

        first = align(iter(streamed), iter(right))
        if first != align(reversed(streamed), reversed(right))[::-1]:
            raise _HistoryRejected(_HistoryIssue.STREAM_CONFLICT)
        merged = [left[index] for index in streamed]
        for index, entry in zip(first, right, strict=True):
            merged[index] = merge(left[index], entry)

    seen: set[str] = set()
    for entry in merged:
        if seen & entry.identifiers:
            raise _HistoryRejected(_HistoryIssue.STREAM_CONFLICT)
        seen.update(entry.identifiers)
        if entry.item["type"] in _TOOL_ITEMS and (
            not entry.item.get("call_id") or entry.payload is None
        ):
            raise _HistoryRejected(_HistoryIssue.STREAM_MISSING)
    return tuple(merged)


@dataclass(repr=False)
class _Replay:
    identifiers: dict[str, _AttestedItem]
    results: dict[str, str]
    projected_items: int = 0
    tool_results: int = 0


class _History:
    """Completed provider turns and established aliases within one compaction epoch."""

    def __init__(self) -> None:
        self.turns: list[tuple[_AttestedItem, ...]] = []
        self.identifiers: dict[str, _AttestedItem] = {}
        self.results: dict[str, str] = {}

    def next_identifiers(
        self, turn: tuple[_AttestedItem, ...]
    ) -> dict[str, _AttestedItem]:
        identifiers = self.identifiers.copy()
        for entry in turn:
            for identifier in entry.identifiers:
                if identifier in identifiers:
                    raise _HistoryRejected(_HistoryIssue.STREAM_CONFLICT)
                identifiers[identifier] = entry
        return identifiers

    def replay(
        self, sources: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], _Replay]:
        replay = _Replay(self.identifiers.copy(), self.results.copy())
        items: list[dict[str, Any]] = []

        def take_outputs(
            position: int,
            pending: dict[str, _AttestedItem],
            outputs: list[dict[str, Any]],
        ) -> int:
            while (
                position < len(sources) and sources[position]["type"] in _OUTPUT_TO_CALL
            ):
                outputs.append(_bind_result(sources[position], pending, replay))
                position += 1
            return position

        position = 0
        for turn in self.turns:
            tool_signatures = Counter(
                (entry.item["type"], entry.item["name"], entry.payload)
                for entry in turn
                if entry.item["type"] in _TOOL_ITEMS
            )
            pending: dict[str, _AttestedItem] = {}
            outputs: list[dict[str, Any]] = []
            anchored = False
            needs_anchor = False

            for entry in turn:
                position = take_outputs(position, pending, outputs)
                kind = entry.item["type"]
                source = sources[position] if position < len(sources) else None
                if kind == "reasoning" and (source is None or source["type"] != kind):
                    # The client may drop its reasoning projection. Recover it
                    # only in the presence of another proven item in this turn.
                    needs_anchor = True
                    replay.projected_items += 1
                    continue
                if source is None:
                    raise _HistoryRejected(_HistoryIssue.MISSING)
                if source["type"] != kind:
                    raise _HistoryRejected(_HistoryIssue.ORDER)
                indistinguishable = (
                    kind in _TOOL_ITEMS
                    and tool_signatures[(kind, entry.item["name"], entry.payload)] > 1
                )
                matched = _bind_item(
                    source, entry, replay, indistinguishable=indistinguishable
                )
                anchored |= matched
                needs_anchor |= not matched
                if kind in _TOOL_ITEMS:
                    local_id = (
                        source.get("call_id")
                        or source.get("id")
                        or entry.item["call_id"]
                    )
                    if local_id in pending:
                        raise _HistoryRejected(_HistoryIssue.IDENTIFIER)
                    pending[local_id] = entry
                position += 1
            position = take_outputs(position, pending, outputs)
            if pending or (needs_anchor and not anchored):
                raise _HistoryRejected(_HistoryIssue.MISSING)
            items.extend(entry.item for entry in turn)
            items.extend(outputs)
        if position != len(sources):
            raise _HistoryRejected(
                _HistoryIssue.MISSING if not self.turns else _HistoryIssue.ORDER
            )
        return items, replay


def _bind_item(
    source: dict[str, Any],
    entry: _AttestedItem,
    replay: _Replay,
    *,
    indistinguishable: bool,
) -> bool:
    aliases = _identifiers(source)
    if any(replay.identifiers.get(alias, entry) is not entry for alias in aliases):
        raise _HistoryRejected(_HistoryIssue.IDENTIFIER)
    known = any(alias in replay.identifiers for alias in aliases)
    kind = source["type"]
    observed = _payload(source)
    proven = True
    if kind == "reasoning":
        if (
            observed
            and observed != entry.payload
            or any(
                source.get(key) and source[key] != entry.item.get(key)
                for key in ("summary", "encrypted_content")
            )
        ):
            raise _HistoryRejected(_HistoryIssue.CONTENT)
        proven = (
            known
            or any(text.strip() for text in (observed or ()))
            or _matching_reasoning_fields(source, entry.item)
        )
    elif kind in _TOOL_ITEMS:
        if source["name"] != entry.item["name"] or (
            observed is not None and observed != entry.payload
        ):
            raise _HistoryRejected(_HistoryIssue.CONTENT)
        if observed is None and not known:
            raise _HistoryRejected(_HistoryIssue.MISSING)
        if indistinguishable and not known:
            raise _HistoryRejected(_HistoryIssue.IDENTIFIER)
    else:
        if observed != entry.payload:
            raise _HistoryRejected(_HistoryIssue.CONTENT)
        proven = known or bool(observed)

    if not aliases or aliases - entry.identifiers or observed != entry.payload:
        replay.projected_items += 1
    replay.identifiers.update({alias: entry for alias in aliases})
    return proven


def _bind_result(
    source: dict[str, Any], pending: dict[str, _AttestedItem], replay: _Replay
) -> dict[str, Any]:
    alias = source.get("call_id")
    if not isinstance(alias, str) or not alias or alias not in pending:
        raise _HistoryRejected(_HistoryIssue.PAIR)
    entry = pending.pop(alias)
    if _OUTPUT_TO_CALL[source["type"]] != entry.item["type"]:
        raise _HistoryRejected(_HistoryIssue.PAIR)
    data = source.get("output")
    if not isinstance(data, str):
        _text_parts(data, "input_text", "output_text")
    digest = checksum(json.dumps(data, sort_keys=True).encode())
    canonical_id = entry.item["call_id"]
    if replay.results.setdefault(canonical_id, digest) != digest:
        raise _HistoryRejected(_HistoryIssue.CONTENT)
    replay.tool_results += 1
    return {"type": source["type"], "call_id": canonical_id, "output": data}


@dataclass(frozen=True, repr=False)
class _PreparedRequest:
    body: bytes
    kind: RequestKind
    replay: _Replay


def prepare_request(
    raw: bytes,
    prompt: str,
    first: bool,
    *,
    history: _History | None = None,
    compaction: _Compaction | None = None,
) -> bytes:
    return _prepare_request(raw, prompt, first, history or _History(), compaction).body


def _prepare_request(
    raw: bytes,
    prompt: str,
    first: bool,
    history: _History,
    compaction: _Compaction | None,
) -> _PreparedRequest:
    try:
        data = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise _RequestRejected(_RequestReason.JSON) from None
    if not isinstance(data, dict) or not isinstance(inputs := data.get("input"), list):
        raise _RequestRejected(_RequestReason.INPUT)
    preferences = data.get("reasoning")
    if (
        data.get("model") != MODEL
        or not isinstance(preferences, dict)
        or preferences.get("effort") != EFFORT
        or data.get("stream") is not True
        or data.get("store") is not False
        or any(
            key in data
            for key in ("previous_response_id", "conversation", "background")
        )
        or data.get("tool_choice", "auto") != "auto"
    ):
        raise _RequestRejected(_RequestReason.SESSION)
    offered = data.get("tools", [])
    if not isinstance(offered, list) or any(not isinstance(t, dict) for t in offered):
        raise _RequestRejected(_RequestReason.TOOLS)
    tools = [
        t
        for t in offered
        if (t.get("type"), t.get("name")) != ("namespace", "message_user")
    ]
    if any(
        t.get("type") not in ("function", "custom") or t.get("name") not in TOOLS
        for t in tools
    ):
        raise _RequestRejected(_RequestReason.TOOLS)
    if any(not isinstance(item, dict) for item in inputs):
        raise _RequestRejected(_RequestReason.INPUT)

    request_kind: RequestKind = "solve"
    instruction = None
    recap_indices: list[int] = []
    try:
        if data.get("tools") == [] and not first and inputs:
            text = _single_text(inputs[-1], "user", "input_text")
            if text is not None and checksum(text.encode()) == _COMPACT_INSTRUCTION_SHA:
                request_kind = "compact"
                instruction = text
        if request_kind == "solve" and sorted(t["name"] for t in tools) != list(TOOLS):
            raise _RequestRejected(_RequestReason.TOOLS)
        client_inputs = inputs[:-1] if instruction is not None else inputs
        if compaction is not None and not first:
            recap_indices = [
                i
                for i, item in enumerate(client_inputs)
                if _is_summary(item, compaction.summary)
            ]
        if len(recap_indices) != int(compaction is not None):
            raise _RequestRejected(_RequestReason.PROMPT)
        authorized = exact_first_prompt(
            {
                "input": [
                    item
                    for i, item in enumerate(client_inputs)
                    if i not in recap_indices
                ]
            },
            prompt,
        )
    except (AttributeError, KeyError, TypeError, UnicodeError):
        raise _RequestRejected(_RequestReason.INPUT) from None

    if not authorized:
        raise _RequestRejected(_RequestReason.PROMPT)
    if recap_indices and not any(
        _single_text(item, "user", "input_text") == prompt
        for item in client_inputs[: recap_indices[0]]
    ):
        raise _RequestRejected(_RequestReason.PROMPT)

    items: list[dict[str, Any]] = []
    client_history: list[dict[str, Any]] = []
    continuation_item = None
    for index, source in enumerate(inputs):
        kind = source.get("type")
        try:
            invalid = (
                not isinstance(kind, str)
                or kind not in _TEXT_ITEMS
                or _contains_unapproved_data(source)
            )
        except (TypeError, RecursionError):
            raise _RequestRejected(_RequestReason.INPUT) from None
        if invalid:
            raise _RequestRejected(_RequestReason.INPUT)
        if instruction is not None and index == len(inputs) - 1:
            break
        if compaction is not None and index in recap_indices:
            if client_history:
                raise _HistoryRejected(_HistoryIssue.ORDER)
            items.extend(compaction.output)
            # Responses is stateless. Resume from the upstream output with a
            # user turn before any subsequent tool call history.
            continuation = _CONTINUE_TASK
            if continuation == prompt:
                continuation += " Follow the original scope."
            continuation_item = {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": continuation}],
            }
            items.append(continuation_item)
            continue
        if kind == "message" and source.get("role") in ("user", "developer", "system"):
            if client_history or continuation_item is not None:
                raise _HistoryRejected(_HistoryIssue.ORDER)
            items.append(source)
        else:
            client_history.append(source)
    if first and client_history:
        raise _HistoryRejected(_HistoryIssue.MISSING)
    restored, replay = history.replay(client_history)
    items.extend(restored)
    if instruction is not None:
        items.append(inputs[-1])
    if (
        continuation_item is not None
        and request_kind == "solve"
        and items[-1] is not continuation_item
        and items[-1]["type"] not in _OUTPUT_TO_CALL
    ):
        raise _HistoryRejected(_HistoryIssue.ORDER)
    outgoing = {
        "model": MODEL,
        "reasoning": {"effort": EFFORT},
        "stream": True,
        "max_output_tokens": OUTPUT_LIMIT,
        "store": False,
        "tools": tools,
        "input": items,
    }
    if request_kind == "solve":
        outgoing["tool_choice"] = "auto"
    if isinstance(data.get("instructions"), str):
        outgoing["instructions"] = data["instructions"]
    try:
        encoded = json.dumps(
            outgoing, separators=(",", ":"), ensure_ascii=False
        ).encode()
    except (UnicodeError, RecursionError):
        raise _RequestRejected(_RequestReason.INPUT) from None
    if len(encoded) > MAX_BODY:
        raise _RequestRejected(_RequestReason.TRANSLATED_SIZE)
    return _PreparedRequest(encoded, request_kind, replay)


class _Relay(UnixStreamServer):
    def __init__(
        self,
        socket: Path,
        output: Path,
        ledger: Ledger,
        client: OfficialResponses,
        slot: str,
        phase: str,
        prompt: str,
        deadline: float,
        cancelled: Callable[[], bool],
        request_limit: int,
        attest_history: bool,
    ) -> None:
        self.output = output
        self.ledger = ledger
        self.client = client
        self.slot = slot
        self.phase = phase
        self.prompt = prompt
        self.deadline = deadline
        self.cancelled = cancelled
        self.request_limit = request_limit
        self.attest_history = attest_history
        self.provider_denied = False
        self.provider_stream_failed = False
        self.count = 0
        self.bytes = 0
        # Scoped to one isolated conversation. Never persisted.
        self.history = _History()
        self.compaction: _Compaction | None = None
        super().__init__(str(socket), _Handler)

    def append(self, **entry: object) -> None:
        with (self.output / "gateway.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps({"unix_ns": time.time_ns(), **entry}, sort_keys=True) + "\n"
            )
            handle.flush()

    def verify_item(self, item: dict[str, Any], request_kind: RequestKind) -> None:
        kind = item.get("type")
        if (
            kind not in _PROVIDER_ITEMS
            or _contains_unapproved_data(item)
            or (kind == "message" and item.get("role") != "assistant")
            or (request_kind == "compact" and kind not in ("message", "reasoning"))
            or (
                kind in _TOOL_ITEMS
                and (
                    item.get("name") not in TOOLS
                    or item.get("namespace") not in (None, "")
                )
            )
        ):
            raise ValueError(
                "provider returned a tool outside the allowed local surface"
            )

    def handle_error(self, request: object, client_address: object) -> None:
        with suppress(OSError):
            self.append(event="local_rejection", reason="gateway_handler_failure")


def _require_running(relay: _Relay) -> None:
    if relay.cancelled():
        raise _RequestRejected(_RequestReason.STOPPING)
    if time.monotonic() >= relay.deadline:
        raise _RequestRejected(_RequestReason.DEADLINE)


class _Handler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(160)

    def log_message(self, format: str, *args: object) -> None:
        pass

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        with suppress(BrokenPipeError, ConnectionResetError):
            super().send_error(code, message, explain)

    def _reject(
        self, relay: _Relay, reason: _RequestReason, issue: _HistoryIssue | None = None
    ) -> None:
        detail = (
            {
                "history_issue": issue.value,
                "history_counts": {
                    "turns": len(relay.history.turns),
                    "items": sum(len(turn) for turn in relay.history.turns),
                },
            }
            if issue is not None
            else {}
        )
        relay.append(event="local_rejection", reason=reason.value, **detail)
        if reason is _RequestReason.STOPPING:
            self.send_error(409, "Isolated run is stopping")
        elif reason in (_RequestReason.DENIED, _RequestReason.REQUEST_LIMIT):
            self.send_error(402, "No further provider request is authorized")
        else:
            self.send_error(400, "Flash request did not match the frozen contract")

    def do_POST(self) -> None:
        relay = cast(_Relay, self.server)
        if self.path != "/v1/responses":
            self.send_error(404, "Flash exposes only the Responses route")
            relay.append(event="local_rejection", reason="route")
            return
        try:
            _require_running(relay)
            if relay.provider_denied:
                raise _RequestRejected(_RequestReason.DENIED)
            if relay.provider_stream_failed:
                raise _RequestRejected(_RequestReason.PROVIDER_STREAM)
            if relay.count >= relay.request_limit:
                raise _RequestRejected(_RequestReason.REQUEST_LIMIT)
            try:
                size = int(self.headers.get("Content-Length", ""))
            except (TypeError, ValueError):
                raise _RequestRejected(_RequestReason.SIZE) from None
            if not 0 < size <= MAX_BODY:
                raise _RequestRejected(_RequestReason.SIZE)
            try:
                raw = self.rfile.read(size)
            except OSError:
                raise _RequestRejected(_RequestReason.BODY_READ) from None
            if len(raw) != size:
                raise _RequestRejected(_RequestReason.BODY_READ)
            prepared = _prepare_request(
                raw,
                relay.prompt,
                relay.count == 0,
                relay.history,
                relay.compaction,
            )
            body, request_kind = prepared.body, prepared.kind
            if relay.bytes + len(body) > MAX_TOTAL_BODY:
                raise _RequestRejected(_RequestReason.TRIAL_BYTES)
        except _RequestRejected as error:
            issue = error.issue if isinstance(error, _HistoryRejected) else None
            self._reject(relay, error.reason, issue)
            return
        with ExitStack() as connection_lifetime:
            try:
                connection = connection_lifetime.enter_context(
                    relay.client.connection(relay.deadline)
                )
            except OSError as error:
                relay.append(
                    event="local_rejection",
                    reason="official_tls_preconnect",
                    error=type(error).__name__,
                )
                self.send_error(502, "Official DeepSeek TLS preconnect failed")
                return
            try:
                _require_running(relay)
                digest = checksum(body)
                record, ordinal = relay.ledger.reserve(
                    relay.slot,
                    relay.phase,
                    digest,
                    request_kind=request_kind,
                    require_running=lambda: _require_running(relay),
                )
            except _RequestRejected as error:
                self._reject(relay, error.reason)
                return
            except BudgetExhausted:
                self._reject(relay, _RequestReason.REQUEST_LIMIT)
                return
            self._send(
                connection,
                record,
                body,
                relay,
                ordinal,
                request_kind,
                digest,
                replay=prepared.replay,
            )

    def _send(
        self,
        connection: _DispatchConnection,
        reservation: int,
        body: bytes,
        relay: _Relay,
        ordinal: int,
        request_kind: RequestKind,
        digest: str,
        *,
        replay: _Replay | None = None,
    ) -> None:
        http_status: int | None = None
        actual_model = None
        usage = None
        outcome = "incomplete_stream"
        started = False
        sent_at = None
        delivered_summary_sha = None
        delivered = False
        response_id: str | None = None
        stream_items: dict[int, dict[str, Any]] = {}
        stream_bytes = 0
        terminal_count: int | None = None
        retained_count = 0
        history_issue: _HistoryIssue | None = None
        recap_sha = (
            checksum(relay.compaction.summary.encode())
            if relay.compaction is not None
            else None
        )
        stages = history_stages(body) if relay.attest_history else None

        def before_send() -> None:
            nonlocal sent_at
            _require_running(relay)
            sent_at = time.time_ns()
            if replay is not None:
                relay.history.identifiers = replay.identifiers
                relay.history.results = replay.results

        try:
            try:
                response_stream = relay.client.send(
                    connection, body, before_send=before_send
                )
            except _RequestRejected as error:
                if sent_at is not None:
                    raise
                relay.ledger.cancel_unsent(reservation)
                relay.append(
                    event="local_cancellation",
                    request=ordinal,
                    reservation=reservation,
                    sha256=digest,
                    prompt_sha256=checksum(relay.prompt.encode()),
                    reason=error.reason.value,
                    **(
                        {"request_kind": request_kind}
                        if request_kind == "compact"
                        else {}
                    ),
                )
                self._reject(relay, error.reason)
                return
            finally:
                if sent_at is not None:
                    relay.count += 1
                    relay.bytes += len(body)
                    relay.append(
                        event="dispatch",
                        unix_ns=sent_at,
                        request=ordinal,
                        reservation=reservation,
                        sha256=digest,
                        prompt_sha256=checksum(relay.prompt.encode()),
                        model=MODEL,
                        effort=EFFORT,
                        max_output_tokens=OUTPUT_LIMIT,
                        tools=list(TOOLS) if request_kind == "solve" else [],
                        request_bytes=len(body),
                        **(
                            {"request_kind": request_kind}
                            if request_kind == "compact"
                            else {}
                        ),
                        **(
                            {"recap_sha256": recap_sha} if recap_sha is not None else {}
                        ),
                        **({"history_stages": stages} if stages is not None else {}),
                        **(
                            {
                                "history_replay": {
                                    "projected_items": replay.projected_items,
                                    "tool_results": replay.tool_results,
                                }
                            }
                            if replay is not None
                            and (replay.projected_items or replay.tool_results)
                            else {}
                        ),
                    )
            if sent_at is None:
                raise RuntimeError("provider transport skipped the send boundary")
            if request_kind == "compact":
                relay.compaction = None
            with response_stream as upstream:
                http_status = upstream.status
                relay.provider_denied |= http_status in PROVIDER_REJECTION
                relay.append(event="http", request=ordinal, status=http_status)
                if http_status != 200:
                    outcome = "provider_http_error"
                    self._error_metadata(relay, upstream, ordinal)
                    started = True
                    self.send_error(
                        http_status, "Official DeepSeek endpoint returned an error"
                    )
                    return
                if not upstream.getheader("Content-Type", "").startswith(
                    "text/event-stream"
                ):
                    raise ValueError(
                        "provider did not return the expected streaming protocol"
                    )
                started = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                while raw_line := upstream.readline(MAX_BODY + 1):
                    done_item: tuple[int, dict[str, Any]] | None = None
                    if len(raw_line) > MAX_BODY:
                        raise ValueError(
                            "provider response event exceeds the frozen byte bound"
                        )
                    line = raw_line.rstrip(b"\r\n").decode()
                    if time.monotonic() >= relay.deadline:
                        raise TimeoutError("isolated run deadline reached")
                    if line and not line.startswith("data:"):
                        continue
                    payload = line.removeprefix("data:").lstrip()
                    if payload and payload != "[DONE]":
                        event = json.loads(payload, object_pairs_hook=_unique_object)
                        event_type = event.get("type")
                        response = event.get("response")
                        if (
                            event_type in ("error", "response.error", "response.failed")
                            or event.get("error") is not None
                            or (
                                isinstance(response, dict)
                                and response.get("error") is not None
                            )
                        ):
                            # Keep native error bodies off the client stream.
                            relay.provider_stream_failed = True
                            relay.append(
                                event="provider_error",
                                request=ordinal,
                                category=_ProviderError.STREAM_ERROR.value,
                            )
                            if event_type != "response.failed":
                                outcome = "provider_stream_error"
                                break
                        if not isinstance(event_type, str) or not event_type.startswith(
                            "response."
                        ):
                            raise ValueError("unrecognized provider event type")
                        if event_type.startswith(
                            ("response.web_search", "response.tool_search")
                        ):
                            raise ValueError("provider observed a disabled tool")
                        if isinstance(event.get("item"), dict):
                            relay.verify_item(event["item"], request_kind)
                        if event_type == "response.output_item.done":
                            index, item = event.get("output_index"), event.get("item")
                            if (
                                type(index) is not int
                                or index < 0
                                or not isinstance(item, dict)
                            ):
                                raise _HistoryRejected(_HistoryIssue.STREAM_MISSING)
                            if index in stream_items:
                                raise _HistoryRejected(_HistoryIssue.STREAM_CONFLICT)
                            stream_bytes += len(raw_line)
                            if stream_bytes > MAX_BODY:
                                raise _HistoryRejected(_HistoryIssue.STREAM_MISSING)
                            done_item = index, item
                        if isinstance(response, dict):
                            observed_id = response.get("id")
                            if observed_id is not None:
                                if not isinstance(observed_id, str) or not observed_id:
                                    raise _HistoryRejected(_HistoryIssue.STREAM_MISSING)
                                if (
                                    response_id is not None
                                    and observed_id != response_id
                                ):
                                    raise _HistoryRejected(
                                        _HistoryIssue.STREAM_CONFLICT
                                    )
                                response_id = observed_id
                            observed = response.get("model")
                            if observed is not None and observed != MODEL:
                                raise ValueError("provider returned a different model")
                            actual_model = observed or actual_model
                        if event_type in _TERMINAL:
                            if (
                                not isinstance(response, dict)
                                or response.get("model") != MODEL
                                or response.get("reasoning", {}).get("effort") != EFFORT
                                or response.get("max_output_tokens") != OUTPUT_LIMIT
                            ):
                                raise ValueError(
                                    "provider did not attest the frozen model and output limit"
                                )
                            outcome = event_type
                            try:
                                usage = Usage.from_terminal(response.get("usage"))
                            except (TypeError, ValueError):
                                usage = None
                            if outcome == "response.failed":
                                break
                            summary = None
                            items = response.get("output", [])
                            if not isinstance(items, list) or any(
                                not isinstance(x, dict) for x in items
                            ):
                                raise _HistoryRejected(_HistoryIssue.STREAM_MISSING)
                            terminal_count = len(items)
                            for item in items:
                                relay.verify_item(item, request_kind)
                            attested: tuple[_AttestedItem, ...] = ()
                            if outcome == "response.completed":
                                attested = _attest_items(stream_items, items)
                            if (
                                request_kind == "compact"
                                and outcome == "response.completed"
                            ):
                                messages = [
                                    entry.item
                                    for entry in attested
                                    if entry.item["type"] == "message"
                                ]
                                if len(messages) == 1:
                                    summary = _single_text(
                                        messages[0], "assistant", "output_text"
                                    )
                                if (
                                    summary is None
                                    or not summary.strip()
                                    or usage is None
                                ):
                                    outcome = "invalid_compaction_summary"
                                    break
                            identifiers = (
                                relay.history.next_identifiers(attested)
                                if request_kind == "solve" and attested
                                else None
                            )
                            self.wfile.write((line + "\n\n").encode())
                            self.wfile.flush()
                            delivered = outcome == "response.completed"
                            retained_count = len(attested)
                            if summary is not None:
                                relay.compaction = _Compaction(
                                    summary, tuple(entry.item for entry in attested)
                                )
                                relay.history = _History()
                                delivered_summary_sha = checksum(summary.encode())
                            elif identifiers is not None:
                                relay.history.identifiers = identifiers
                                relay.history.turns.append(attested)
                            break
                    self.wfile.write((line + "\n").encode())
                    self.wfile.flush()
                    if done_item is not None:
                        stream_items[done_item[0]] = done_item[1]
        except _HistoryRejected as error:
            history_issue = error.issue
            outcome = "provider_history_rejected"
            if not started:
                self.send_error(502, "Official DeepSeek history could not be verified")
        except (
            http.client.HTTPException,
            OSError,
            TypeError,
            ValueError,
            AttributeError,
            RecursionError,
        ) as error:
            if outcome == "response.completed" and not delivered:
                outcome = "client_delivery_failed"
            elif outcome not in _TERMINAL:
                outcome = type(error).__name__
            if not started:
                self.send_error(502, "Official DeepSeek transport failed")
        finally:
            if http_status == 200 and not delivered:
                relay.provider_stream_failed = True
            if sent_at is not None:
                relay.ledger.finish(
                    reservation, http_status, outcome, usage, actual_model
                )
                relay.append(
                    event="terminal",
                    request=ordinal,
                    outcome=outcome,
                    model=actual_model,
                    metered=usage is not None,
                    **(
                        {
                            "usage": [
                                usage.input,
                                usage.cached,
                                usage.output,
                                usage.cache_verified,
                            ]
                        }
                        if usage is not None
                        else {}
                    ),
                    **(
                        {"summary_sha256": delivered_summary_sha}
                        if delivered_summary_sha is not None
                        else {}
                    ),
                    **(
                        {
                            "history_counts": {
                                "stream_done": len(stream_items),
                                "terminal": terminal_count or 0,
                                "retained": retained_count,
                            }
                        }
                        if terminal_count is not None
                        or stream_items
                        or history_issue is not None
                        else {}
                    ),
                    **(
                        {"history_issue": history_issue.value}
                        if history_issue is not None
                        else {}
                    ),
                )

    @staticmethod
    def _error_metadata(
        relay: _Relay, response: http.client.HTTPResponse, ordinal: int
    ) -> None:
        try:
            error = json.loads(response.read(65536)).get("error")
        except (
            ValueError,
            TypeError,
            AttributeError,
            RecursionError,
            OSError,
            http.client.HTTPException,
        ):
            error = None
        relay.append(
            event="provider_error",
            request=ordinal,
            category=_provider_error(response.status, error).value,
        )


@contextmanager
def flash_gateway(
    socket: Path,
    output: Path,
    ledger: Ledger,
    client: OfficialResponses,
    slot: str,
    phase: str,
    prompt: str,
    deadline: float,
    *,
    cancelled: Callable[[], bool] = lambda: False,
    request_limit: int = REQUEST_LIMIT,
    attest_history: bool = False,
) -> Iterator[None]:
    with _Relay(
        socket,
        output,
        ledger,
        client,
        slot,
        phase,
        prompt,
        deadline,
        cancelled,
        request_limit,
        attest_history,
    ) as relay:
        socket.chmod(0o600)
        thread = Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            relay.shutdown()
            thread.join()
            socket.unlink(missing_ok=True)
