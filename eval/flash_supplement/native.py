"""Project the pinned native client's tool lifecycle messages out of provider input."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock, Thread
from typing import Any

from eval.flash import runner as legacy_runner
from eval.flash import transport as legacy
from eval.flash.budget import REQUEST_LIMIT, Ledger
from eval.flash.provider import OfficialResponses
from eval.pilot.protocol import checksum
from eval.pilot.runtime import Client

_PREPARE = legacy._prepare_request
_GATEWAY = legacy_runner.flash_gateway
_RUN = legacy_runner.run_native
_OWNER = Lock()
_STATE: ContextVar[NativeProjection | None] = ContextVar(
    "supplement_tool_projection", default=None
)
_SESSION_IDS = r"([1-9][0-9]*(?: [1-9][0-9]*)*)"
_SESSION_NOTICES = tuple(
    (state, re.compile(rf"<command_sessions>{body}</command_sessions>"))
    for state, body in (
        ("running", rf"running {_SESSION_IDS}"),
        ("exited", rf"exited; poll to collect {_SESSION_IDS}"),
        ("mixed", rf"running {_SESSION_IDS} \| exited; poll to collect {_SESSION_IDS}"),
    )
)
_NONE = "<command_sessions>none</command_sessions>"
_RESUME_PERMISSIONS = "bf92004b9d70ce7f951f88b777e97f0d6e98f529099d28fa8de616a6c456c8b5"
# Only the native tool wrapper's leading result envelope can attest a session.
# A command's stdout follows this envelope and cannot supply either state line.
_HEADER = r"\AChunk ID: [a-f0-9]+\nWall time: [0-9]+(?:\.[0-9]+)? seconds\n"
_RUNNING = re.compile(
    _HEADER + r"Process running with session ID ([1-9][0-9]*)(?:\n|\Z)"
)
_EXITED = re.compile(_HEADER + r"Process exited with code -?[0-9]+(?:\n|\Z)")
_OUTPUTS = frozenset(legacy._OUTPUT_TO_CALL)
_ORDER_BRANCH = {
    483: "history_item_order",
    509: "history_tail",
    510: "history_tail",
    705: "summary_position",
    721: "late_prompt_role",
    737: "summary_continuation_order",
}


class _NoticeIssue(ValueError):
    pass


def _notice_text(
    item: dict[str, Any], *, resume: bool
) -> tuple[str, list[dict[str, Any]]]:
    if (
        set(item) != {"type", "role", "id", "content"}
        or not isinstance(item["id"], str)
        or not item["id"]
    ):
        raise _NoticeIssue("notice_envelope")
    parts = item["content"]
    if not isinstance(parts, list) or len(parts) != (2 if resume else 1):
        raise _NoticeIssue("notice_envelope")
    for part in parts:
        if (
            not isinstance(part, dict)
            or set(part) != {"type", "text"}
            or part["type"] != "input_text"
            or not isinstance(part["text"], str)
        ):
            raise _NoticeIssue("notice_envelope")
    if resume:
        try:
            permissions = checksum(parts[1]["text"].encode())
        except UnicodeError:
            raise _NoticeIssue("resume_permissions") from None
        if permissions != _RESUME_PERMISSIONS:
            raise _NoticeIssue("resume_permissions")
    return parts[0]["text"], parts[1:]


def _uses_notice_tag(item: dict[str, Any]) -> bool:
    content = item.get("content")
    return isinstance(content, list) and any(
        isinstance(part, dict)
        and isinstance(text := part.get("text"), str)
        and ("<command_sessions>" in text or "</command_sessions>" in text)
        for part in content
    )


def _session_number(text: str) -> int:
    if len(text) > 10:
        raise _NoticeIssue("session_identifier")
    return int(text)


@dataclass
class _Tools:
    uncollected: set[int]
    calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    results: set[str] = field(default_factory=set)
    burst: bool = False
    ended: bool = False
    unreliable: bool = False

    def observe(self, result: dict[str, Any]) -> None:
        call_id = result.get("call_id")
        if (
            not isinstance(call_id, str)
            or not call_id
            or call_id not in self.calls
            or call_id in self.results
        ):
            self.unreliable = True
            return
        call = self.calls[call_id]
        name = call.get("name")
        if (
            call["type"] != legacy._OUTPUT_TO_CALL[result["type"]]
            or name not in legacy.TOOLS
            or call.get("namespace") not in (None, "")
        ):
            self.unreliable = True
            return
        output = result.get("output")
        # An allowed, paired text result can precede a notice even when it
        # leaves the inventory intact. The frozen replay still checks the pair
        # against the witnessed upstream call and preserves its full result.
        if not isinstance(output, str):
            try:
                legacy._text_parts(output, "input_text", "output_text")
            except legacy._HistoryRejected:
                self.unreliable = True
                return
        self.results.add(call_id)
        self.burst = True
        if (
            name not in ("exec_command", "write_stdin")
            or call["type"] != "function_call"
            or not isinstance(output, str)
        ):
            return
        running = _RUNNING.match(output)
        ended = _EXITED.match(output) is not None
        if running is None and not ended:
            return
        reported = _session_number(running[1]) if running is not None else None
        if name == "exec_command":
            if reported is not None:
                if reported in self.uncollected:
                    self.unreliable = True
                self.uncollected.add(reported)
            return
        try:
            arguments = call["arguments"]
            if isinstance(arguments, str):
                arguments = json.loads(
                    arguments, object_pairs_hook=legacy._unique_object
                )
            requested = arguments["session_id"]
        except (KeyError, TypeError, ValueError, RecursionError):
            self.unreliable = True
            return
        if (
            type(requested) is not int
            or requested not in self.uncollected
            or reported not in {None, requested}
        ):
            self.unreliable = True
        elif ended:
            self.uncollected.remove(requested)
            self.ended = True

    def approve(self, text: str) -> str:
        if not self.burst or self.unreliable:
            raise _NoticeIssue("notice_tool_pairing")
        if text == _NONE:
            if self.uncollected or not self.ended:
                raise _NoticeIssue("notice_session_state")
            return "completed"
        for state, pattern in _SESSION_NOTICES:
            if matched := pattern.fullmatch(text):
                numbers = [
                    _session_number(part)
                    for group in matched.groups()
                    for part in group.split()
                ]
                if (
                    len(numbers) != len(set(numbers))
                    or set(numbers) != self.uncollected
                ):
                    raise _NoticeIssue("notice_session_state")
                # A notification cannot collect any of the sessions it reports.
                return state
        raise _NoticeIssue("notice_template")


def _project(
    items: list[dict[str, Any]],
    baseline: frozenset[int],
    trusted_ids: set[str],
    resumed: bool,
) -> tuple[list[dict[str, Any]], frozenset[int], dict[str, int], bool, bool]:
    tools = _Tools(set(baseline))
    output: list[dict[str, Any]] = []
    counts = {"running": 0, "completed": 0}
    notice_ids: set[str] = set()
    item_ids = trusted_ids.copy()
    seen_history = False
    resume_prefix = False
    previous = ""
    needs_inventory = resumed and bool(baseline)
    if needs_inventory and (
        len(items) < 3
        or items[0].get("type") != "message"
        or items[0].get("role") != "developer"
        or items[2].get("type") != "message"
        or items[2].get("role") != "user"
    ):
        raise _NoticeIssue("resume_notice_position")
    for index, item in enumerate(items):
        kind = item["type"]
        role = item.get("role")
        instruction = kind == "message" and role in ("developer", "system")
        inventory_slot = needs_inventory and index == 1
        if inventory_slot or (instruction and (seen_history or _uses_notice_tag(item))):
            if kind != "message" or role != "developer":
                raise _NoticeIssue("notice_role")
            if not seen_history and not inventory_slot:
                raise _NoticeIssue("resume_notice_position")
            text, retained = _notice_text(item, resume=inventory_slot)
            if item["id"] in item_ids or item["id"] in notice_ids:
                raise _NoticeIssue("notice_identity")
            notice_ids.add(item["id"])
            if not inventory_slot:
                if previous not in _OUTPUTS:
                    raise _NoticeIssue("notice_position")
                state = tools.approve(text)
            else:
                # After compaction this client re-emits the inventory before
                # its user messages. The preceding epoch's verified tools,
                # not the client's new claim, supply the session inventory.
                state = _Tools(set(baseline), burst=True).approve(text)
                output.append(item | {"content": retained})
                resume_prefix = True
            counts[state] = counts.get(state, 0) + 1
        else:
            if needs_inventory and not seen_history and instruction and index > 1:
                raise _NoticeIssue("resume_notice_position")
            output.append(item)
            for key in ("id", "call_id"):
                identifier = item.get(key)
                if isinstance(identifier, str):
                    if identifier in notice_ids:
                        raise _NoticeIssue("notice_identity")
                    item_ids.add(identifier)
            if kind in _OUTPUTS:
                tools.observe(item)
            elif kind in {"function_call", "custom_tool_call"}:
                identifier = item.get("call_id", item.get("id"))
                if isinstance(identifier, str):
                    if identifier in tools.calls:
                        tools.unreliable = True
                    tools.calls[identifier] = item
        if kind not in _OUTPUTS:
            tools.burst = tools.ended = False
        seen_history |= kind != "message" or item.get("role") == "assistant"
        previous = kind
    return (
        output,
        frozenset(tools.uncollected),
        counts,
        not tools.unreliable,
        resume_prefix,
    )


@dataclass
class NativeProjection:
    log: Path
    history: legacy._History | None = None
    baseline: frozenset[int] = frozenset()
    pending_compaction: frozenset[int] | None = None

    def _record(self, **row: object) -> None:
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, sort_keys=True) + "\n")

    def prepare(
        self,
        raw: bytes,
        prompt: str,
        first: bool,
        history: legacy._History,
        compaction: legacy._Compaction | None,
    ) -> legacy._PreparedRequest:
        # Decode with the frozen uniqueness rule before examining any input or
        # reserializing a projection. The raw path owns JSON/structure refusals.
        try:
            request = json.loads(raw, object_pairs_hook=legacy._unique_object)
        except (ValueError, RecursionError):
            return _PREPARE(raw, prompt, first, history, compaction)
        if (
            not isinstance(request, dict)
            or not isinstance(items := request.get("input"), list)
            or any(
                not isinstance(item, dict) or not isinstance(item.get("type"), str)
                for item in items
            )
        ):
            return _PREPARE(raw, prompt, first, history, compaction)
        if history is not self.history:
            if self.history is not None and (
                compaction is None or self.pending_compaction is None
            ):
                self._record(event="refused", branch="unverified_history_transition")
                raise legacy._HistoryRejected(legacy._HistoryIssue.STREAM_CONFLICT)
            self.baseline = self.pending_compaction or frozenset()
            self.history = history
            self.pending_compaction = None

        outgoing = raw
        uncollected = self.baseline
        projected = {"running": 0, "completed": 0}
        reliable = False
        resume_prefix = False
        notice_issue = None
        try:
            cleaned, uncollected, projected, reliable, resume_prefix = _project(
                items, self.baseline, set(history.identifiers), compaction is not None
            )
            if any(projected.values()):
                outgoing = json.dumps(request | {"input": cleaned}).encode()
        except _NoticeIssue as issue:
            # Let the frozen request compiler deliver its original refusal.
            notice_issue = str(issue)
        try:
            prepared = _PREPARE(outgoing, prompt, first, history, compaction)
        except legacy._HistoryRejected as exc:
            branch = exc.issue.value
            if exc.issue is legacy._HistoryIssue.ORDER:
                trace = exc.__traceback__
                while trace is not None and trace.tb_next is not None:
                    trace = trace.tb_next
                if trace is not None:
                    branch = _ORDER_BRANCH.get(trace.tb_lineno, "history_order")
            self._record(event="refused", branch=branch, notice=notice_issue)
            raise
        if notice_issue is not None:
            # A projection conflict may never silently validate as ordinary input.
            self._record(event="refused", branch="notice_conflict", notice=notice_issue)
            raise legacy._HistoryRejected(legacy._HistoryIssue.PAIR)
        if prepared.kind == "compact" and not reliable:
            self._record(event="refused", branch="unverified_compaction_sessions")
            raise legacy._HistoryRejected(legacy._HistoryIssue.PAIR)
        self.pending_compaction = uncollected if prepared.kind == "compact" else None
        if any(projected.values()):
            if resume_prefix:
                projected["resume_prefix"] = 1
            self._record(event="projected", request_kind=prepared.kind, **projected)
        return prepared


def _prepare_selected(
    raw: bytes,
    prompt: str,
    first: bool,
    history: legacy._History,
    compaction: legacy._Compaction | None,
) -> legacy._PreparedRequest:
    adapter = _STATE.get()
    if adapter is None:
        return _PREPARE(raw, prompt, first, history, compaction)
    return adapter.prepare(raw, prompt, first, history, compaction)


@contextmanager
def _gateway_selected(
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
    if _STATE.get() is None:
        with _GATEWAY(
            socket,
            output,
            ledger,
            client,
            slot,
            phase,
            prompt,
            deadline,
            cancelled=cancelled,
            request_limit=request_limit,
            attest_history=attest_history,
        ):
            yield
        return
    # The frozen relay still reads, authorizes, reserves and delivers all HTTP.
    # Only this relay thread inherits the preparation callback's context.
    with legacy._Relay(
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
        thread = Thread(
            target=copy_context().run, args=(relay.serve_forever,), daemon=True
        )
        thread.start()
        try:
            yield
        finally:
            relay.shutdown()
            thread.join()
            socket.unlink(missing_ok=True)


def run_native(
    client: Client,
    rootfs: Path,
    control: Path,
    work: Path,
    output: Path,
    prompt: bytes,
    provider: OfficialResponses,
    ledger: Ledger,
    slot: str,
    phase: str,
    *,
    wall_seconds: float | None = None,
    request_limit: int = REQUEST_LIMIT,
    attest_history: bool = False,
) -> bool:
    if not _OWNER.acquire(blocking=False):
        raise RuntimeError("a supplemental native client is already active")
    token = _STATE.set(NativeProjection(output / "native-projection.jsonl"))
    try:
        if (
            legacy._prepare_request is not _PREPARE
            or legacy_runner.flash_gateway is not _GATEWAY
        ):
            raise RuntimeError(
                "the supplemental launcher requires the frozen gateway hooks"
            )
        legacy._prepare_request = _prepare_selected
        legacy_runner.flash_gateway = _gateway_selected
        try:
            return _RUN(
                client,
                rootfs,
                control,
                work,
                output,
                prompt,
                provider,
                ledger,
                slot,
                phase,
                wall_seconds=wall_seconds,
                request_limit=request_limit,
                attest_history=attest_history,
            )
        finally:
            legacy_runner.flash_gateway = _GATEWAY
            legacy._prepare_request = _PREPARE
    finally:
        _STATE.reset(token)
        _OWNER.release()
