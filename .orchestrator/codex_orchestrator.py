#!/usr/bin/env python3
"""
Codex Multi-Thread Orchestrator & Local Session Log Watcher.

Subcommands:
  status   - Show current session file and last completed turn for all configured threads.
  sync     - Snapshot current turn cursors for all threads into state.json.
  dispatch - Queue a task to a Codex thread via `codex queue --resume` and record cursor.
  wait     - Wait for a new `task_complete` (or `turn_aborted`) event on one/all threads,
             capture `last_agent_message` + produced .md report(s), save bundle to inbox/,
             print summary, and exit (triggers Antigravity background task wakeup).
  watch    - Continuously monitor all threads and capture every completion event.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "config.json"


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_state(state_path: Path) -> Dict[str, Any]:
    if not state_path.exists():
        return {"threads": {}, "tasks": {}}
    with state_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state_path: Path, state: Dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    tmp_path.replace(state_path)


def find_session_file(sessions_dir: str, thread_id: str) -> Optional[Path]:
    pattern = os.path.join(sessions_dir, "**", f"*{thread_id}*.jsonl")
    matches = glob.glob(pattern, recursive=True)
    if not matches:
        return None
    matches.sort(key=lambda p: os.path.getmtime(p))
    return Path(matches[-1])


def scan_completion_events(session_file: Path, start_line: int = 0) -> Tuple[List[Dict[str, Any]], int]:
    """Read session JSONL from `start_line` and return (completion_events, total_lines)."""
    events: List[Dict[str, Any]] = []
    total_lines = 0
    with session_file.open("r", encoding="utf-8", errors="replace") as f:
        for idx, raw_line in enumerate(f):
            total_lines = idx + 1
            if idx < start_line:
                continue
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                # Line may still be in-flight being written; stop before advancing past it.
                total_lines = idx
                break
            if obj.get("type") != "event_msg":
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            ptype = payload.get("type")
            if ptype in ("task_complete", "turn_aborted"):
                events.append(
                    {
                        "line_index": idx,
                        "event_type": ptype,
                        "timestamp": obj.get("timestamp"),
                        "turn_id": payload.get("turn_id"),
                        "root_turn_id": payload.get("root_turn_id"),
                        "started_at": payload.get("started_at"),
                        "completed_at": payload.get("completed_at"),
                        "last_agent_message": payload.get("last_agent_message", ""),
                        "reason": payload.get("reason"),
                    }
                )
    return events, total_lines


def extract_md_paths(text: str, workspace: Path, expected_report: Optional[str]) -> List[Path]:
    found: List[Path] = []
    seen = set()

    def add_candidate(raw: str) -> None:
        raw = raw.strip().strip("`\"'()[]<>.,;:")
        if not raw.endswith(".md"):
            return
        p = Path(raw)
        if not p.is_absolute():
            p = (workspace / p).resolve()
        if p.exists() and p.is_file() and str(p) not in seen:
            seen.add(str(p))
            found.append(p)

    if expected_report:
        add_candidate(expected_report)

    # Match absolute or workspace-relative .md file paths in the reply
    for match in re.findall(r"(?:/[^\s`\"'()<>]+?\.md|[A-Za-z0-9_.\-/]+?\.md)", text or ""):
        add_candidate(match)

    return found


def write_inbox_bundle(
    cfg: Dict[str, Any],
    role: str,
    thread_id: str,
    task_id: str,
    event: Dict[str, Any],
    expected_report: Optional[str],
) -> Tuple[Path, Path, Dict[str, Any]]:
    workspace = Path(cfg["workspace"])
    inbox_dir = Path(cfg["inbox_dir"])
    inbox_dir.mkdir(parents=True, exist_ok=True)

    md_files = extract_md_paths(event.get("last_agent_message", ""), workspace, expected_report)
    reports_data: List[Dict[str, Any]] = []
    for p in md_files:
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            content = f"<failed to read {p}: {exc}>"
        reports_data.append(
            {
                "path": str(p),
                "size_bytes": len(content.encode("utf-8")),
                "content": content,
            }
        )

    bundle = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "task_id": task_id,
        "role": role,
        "thread_id": thread_id,
        "event_type": event["event_type"],
        "turn_id": event.get("turn_id"),
        "started_at": event.get("started_at"),
        "completed_at": event.get("completed_at"),
        "last_agent_message": event.get("last_agent_message", ""),
        "expected_report": expected_report,
        "expected_report_found": bool(
            expected_report and any(Path(r["path"]).resolve() == Path(expected_report).resolve() for r in reports_data)
        ),
        "captured_reports": [{"path": r["path"], "size_bytes": r["size_bytes"]} for r in reports_data],
    }

    safe_task_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", task_id)
    json_path = inbox_dir / f"{safe_task_id}.json"
    md_path = inbox_dir / f"{safe_task_id}.md"

    with json_path.open("w", encoding="utf-8") as f:
        json.dump(bundle, f, ensure_ascii=False, indent=2)

    md_lines = [
        f"# Captured Codex Result: `{task_id}`",
        "",
        f"- **Role**: `{role}` (`{thread_id}`)",
        f"- **Event**: `{event['event_type']}`",
        f"- **Turn ID**: `{event.get('turn_id')}`",
        f"- **Captured At**: `{bundle['captured_at']}`",
        f"- **Expected Report**: `{expected_report or 'N/A'}` (found: `{bundle['expected_report_found']}`)",
        "",
        "## Last Agent Message",
        "",
        event.get("last_agent_message", "").strip() or "_(empty)_",
        "",
    ]
    for r in reports_data:
        md_lines.extend(
            [
                f"## Captured Report: `{r['path']}`",
                "",
                r["content"].strip(),
                "",
            ]
        )

    md_path.write_text("\n".join(md_lines), encoding="utf-8")

    # Append to global events.jsonl
    events_file = Path(cfg["events_file"])
    events_file.parent.mkdir(parents=True, exist_ok=True)
    with events_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(bundle, ensure_ascii=False) + "\n")

    return json_path, md_path, bundle


def resolve_codex_bin(cfg: Dict[str, Any]) -> str:
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    cfg_bin = cfg.get("codex_bin")
    if cfg_bin and os.path.isfile(cfg_bin):
        return cfg_bin
    which_bin = shutil.which("codex")
    if which_bin:
        return which_bin
    raise FileNotFoundError(f"codex binary not found (checked CODEX_BIN, {cfg_bin}, PATH)")


def cmd_status(cfg: Dict[str, Any], _args: argparse.Namespace) -> int:
    state = load_state(Path(cfg["state_file"]))
    print(f"Workspace: {cfg['workspace']}")
    print(f"Codex bin: {cfg.get('codex_bin')} (exists={os.path.isfile(cfg.get('codex_bin', ''))})")
    print()
    for role, info in cfg["threads"].items():
        tid = info["id"]
        sfile = find_session_file(cfg["codex_sessions_dir"], tid)
        st = state.get("threads", {}).get(role, {})
        if not sfile:
            print(f"[{role}] {tid} -> session file NOT FOUND")
            continue
        events, total_lines = scan_completion_events(sfile, 0)
        last_ev = events[-1] if events else None
        preview = ""
        if last_ev:
            msg = (last_ev.get("last_agent_message") or "").replace("\n", " ")
            preview = msg[:120] + ("..." if len(msg) > 120 else "")
        print(f"[{role}] {info['role']} ({tid})")
        print(f"  session_file : {sfile}")
        print(f"  total_lines  : {total_lines} (saved cursor: {st.get('line_count', 'unset')})")
        print(f"  last_turn_id : {last_ev.get('turn_id') if last_ev else 'none'} (saved: {st.get('last_turn_id', 'unset')})")
        print(f"  last_preview : {preview}")
    return 0


def cmd_sync(cfg: Dict[str, Any], _args: argparse.Namespace) -> int:
    state_path = Path(cfg["state_file"])
    state = load_state(state_path)
    state.setdefault("threads", {})
    for role, info in cfg["threads"].items():
        tid = info["id"]
        sfile = find_session_file(cfg["codex_sessions_dir"], tid)
        if not sfile:
            print(f"[sync] WARNING: session file not found for {role} ({tid})", file=sys.stderr)
            continue
        events, total_lines = scan_completion_events(sfile, 0)
        last_ev = events[-1] if events else None
        state["threads"][role] = {
            "thread_id": tid,
            "session_file": str(sfile),
            "line_count": total_lines,
            "last_turn_id": last_ev.get("turn_id") if last_ev else None,
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }
        print(f"[sync] {role}: line_count={total_lines}, last_turn_id={state['threads'][role]['last_turn_id']}")
    save_state(state_path, state)
    return 0


def cmd_dispatch(cfg: Dict[str, Any], args: argparse.Namespace) -> int:
    role = args.role
    if role not in cfg["threads"]:
        print(f"Unknown role: {role}. Valid: {list(cfg['threads'].keys())}", file=sys.stderr)
        return 2

    tid = cfg["threads"][role]["id"]
    if args.prompt_file:
        prompt_text = Path(args.prompt_file).read_text(encoding="utf-8")
    elif args.message:
        prompt_text = args.message
    else:
        print("Either --prompt-file or --message is required.", file=sys.stderr)
        return 2

    state_path = Path(cfg["state_file"])
    state = load_state(state_path)
    state.setdefault("threads", {})
    state.setdefault("tasks", {})

    # Snapshot current cursor BEFORE queueing so we only capture completions triggered after this dispatch
    sfile = find_session_file(cfg["codex_sessions_dir"], tid)
    line_count = 0
    last_turn_id = None
    if sfile:
        events, line_count = scan_completion_events(sfile, 0)
        if events:
            last_turn_id = events[-1].get("turn_id")

    state["threads"][role] = {
        "thread_id": tid,
        "session_file": str(sfile) if sfile else None,
        "line_count": line_count,
        "last_turn_id": last_turn_id,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }

    expected_report = str(Path(args.report_path).resolve()) if args.report_path else None
    task_id = args.task_id or f"{role}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"

    codex_bin = resolve_codex_bin(cfg)
    cmd = [
        codex_bin,
        "queue",
        "--thread",
        tid,
        "--resume",
        "-C",
        cfg["workspace"],
        "--message",
        prompt_text,
    ]
    if args.dry_run:
        print("[dry-run] Would execute:", " ".join(cmd[:8]), "--message <...>")
        return 0

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"[dispatch] codex queue failed (rc={proc.returncode}):", file=sys.stderr)
        if proc.stdout:
            print(proc.stdout, file=sys.stderr)
        if proc.stderr:
            print(proc.stderr, file=sys.stderr)
        return proc.returncode

    state["tasks"][task_id] = {
        "task_id": task_id,
        "role": role,
        "thread_id": tid,
        "dispatched_at": datetime.now(timezone.utc).isoformat(),
        "cursor_line": line_count,
        "cursor_turn_id": last_turn_id,
        "expected_report": expected_report,
        "prompt_file": str(Path(args.prompt_file).resolve()) if args.prompt_file else None,
        "status": "dispatched",
    }
    save_state(state_path, state)

    print(
        json.dumps(
            {
                "status": "dispatched",
                "task_id": task_id,
                "role": role,
                "thread_id": tid,
                "cursor_line": line_count,
                "expected_report": expected_report,
                "codex_stdout": proc.stdout.strip(),
                "codex_stderr": proc.stderr.strip(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_wait(cfg: Dict[str, Any], args: argparse.Namespace) -> int:
    state_path = Path(cfg["state_file"])
    state = load_state(state_path)
    poll_interval = float(args.poll_interval or cfg["limits"]["poll_interval_sec"])
    timeout = float(args.timeout or cfg["limits"]["default_wait_timeout_sec"])

    roles_to_watch: List[str]
    expected_report = args.report_path
    task_id = args.task_id

    if args.role == "any":
        roles_to_watch = list(cfg["threads"].keys())
    else:
        if args.role not in cfg["threads"]:
            print(f"Unknown role: {args.role}", file=sys.stderr)
            return 2
        roles_to_watch = [args.role]

    if task_id and task_id in state.get("tasks", {}):
        tinfo = state["tasks"][task_id]
        expected_report = expected_report or tinfo.get("expected_report")
        if args.role == "any":
            roles_to_watch = [tinfo["role"]]

    cursors: Dict[str, Dict[str, Any]] = {}
    for role in roles_to_watch:
        tid = cfg["threads"][role]["id"]
        saved = state.get("threads", {}).get(role, {})
        sfile = find_session_file(cfg["codex_sessions_dir"], tid)
        if saved.get("session_file") and sfile and Path(saved["session_file"]) == sfile:
            start_line = int(saved.get("line_count", 0))
            last_turn_id = saved.get("last_turn_id")
        else:
            start_line = 0
            last_turn_id = saved.get("last_turn_id")
            if sfile and not saved:
                evs, start_line = scan_completion_events(sfile, 0)
                if evs:
                    last_turn_id = evs[-1].get("turn_id")
        cursors[role] = {
            "thread_id": tid,
            "start_line": start_line,
            "last_turn_id": last_turn_id,
        }

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for role, cur in cursors.items():
            sfile = find_session_file(cfg["codex_sessions_dir"], cur["thread_id"])
            if not sfile:
                continue
            events, total_lines = scan_completion_events(sfile, cur["start_line"])
            new_events = [e for e in events if e.get("turn_id") != cur["last_turn_id"]]
            if new_events:
                # Brief grace period so any .md file write finishes flushing
                time.sleep(1.0)
                ev = new_events[-1]
                eff_task_id = task_id or f"{role}-{ev.get('turn_id') or int(time.time())}"

                # Reload state to avoid clobbering concurrent updates
                state = load_state(state_path)
                state.setdefault("threads", {})
                state.setdefault("tasks", {})
                state["threads"][role] = {
                    "thread_id": cur["thread_id"],
                    "session_file": str(sfile),
                    "line_count": total_lines,
                    "last_turn_id": ev.get("turn_id"),
                    "synced_at": datetime.now(timezone.utc).isoformat(),
                }
                json_path, md_path, bundle = write_inbox_bundle(
                    cfg, role, cur["thread_id"], eff_task_id, ev, expected_report
                )
                if eff_task_id in state["tasks"]:
                    state["tasks"][eff_task_id]["status"] = ev["event_type"]
                    state["tasks"][eff_task_id]["result_json"] = str(json_path)
                    state["tasks"][eff_task_id]["result_md"] = str(md_path)
                save_state(state_path, state)

                print(
                    json.dumps(
                        {
                            "status": "completed",
                            "event_type": ev["event_type"],
                            "task_id": eff_task_id,
                            "role": role,
                            "thread_id": cur["thread_id"],
                            "turn_id": ev.get("turn_id"),
                            "result_json": str(json_path),
                            "result_md": str(md_path),
                            "expected_report_found": bundle["expected_report_found"],
                            "captured_reports": bundle["captured_reports"],
                            "last_agent_message": ev.get("last_agent_message", ""),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0 if ev["event_type"] == "task_complete" else 3
        time.sleep(poll_interval)

    print(
        json.dumps(
            {
                "status": "timeout",
                "roles": roles_to_watch,
                "task_id": task_id,
                "timeout_sec": timeout,
            },
            ensure_ascii=False,
            indent=2,
        ),
        file=sys.stderr,
    )
    return 124


def cmd_watch(cfg: Dict[str, Any], args: argparse.Namespace) -> int:
    """Continuous daemon mode: captures every completion event across all 3 threads."""
    state_path = Path(cfg["state_file"])
    poll_interval = float(args.poll_interval or cfg["limits"]["poll_interval_sec"])

    # Sync initial positions if state doesn't exist yet
    if not state_path.exists():
        cmd_sync(cfg, args)

    print(f"[watch] Monitoring {len(cfg['threads'])} Codex threads every {poll_interval}s...", flush=True)
    while True:
        state = load_state(state_path)
        changed = False
        for role, info in cfg["threads"].items():
            tid = info["id"]
            sfile = find_session_file(cfg["codex_sessions_dir"], tid)
            if not sfile:
                continue
            saved = state.get("threads", {}).get(role, {})
            start_line = int(saved.get("line_count", 0)) if saved.get("session_file") == str(sfile) else 0
            last_turn_id = saved.get("last_turn_id")
            events, total_lines = scan_completion_events(sfile, start_line)
            new_events = [e for e in events if e.get("turn_id") != last_turn_id]
            if new_events:
                time.sleep(1.0)
                for ev in new_events:
                    # Match most recent dispatched task for this role if any
                    matched_task_id = None
                    expected_report = None
                    for tk, tv in reversed(list(state.get("tasks", {}).items())):
                        if tv.get("role") == role and tv.get("status") == "dispatched":
                            matched_task_id = tk
                            expected_report = tv.get("expected_report")
                            break
                    eff_task_id = matched_task_id or f"{role}-{ev.get('turn_id') or int(time.time())}"
                    json_path, md_path, bundle = write_inbox_bundle(
                        cfg, role, tid, eff_task_id, ev, expected_report
                    )
                    if matched_task_id:
                        state["tasks"][matched_task_id]["status"] = ev["event_type"]
                        state["tasks"][matched_task_id]["result_json"] = str(json_path)
                        state["tasks"][matched_task_id]["result_md"] = str(md_path)
                    print(
                        f"[watch] CAPTURED role={role} task_id={eff_task_id} event={ev['event_type']} "
                        f"reports={len(bundle['captured_reports'])} -> {md_path}",
                        flush=True,
                    )
                state.setdefault("threads", {})[role] = {
                    "thread_id": tid,
                    "session_file": str(sfile),
                    "line_count": total_lines,
                    "last_turn_id": new_events[-1].get("turn_id"),
                    "synced_at": datetime.now(timezone.utc).isoformat(),
                }
                changed = True
        if changed:
            save_state(state_path, state)
        time.sleep(poll_interval)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Codex multi-thread orchestrator & log watcher")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show status of all Codex threads")
    sub.add_parser("sync", help="Snapshot current thread cursors into state.json")

    p_disp = sub.add_parser("dispatch", help="Queue a task to a Codex thread")
    p_disp.add_argument("--role", required=True, choices=["worker", "review", "advisor"])
    p_disp.add_argument("--task-id", help="Logical task identifier")
    p_disp.add_argument("--prompt-file", help="Path to markdown/text prompt file")
    p_disp.add_argument("--message", help="Inline prompt message")
    p_disp.add_argument("--report-path", help="Expected .md report path the thread should write")
    p_disp.add_argument("--dry-run", action="store_true")

    p_wait = sub.add_parser("wait", help="Wait for completion signal and capture output + .md reports")
    p_wait.add_argument("--role", default="any", choices=["worker", "review", "advisor", "any"])
    p_wait.add_argument("--task-id", help="Logical task identifier")
    p_wait.add_argument("--report-path", help="Expected .md report path")
    p_wait.add_argument("--timeout", type=float, help="Timeout in seconds")
    p_wait.add_argument("--poll-interval", type=float, help="Polling interval in seconds")

    p_watch = sub.add_parser("watch", help="Continuously monitor all threads (daemon mode)")
    p_watch.add_argument("--poll-interval", type=float, help="Polling interval in seconds")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    cfg = load_config(args.config)

    if args.command == "status":
        return cmd_status(cfg, args)
    if args.command == "sync":
        return cmd_sync(cfg, args)
    if args.command == "dispatch":
        return cmd_dispatch(cfg, args)
    if args.command == "wait":
        return cmd_wait(cfg, args)
    if args.command == "watch":
        return cmd_watch(cfg, args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
