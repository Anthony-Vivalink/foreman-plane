## foreman-plane v0.4.1 — CI and Compatibility Fixes

This patch release rolls out the CI fixes that landed after v0.4.0 so
that the release workflow runs cleanly on the tagged commit. It changes
no public contracts and introduces no breaking behaviour over v0.4.0.

### What changed since v0.4.0

- **Non-root release pin and quarantine** (`release_pin.py`): staged
  release copies were set to read-only (`0444`) before their embedded
  paths were rewritten, which raised `PermissionError` for non-root
  builders. Copies now keep owner write permission until path rewriting
  and digest verification finish, and the read-only release modes are
  restored afterwards. Quarantine likewise grants temporary owner write
  permission on the `0555` release directory so its parent entry can be
  updated on rename, restoring the original mode afterwards.
- **Untrusted stage end-to-end regression test**: overwriting existing
  `0444` loose git objects in the reference repository failed for
  non-root users. The test copy helper now makes an existing destination
  file owner-writable before overwriting it.
- **Full git history in CI**: `actions/checkout@v4` in both `ci.yml` and
  `release.yml` now uses `fetch-depth: 0`, because a shallow clone lacks
  historical blobs and causes `git cat-file` checks to fail.
- **Lease timing flake reduced**: the two-staggered-instances replay test
  no longer races a fixed short sleep against a 4-second lease on loaded
  runners. It now uses a file-gated worker with a 30-second lease and
  explicit start/release gates; no assertions were removed and no tests
  were skipped.
- **Python 3.12 deep-JSON classification**: on Python 3.12 the C JSON
  scanner can report deeply nested unclosed arrays as a plain
  `JSONDecodeError` rather than `RecursionError`, which classified them
  as `syntax`. `Ledger._classify_text` now re-checks pure syntax failures
  with the Python scanner so nesting overflow is classified as
  `overlimit` again. The handling remains fail-closed.

### Compatibility

- No breaking changes relative to v0.4.0; the ledger record format, task
  card markers, MCP tool names and `FOREMAN_HOME` layout are unchanged.
- The test suite remains green: 787 tests passed and 68 subtests passed,
  and CI runs on Python 3.10, 3.11 and 3.12.

## foreman-plane v0.4.0 — Provenance & Proven Writes

Provenance and proven writes. **The contracts did not move** — the ledger
record format (an append-only JSONL log whose readers ignore event kinds
they do not know), the task card markers, the MCP tool names, the
`FOREMAN_HOME` layout and the four acceptance criterion keys are the same
as in v0.3.0. What is added on the wire is additive: optional event
fields, optional configuration and new ledger event kinds. One behaviour
tightened on purpose: a bare `cp` into a declared final path is no longer
adopted.

### What changed since v0.3.0

**A writer receipt is the hard gate for direct writes**

Before, an execution body with declared high-risk scope and writable
paths could have bytes written straight into a declared final file or
directory adopted by falling back on the four-piece circumstantial
evidence (window, declared paths, matching digests, permissions), even
when the write left no writer receipt.

Now there is no non-receipt fallback. A direct write is classified as
`authorized_direct_write` with `attribution_basis="writer_receipt"` only
when the declared scope and writable paths are present, the live bytes or
directory changes match what was witnessed in the execution window, and
an emitter holding the invocation's private receipt channel
(`FOREMAN_WRITE_RECEIPT_FD`) wrote a writer receipt for them. Plain `cp`,
`shutil.copy` or `Path.write_bytes()` into a declared final path land in
`unattributed` and block the whole batch (`unattributed_change` in
`conflicts`, acceptance forced not ok, no satisfied `done` for
dependents). There is deliberately no card field such as
`receipt_required=false` that can switch this gate off: any exemption
reopens the window in which an outside process can write a final and be
mistaken for the execution body. Direct adoption, closure and
compensation are bound to witnessed per-file versions rather than to a
directory's current state.

**Migration decisions have no magic numbers**

