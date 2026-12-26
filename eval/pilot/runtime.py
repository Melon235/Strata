"""Pin the native client and put its tool sandbox inside an offline root."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from eval.pilot.gateway import local_control_gateway, relay_gateway

CLIENT_VERSION = "codex-cli 0.177.4"
MODEL = "gpt-6.2-sol"
EFFORT = "medium"
WALL_SECONDS = 900
REQUEST_LIMIT = 96
MEMORY_MB = 4096
TASK_LIMIT = 512
CPU_QUOTA = "200%"

ENVIRONMENT = {
    "PATH": "/opt/codex/bin:/opt/go/bin:/usr/local/bin:/usr/bin:/bin",
    "HOME": "/state/home",
    "CODEX_HOME": "/state/codex",
    "XDG_RUNTIME_DIR": "/state/runtime",
    "LANG": "C.UTF-8",
    "TERM": "dumb",
    "GOENV": "off",
    "GOCACHE": "/gocache",
    "GOMODCACHE": "/gomodcache",
    "GOFLAGS": "-mod=vendor -p=2",
    "GOTOOLCHAIN": "local",
    "GOPROXY": "off",
    "GOSUMDB": "off",
    "GOMAXPROCS": "2",
    "CGO_ENABLED": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
}


def client_config() -> str:
    shell_env = {**ENVIRONMENT, "HOME": "/tmp"}
    for name in ("CODEX_HOME", "XDG_RUNTIME_DIR"):
        del shell_env[name]
    env_lines = "\n".join(
        f"{name} = {json.dumps(value)}" for name, value in shell_env.items()
    )
    return f"""model = "{MODEL}"
model_reasoning_effort = "{EFFORT}"
model_provider = "pilot"
model_catalog_json = "/control/catalog.json"
model_context_window = 131072
model_auto_compact_token_limit = 112000
approval_policy = "never"
allow_login_shell = false
default_permissions = "pilot"
project_doc_max_bytes = 0
web_search = "disabled"
check_for_update_on_startup = false

[features]
apps = false
plugins = false
remote_plugin = false
memories = false
multi_agent_v2 = false
hooks = false
goals = false
shell_snapshot = false

[agents]
enabled = false

[memories]
use_memories = false
generate_memories = false

[skills]
include_instructions = false

[skills.bundled]
enabled = false

[model_providers.pilot]
name = "Strata isolated Responses relay"
base_url = "http://127.0.0.1:8765/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
stream_idle_timeout_ms = 160000

[permissions.pilot.filesystem]
":root" = "deny"
":minimal" = "read"
"/usr" = "read"
"/opt/codex" = "read"
"/opt/go" = "read"
"/bin" = "read"
"/lib" = "read"
"/lib64" = "read"
"/etc" = "read"
"/workspace" = "write"
"/workspace/.git" = "read"
"/tmp" = "write"
"/gocache" = "write"
"/gomodcache" = "write"
"/control" = "deny"
"/relay" = "deny"
"/state" = "deny"

[permissions.pilot.network]
enabled = false

[shell_environment_policy]
inherit = "none"
ignore_default_excludes = false

