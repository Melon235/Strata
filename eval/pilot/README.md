> Internal historical procedure only. For public verification see [offline replay](../../docs/experiments.md).

# P2.2 paired pilot

The pilot runs the native Codex CLI on one frozen worktree per trial. Both arms use
the original task and identical client settings. The Oracle arm also receives the
complete applicable passages from the bank. The separate P2.1 judge runs the full
public package before the hidden contract tests.

The Linux runner needs the approved bank, both pinned local Docker images, the
official Codex 0.177.4 Linux bundle with Bubblewrap, a user systemd session, and
existing authorization for the Codex Responses endpoint. It does not install
dependencies or change the user's Codex settings.

Use a new repository-external directory with mode `0700`. These commands are for
a new pilot, once an experiment is authorized. For replay of an existing pilot,
use the last command with its recorded digest.

```bash
export HF_HUB_OFFLINE=1
PILOT_ROOT=/path/to/private-pilot
FROZEN_BANK=/path/to/private-bank/r1
pilot() {
  .venv/bin/python -m eval.pilot --root "$PILOT_ROOT" --bank "$FROZEN_BANK" "$@"
}
pilot prepare-rootfs
pilot verify-bank
pilot preflight go1.26.2 synthetic-go126
pilot preflight go1.19.5 synthetic-go119
pilot freeze --go119 synthetic-go119 --go126 synthetic-go126
pilot solve "$PROTOCOL_SHA"
pilot score "$PROTOCOL_SHA"
pilot audit "$PROTOCOL_SHA"
```

Use the digest printed by `freeze` for `PROTOCOL_SHA`. It binds the bank and judge
hashes, both preflight witnesses, the client and limits, eight prompt files, and
all 16 slots. The commands retain the raw private attempts and stop the solver
after a client or infrastructure failure. A completed attempt is never submitted
again. The lab's trusted process is the only component that reads the existing
authorization. The read-only Go root has its own network namespace and each
shell has an additional Codex permission profile. Its allowed tools and exact
prompt are enforced before a model request is forwarded.

`audit` checks the protocol, tool and model events, candidate hashes and
individual judge receipts from private data. It recomputes the stop condition
without contacting a model or a test container. Empty and infrastructure
outcomes stay separate from active implementation errors. Keep traces, diffs,
source parents, and judge evidence under the private root.

Scoring calls the P2.1 `judge` command on the private copy of the frozen bank.
The command makes separate Go caches for the public and hidden stages of each
candidate. When replaying a pilot from a later scoring checkout, give
`score` and `audit` the full Git SHA of the frozen solver with
`--solver-revision`. They verify the source digest directly from that commit.