The receipt-table migration check no longer uses hard-coded allowances
(the old mixed-zone slack of 8 lines and the retry-ancestor cap of 1024
entries are gone). The mixed legacy/modern zone between the first
`op_id`-carrying event and the migration boundary is judged **per event,
by receipts and event type**:

- a line with an `op_id` needs its exact modern receipt;
- pure `session` observation lines are annotations and need none;
- any other envelope that needs a receipt and predates `op_id` needs a
  matching legacy receipt keyed on its six-field identity — the
  migration marker no longer blanket-proves envelopes that merely carry
  `actor` and `detail` without an `op_id`.

Receipt-table compaction is now chain-aware too. Before compacting a
row's `retry_of_op_ids`, compaction reconstructs its ancestor set by
walking `replaces_op_id` links, and keeps the list whenever the chain
cannot account for every listed ancestor — compaction never discards
unrecoverable audit data. Historical `retry_of_op_ids` lists are checked
by element type in format validation, not by a fixed length cap.

**Audit semantics are three separate capabilities, bound into the commit**

Attribution records now state three capabilities separately instead of
letting "accepted" stand for all of them:

- `author_proven` — a writer receipt proves who wrote the bytes (with
  `writer_verified` as its legacy mirror);
- `bytes_adopted` — the commit actually adopted those bytes;
- `compensatable` — the adoption can be rolled back safely, true only
  when the bytes were adopted and authorship is proven.

The attribution record carries `attribution_basis` alongside them, and
matching stage digests are recorded only as the diagnostic basis
`stage_digest_diagnostic`, never as proven authorship. These per-target
attributions are written into the commit fields
(`direct_write_authorizations`, `direct_write_attribution`) and into the
`direct_write_authorized` ledger event, so audit readers can tell *whose
bytes these are proven to be* apart from *what the commit kept*.

**New CLI: `foreman-plane write file|tree` and `foreman-plane stage-path`**

Two new subcommands cover the two ways an execution body can deliver
bytes legitimately without leaving `unattributed` writes behind:

- `foreman-plane write file SRC DST` (or `write file - DST` to read
  stdin) and `foreman-plane write tree SRC_DIR DST_DIR` copy or sync with
  an emitter built in: they write the bytes and emit the matching writer
  receipt, and with `--json` print a machine-readable summary. They do
  not initialise `Dispatcher` and never touch the `FOREMAN_HOME` ledger.
  Python callers can use `write_direct_bytes` and `write_direct_tree`
  from `foreman_plane.isolation` instead. `write tree` copies only
  managed regular files (skipping `__pycache__`, `.pyc`/`.pyo` and
  `.bak-` backups), and **only adds or overwrites — it never deletes**
  destination files, because a directory write with removed managed
  files cannot be proven by writer receipts. Deliveries that delete or
  rename managed files should go through stage.
- `foreman-plane stage-path <final>` resolves the attempt-isolated stage
  path for a final target using the exact function the plane itself
  uses (`--json` returns `final`, `staged` and `attempt_dir`;
  `--mkdir-parents` creates the staged parent directory;
  `--attempt-dir` overrides `FOREMAN_ATTEMPT_DIR`). It needs no receipt
  fd, does not read the ledger and never writes to the final path.

  Why this exists: some agent harnesses spawn tool shells with only the
  three standard descriptors (0, 1, 2) mapped. The environment variable
  `FOREMAN_WRITE_RECEIPT_FD` survives into such a tool shell, but the
  descriptor itself is closed (`os.fstat` fails with `Bad file
  descriptor`). There, the emitter cannot run and bare `cp` to final
  would be refused — so the default delivery path is **stage**: write to
  the path printed by `foreman-plane stage-path` and let the plane verify
  and atomically publish it on commit. No writer receipt is required for
  stage-published files. A read-only probe,
  `scripts/check_receipt_fd_chain.py`, reports which ancestor process
  closes the descriptor, and `docs/WRITER_RECEIPT_OPERATOR_GUIDE.md`
  documents the three delivery paths and their boundaries.

**End-to-end stage regression for an untrusted repository tree**