[shell_environment_policy.set]
{env_lines}
"""


def sha_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def write_json(path: Path, value: object) -> None:
    path.write_text(
        json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def catalog_bytes(host_catalog: Path) -> bytes:
    models = json.loads(host_catalog.read_bytes())["models"]
    matches = [record for record in models if record["slug"] == MODEL]
    if len(matches) != 1 or EFFORT not in {
        level["effort"] for level in matches[0]["supported_reasoning_levels"]
    }:
        raise ValueError(
            "authorized client's model catalog lacks the frozen model or effort"
        )
    # Use the client's direct native shell tools with the standard Responses wire format.
    # Do not import or expose Code Mode's separate interpreter or discovery tools.
    record = {
        **matches[0],
        "tool_mode": "direct",
        "use_responses_lite": False,
        "supports_search_tool": False,
        "experimental_supported_tools": [],
    }
    return (json.dumps({"models": [record]}, sort_keys=True) + "\n").encode()


@dataclass(frozen=True)
class Client:
    root: Path

    @property
    def binary(self) -> Path:
        return self.root / "bin/codex"

    @property
    def bubblewrap(self) -> Path:
        return self.root / "codex-resources/bwrap"

    def identity(self) -> dict[str, str]:
        version = subprocess.check_output(
            [str(self.binary), "--version"], text=True
        ).strip()
        if version != CLIENT_VERSION:
            raise ValueError(
                "installed Codex executable does not match the pilot version"
            )
        return {
            "version": version,
            "codex_sha256": sha_file(self.binary),
            "bubblewrap_sha256": sha_file(self.bubblewrap),
        }


def prepare_control(
    control: Path, catalog: bytes, *, config: bytes | None = None
) -> None:
    control.mkdir(mode=0o700)
    (control / "entry.py").write_bytes(
        Path(__file__).with_name("entry.py").read_bytes()
    )
    (control / "config.toml").write_bytes(
        client_config().encode() if config is None else config
    )
    (control / "catalog.json").write_bytes(catalog)


def sandbox_command(
    client: Client,
    rootfs: Path,
    control: Path,
    work: Path,
    cache: Path,
    relay: Path,
    name: str,
    *,
    sandbox_check: bool = False,
) -> list[str]:
    command = [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        f"--unit={name}",
        f"--property=MemoryMax={MEMORY_MB}M",
        "--property=MemorySwapMax=0",
        f"--property=TasksMax={TASK_LIMIT}",
        f"--property=CPUQuota={CPU_QUOTA}",
        str(client.bubblewrap),
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        str(rootfs),
        "/",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        "/state",
        "--ro-bind",
        str(client.root),
        "/opt/codex",
        "--ro-bind",
        str(control),
        "/control",
        "--ro-bind",
        str(relay),
        "/relay",
        "--bind",
        str(work),
        "/workspace",
        "--ro-bind",
        str(work / ".git"),
        "/workspace/.git",
        "--bind",
        str(cache / "build"),
        "/gocache",
        "--bind",
        str(cache / "modules"),
        "/gomodcache",
        "--clearenv",
        "--chdir",
        "/workspace",
    ]
    for setting, value in ENVIRONMENT.items():
        command.extend(("--setenv", setting, value))
    command.extend(("--", "/usr/local/bin/python3", "/control/entry.py"))
    if sandbox_check:
        command.append("sandbox-check")
    return command


def run_client(
    client: Client,
    rootfs: Path,
    control: Path,
    work: Path,
    output: Path,
    auth_file: Path | None,
    prompt: bytes,
    *,
    sandbox_check: bool = False,
    tools: tuple[str, ...] | None = None,
) -> dict[str, int | bool | float]:
    if sandbox_check != (auth_file is None):
        raise ValueError("sandbox checks require the unauthenticated local control")
    cache = output / "solver-cache"
    cache.mkdir(mode=0o700)
    for name in ("build", "modules"):
        (cache / name).mkdir(mode=0o700)
    scope = "strata-pilot-" + uuid4().hex
    started = time.monotonic()
    with TemporaryDirectory(prefix="strata-pilot-relay-", dir="/tmp") as socket_dir:
        relay = Path(socket_dir)
        command = sandbox_command(
            client,
            rootfs,
            control,
            work,
            cache,
            relay,
            scope,
            sandbox_check=sandbox_check,
        )
        (output / "input.md").write_bytes(prompt)
        gateway = (
            local_control_gateway(relay / "gateway.sock", output)
            if auth_file is None
            else relay_gateway(
                relay / "gateway.sock",
                output,
                auth_file,
                MODEL,
                EFFORT,
                prompt.decode(),
                REQUEST_LIMIT,
                tools,
            )
        )
        with (
            gateway,
            (output / "input.md").open("rb") as stdin,
            (output / "client.jsonl").open("wb") as stdout,
            (output / "client.stderr").open("wb") as stderr,
            subprocess.Popen(
                command, stdin=stdin, stdout=stdout, stderr=stderr
            ) as process,
        ):
            timed_out = False
            try:
                process.wait(timeout=30 if sandbox_check else WALL_SECONDS)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                if process.poll() is None:
                    subprocess.run(
                        ["systemctl", "--user", "stop", scope + ".scope"],
                        timeout=15,
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=stderr,
                    )
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=15)
    result = {
        "returncode": process.returncode,
        "timed_out": timed_out,
        "elapsed_sec": round(time.monotonic() - started, 3),
    }
    write_json(output / "process.json", result)
    return result
