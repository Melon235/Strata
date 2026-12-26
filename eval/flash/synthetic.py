"""Fixed, unrelated inputs for testing native compaction with real tool history."""

from __future__ import annotations

import hashlib
import json
from typing import Any

COMPACT_THRESHOLD = 112_000
CONTEXT_WINDOW = 131_072
SMOKE_REQUESTS = 8
SMOKE_SECONDS = 240
HISTORY_STEPS = 18
HISTORY_REQUESTS = 22
HISTORY_SECONDS = 480
HISTORY_TOOLCHAINS = {"native": "go1.26.2", "oracle": "go1.19.5"}
_MARKER = "STRATA_FLASH_HISTORY"
_BYTES = 7_000
_SEED = "strata-unrelated-history-v1"

HISTORY_PROGRAM = f"""import hashlib
import sys

stage = int(sys.argv[1])
assert 1 <= stage <= {HISTORY_STEPS}
payload = hashlib.shake_256(f"{_SEED}:{{stage}}".encode()).hexdigest({_BYTES})
print(f"{_MARKER} {{stage}} {{payload}}")
"""

_TASK = (
    "Test an isolated local tool conversation using synthetic logs. Use exec_command "
    "to run python3 history.py 1, then 2, and so on, through "
    f"{HISTORY_STEPS}. Use one separate tool call per stage, with max_output_tokens "
    "10000. Each result is deliberately long. Let the client retain the full output, "
    "without redirecting or trimming it. Advance only after the previous result. "
    "If the client compacts the conversation and returns a summary, respond with a "
    "short completion and stop generating stages. If you reach the last stage, "
    "respond with a short completion. This task needs no code changes or network."
)
_SPECIFICATION = (
    "\n\nComplete synthetic design specification:\n"
    "1. Synthetic log stages use distinct integers in ascending order.\n"
    "2. Each completed stage precedes the next invocation.\n"
    "3. Compaction preserves the instruction to issue a brief completion.\n"
    "4. No external service or source belongs to this exercise.\n"
    "End of the complete synthetic specification."
)
HISTORY_PROMPTS = {
    "native": _TASK.encode(),
    "oracle": (_TASK + _SPECIFICATION).encode(),
}


def history_stages(body: bytes) -> list[int]:
    """Attest complete generated tool outputs without persisting their contents."""
    stages = set()
    available = {str(i) for i in range(1, HISTORY_STEPS + 1)}
    for item in json.loads(body)["input"]:
        output: Any = item.get("output")
        if item["type"] != "function_call_output" or not isinstance(output, str):
            continue
        for line in output.splitlines():
            if not line.startswith(_MARKER + " "):
                continue
            _, stage, payload = (line.split(" ", 2) + [""])[:3]
            if stage not in available:
                continue
            expected = hashlib.shake_256(f"{_SEED}:{stage}".encode()).hexdigest(_BYTES)
            if payload == expected:
                stages.add(int(stage))
    return sorted(stages)