A directory final that previously saw an `unattributed` change is marked
`untrusted` and is intentionally not pre-seeded into stage. A new
end-to-end regression covers publishing such an untrusted large
repository directory from stage — a real `.git` with loose objects,
hundreds of managed files and a large file — using `stage-path` from a
grandchild process that has no receipt fd, committing inside the staged
repository and publishing the complete tree. It also locks in the rule
that the managed file set in the destination after publish must equal the
staged managed file set: because stage publish adds and overwrites
without deleting, omitting managed files from stage never passes
silently.

**Resource ceiling on `retry_of_op_ids` (fail-closed)**

Removing the format length cap on `retry_of_op_ids` left room for an
absurdly large ancestor array to exhaust resources during validation.
A separate *resource* ceiling now bounds that array at **10^6** entries
per receipt row by default (`RETRY_OF_OP_IDS_RESOURCE_LIMIT`,
configurable with `Ledger(path, retry_of_op_ids_limit=...)`), while
receipt *format* validation remains element-type-only.

The ceiling keeps the fail-closed semantics of `UNKNOWN` end to end: a
row over the limit is refused before ancestor walking and `receipt_state()`
still returns `UNKNOWN` — no new receipt-state enum was introduced that
admission code could forget to reject. `DecisionSnapshot.source_proven`
stays false, lease and commit admission refuse on `UNKNOWN`, and storing
a pre-write intent receipt is refused too. For operators, the diagnosis
is exposed separately on `Ledger.resource_error_code` (the stable code
`ledger_resource_limit`) and `Ledger.resource_error_reason` (length,
limit, row index and `op_id`), mirrored on `DecisionSnapshot`, and
cleared automatically on the next healthy read.

**`write tree` pre-scans the 4 MiB receipt budget**

Writer receipts share a 4 MiB channel budget per invocation. `write tree`
now pre-scans managed relative paths *before* reading file contents,
creating or modifying anything in the destination, or writing to the
receipt channel. It estimates receipt size at roughly 250 bytes per
managed file and compares that with 4 MiB; if the estimate exceeds the
budget, it exits 1 with `write_direct_failed: oversized` and the
destination is left completely untouched. Callers can split into batches
or deliver the tree through stage instead.

**`__pycache__` wording corrected in the operator guide**

`__pycache__` is unmanaged (`is_managed_rel` excludes it, `write tree`
skips it and publish never ships it). The guide previously implied a
synced destination would not contain `__pycache__`; in practice an
existing destination such as a package directory may already hold one.
`__pycache__` remaining after a sync is normal and affects neither the
managed manifest, publish verification nor attribution. Removing stale
`.pyc` files is an optional troubleshooting step, never a gate.

**Tests**

The suite grew from **144 tests** in v0.3.0 to **787 tests** (with
**68 subtests** passing under pytest): `python -m unittest discover -s tests`
runs 787 tests with `OK`, and pytest reports `787 passed, 68 subtests
passed`. Runtime dependencies are still zero — standard library only,
Python ≥ 3.10.

### Unchanged on purpose

- **MCP tool names stay `foreman_dispatch`, `foreman_status` and
  `foreman_cancel`.** Everything new is a CLI subcommand, a library
  helper, a ledger field or a ledger event; the MCP surface did not grow.
- **Task card markers are unchanged.** No new card marker is required,
  and `receipt_required` is *not* a card field — writing it has no effect.
- **`FOREMAN_HOME` and its ledger record layout are unchanged.** New
  ledger event kinds (such as `direct_write_authorized`, `fail_alert` and
  the accepted-version provenance kinds) and new optional record-only
  fields on `dispatch`/`done` are additive; readers that skip unknown
  event kinds and optional fields keep working. Grey-gate switches
  (`PERMISSION_GATE_ENFORCED`, `CONCURRENCY_GATE_ENFORCED`,
  `FAIL_ALERT_ENFORCED`, `MODEL_EVIDENCE_ENFORCED`) all default to
  `False`, so permission, concurrency and model-evidence checks only
  record extra fields until explicitly enabled.
- **`pyproject.toml` and package layout are unchanged in shape.** The
  console scripts remain `foreman-plane` and `gongtou`, and the package
  remains `foreman_plane`, now at version `0.4.0`.
- **Retry is still off by default**, and `$HOME/.foreman` is still the
  default `FOREMAN_HOME` when the variable is unset.

### Install

```bash
pip install -U foreman-plane
```

### Assets

Assets below are the wheel and the sdist. The wheel installs the
`foreman-plane` and `gongtou` commands and the `foreman_plane` package;
the sdist also ships the docs and examples.

## foreman-plane v0.3.0 — Failure & Recovery

Failure & recovery. **The contracts did not move** — the ledger record
format, the task card markers, the MCP tool names, the `FOREMAN_HOME`
layout and the four acceptance criterion keys are exactly the same as in
v0.2.1. Everything that was added is an *optional* marker or a *new event
kind*, so a reader that does not know the new kinds ignores them.

### What changed since v0.2.1

**A worker that dies no longer strands the task**

Before, a worker killed with `kill -9` left the ledger on `running`, and
every re-dispatch was refused as `duplicate_task` — the task was stuck
forever and the only way out was to force the whole card to run again,
repeating the steps that had already succeeded.

Now a dispatch takes a **lease** (900 seconds by default). The execution
body can renew it with `foreman-plane heartbeat <task_id>`; when the lease
expires, `foreman-plane reclaim [--dry-run] [--now ISO8601]` marks the task
`stale` and it becomes re-dispatchable. The ledger says why it ran twice.

**Finished steps are not repeated**

`foreman-plane checkpoint <task_id> --step NAME [--artifact PATH]` records
that one step is done. A re-dispatch hands the collected step names to the
execution body through the new optional `{completed_steps}` placeholder
(`["a","b"]`, `[]` when there is none) — a template that does not mention
the placeholder behaves exactly as in 0.2.x.

**An attempt is the unit of work**

Every dispatch allocates an attempt (`attempt_id`, `epoch`) and its own
artefact directory, so the artefacts of two attempts of the same task never
mix. `foreman-plane attempts <task_id>` reports the derived
`attempt_state`; `foreman-plane retry <task_id>` runs the task again as an
explicit new attempt. The semantics are **at-least-once with an idempotency
key `(task_id, attempt_id)` — never exactly-once**, and the documentation
says so.

**The acceptance accepts the current attempt only**

A relative artefact path is resolved inside the attempt directory first.
The receipt records the path, the sha256 and the checks that were really
read. A receipt that arrives after a cancel — or after a newer attempt took
over — is written to the ledger but never counted as the success of the
current attempt.

**Two drills that really fail**

`scripts/failure_drill.sh` kills a three-step worker with `kill -9` half way
through, shows the refused re-dispatch, lets the lease expire, reclaims the
task, dispatches it again and checks that the finished step did not run
twice. `scripts/artifact_gate_drill.sh` does the harder version: the
worker writes an artefact and dies before it can write `done`, the
dependent task is refused, the task is reclaimed and retried as a second
attempt, and only *that* attempt's artefact is accepted — the decoy left by
the first one is ignored. The real outputs are in `docs/`.

### Unchanged on purpose

- **MCP tool names stay `foreman_dispatch`, `foreman_status` and
  `foreman_cancel`.** The new capabilities are CLI commands and ledger
  events; the MCP surface did not grow.
- **Retry is off by default.** Without a `retry` block the plane runs the
  execution body exactly once, like 0.2.x.
- **`FOREMAN_HOME` and its default `$HOME/.foreman` are unchanged.**

### Install

```bash
pip install -U foreman-plane
```

## foreman-plane v0.2.1

A documentation-and-hygiene release. **Nothing about how the plane behaves
changed** — the ledger format, the task card contract, the acceptance
criteria, the MCP tool names and the state directory layout are exactly as
they were in v0.2.0.

### What changed since v0.2.0

**The public surface was rewritten for a first-time reader**

- Both READMEs now lead with the contract: what a task card may contain, what
  the receipt means, what lands in the ledger, and what the plane refuses to
  do.
- A new *How this was built* chapter says which modules were written by
  coding agents and, for each area, which decisions were made by hand — the
  marker set, the definition of "done" (the artefact on disk, never a
  self-report), the append-only rule, the stable exit codes, the release
  rules.

**No local machine paths are published any more**

- The instance paths that used to appear in `DIVERGENCE.md` and
  `docs/IMPLEMENTATION_REPORT.md` are now placeholders, and the PyPI upload
  script reads its token file from `$HOME`.

**Community files were added**

- `SECURITY.md`, `CONTRIBUTING.md`, a bug report template and a pull request
  template.

## foreman-plane v0.2.0

A task governance plane that runs **outside** your agent harness: dispatch, two-level dependency gates, objective acceptance, an append-only audit ledger. Zero third-party dependencies, standard library only, Python ≥ 3.10.

**This release renames the command and states the scope.** The tool itself works exactly as before.

### What changed since v0.1.2

**The command is now `foreman-plane`**

- `foreman` is **gone** as a command. The name is taken by other projects — an AI orchestration engine on npm, an infrastructure manager on GitHub — and two packages shipping the same binary name is a real conflict on `PATH`.
- Two commands are installed instead, and they are the same program:
  - `foreman-plane` — the canonical name, matching the PyPI project and the repository.
  - `gongtou` — the short alias (工头), for people who prefer it. It reports its own name in `--help`.
- The Python package is now `foreman_plane` (was `foreman`). PyPI's `foreman` library installs a top-level `foreman` module, so installing both would have overwritten files. `import foreman_plane` is the new spelling; the module entry points are `python -m foreman_plane.cli` and `python -m foreman_plane.mcp_server`.

**The scope is now written down**

Both READMEs carry a new *Scope* chapter that says what this is and, more importantly, what it is not:

- It is a plain process for one person, one machine and one state directory — plain files you can read with `cat` and `jq`.
- It is not a multi-tenant platform (no tenancy, RBAC or SSO), not a durable workflow engine (no daemon, broker, timers or HA), not a database (the ledger is a JSONL file), not an enterprise audit product, not a place for business logic and not a dashboard.
- A table says what to reach for instead when you need team-scale workflow (Temporal / Airflow / Argo Workflows), approval and audit tooling (Jira / ServiceNow / a workflow platform with a real admin model) or human task tracking (Beads, an issue tracker).
- The tagline and the PyPI summary now say "personal toolchain" and "personal-tool grade".

### Unchanged on purpose

- **MCP tool names stay `foreman_dispatch`, `foreman_status` and `foreman_cancel`.** They are a namespace inside MCP, not a binary name, so existing clients keep working.
- **`FOREMAN_HOME` and its default `$HOME/.foreman` are unchanged**, so existing ledgers keep working.
- The task card contract, the gates, the acceptance criteria and the ledger format are untouched.

### Install

```bash
pip install foreman-plane
```

### Upgrade notes

**This is a breaking change for the command name only.** If you scripted the old command:

```bash
# before
foreman dispatch --file TASK.md
# after
foreman-plane dispatch --file TASK.md      # or: gongtou dispatch --file TASK.md
```

If you imported the Python package or pointed an MCP client at the module:

```bash
# before
python3 -m foreman.mcp_server
# after
python3 -m foreman_plane.mcp_server
```

MCP client configuration:

```json
{
  "mcpServers": {
    "foreman": {
      "command": "python3",
      "args": ["-m", "foreman_plane.mcp_server"],
      "env": { "FOREMAN_HOME": "/var/lib/foreman" }
    }
  }
}
```

Everything else is a plain `pip install -U foreman-plane`.

Assets below are the wheel and the sdist. The sdist ships the docs, the examples and the diagram sources, so the figures can be regenerated with `python3 scripts/render_diagrams.py`.
