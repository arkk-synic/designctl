# designctl

**AI-native design data management for high-concurrency chip development.**

[English](README.md) · [日本語](README.ja.md) · [繁體中文](README.zh-TW.md)

designctl is a small control plane that lets many AI agents work on the same chip project in parallel — without overwriting each other — while humans keep a review-and-approve seat.

It is not a replacement for Git. Git manages code; **designctl manages design data**: netlists, cellviews, layout artifacts, models, simulation decks. Every object has content-addressed revisions, a write lease, snapshots you can rebuild, evidence you can audit, and a review page a human can read.

Status: **MVP (v0.12.0)**. File/package objects, branches with merge preview + conflict detection, checkout/checkin modes with wait/takeover, revert/rollback, backup & restore with verification, gates, roles, snapshot diff, GC. Single node. Good for agent orchestration and early multi-agent experiments; not yet a production signoff system.

## Why

A single engineer with a few agents is fine with directories and `git`. A **team of agents** is not:

- two agents edit the same netlist and one silently wins;
- a simulation result is quoted without knowing which revision produced it;
- "restore the state before experiment 7" means digging through folders;
- a human cannot tell what changed, who changed it, and whether it was reviewed.

Commercial design-management systems (ClioSoft SOS, IC Manage, DesignSync, Perforce Methodics) solve this for human teams — but they are GUI-first, license-gated, and heavy. Agents need the opposite: a JSON API, fast leases, content hashes, and a machine-readable history. Humans need one thing: a readable review surface.

designctl is that missing layer: **machine-first, human-checkable**.

## What you get

| Capability | What it means |
|---|---|
| Projects / blocks / objects | Organize a chip project into blocks and versioned objects (any path) |
| **Packages** | A cellview / multi-file object checks in and out atomically; snapshots, diff and restore work per member |
| **Regression gates** | A project gate command must pass before check-in; snapshot promotion can require a fresh pass |
| Revisions | Every check-in creates an immutable content-addressed revision (sha256) |
| **Write leases** | One writer per (object, branch); TTL lease; conflicting second writer gets `409` with holder + expiry; optional `wait_seconds` to block-retry |
| **Lease takeover** | Admin can take over a lease from a dead/stuck agent (audited, records the previous holder) |
| **Merge preview** | `merge/preview` computes fast-forward vs conflicts and returns base/source/target 3-way diffs before anything is written |
| **Read checkout** | `mode=read` materializes without locking — reviewers and parallel readers never block writers |
| **Batch checkout** | `paths=[...]` locks several objects in one call; all-or-nothing on conflict |
| **Revision checkout** | `rev=N` materializes any historical revision for inspection or rework |
| **No-op check-in** | Checking in unchanged content releases the lease and creates no revision |
| **Optimistic check-in** | `checkin` must pass `base_rev`; stale base gets `409` — no silent overwrite |
| **Snapshots** | Immutable `path -> revision` manifests; restore rebuilds the tree and verifies every sha256 |
| **PDK option scan** | `pdk scan <root>` reads LEF/tech/model files and proposes routing layers, cut layers and capacitor candidates with file:line evidence (confirm before use) |
| **Process requirements in gates** | A project gate can require process version / process code / options / corners; check-in fails at 409 when the project process does not match |
| **Scheduled backup & notifications** | `contrib/designctl-backup.{sh,service,timer}`: hourly consistent backup + verify + retention (+ optional mirror); gate failures, process mismatches, merge conflicts and signoffs produce notifications (`GET /notifications`, optional webhook) |
| **Read-only PDK registry** | PDKs are registered once (admin only) with root, key files (+sha256), version and allowed options (metal stack, MIM cap, ...); designers and agents can only use them |
| **Project-bound process (PDK)** | Each project binds its own process/PDK (name, version, pdk path, corners); sim revisions and snapshots are stamped with the process they used |
| **Analog library taxonomy** | Projects can define `circuit` / `tb` / `sim` libraries; objects belong to a library; sim revisions pin the circuit + tb revisions they ran against (`refs`) |
| **Change notes (Markdown)** | Every revision can carry a Markdown note: problem, requirement, change, why, verification; queryable per revision and shown in the review page |
| **Evidence** | Attach simulation/verification results to a ticket and a revision |
| **Machine context** | `GET /context` returns a compact state bundle for an LLM (objects, leases, snapshots, evidence) |
| **Human review** | `/review?project=...` HTML page: changes, snapshots, signoffs; `POST /signoff` records approval |
| **Role-based tokens** | `admin / writer / reviewer / reader` tokens; agents write, humans review/sign, observers read |
| **Branches** | Create feature branches from main; per-branch heads, checkouts, revisions and snapshots happen in parallel with main |
| **Merge with conflicts** | Fast-forward when only the branch changed; both-sides changes are reported as conflicts (or `strategy=source`) |
| **Lease renewal** | `POST /lease/renew` extends a TTL while a long agent task is still running |
| **Revert / rollback** | `revert` returns one object to an old revision as a new revision; `rollback` moves the whole project to a snapshot (commit) or materializes it (checkout) |
| **Snapshot diff** | Compare two snapshots (objects, packages, members) to see what a milestone changed |
| **Crash-safe** | SQLite WAL + `synchronous=FULL`; startup integrity check; survives power loss (kill -9 tested) |
| **Backup / restore** | Consistent online backup (SQLite backup API + blobs + manifest + verification) and verified restore into a fresh store |
| **Generations** | `GET /generations` lists milestone snapshots per project; roll back to any of them |
| **Store GC** | Dry-run/apply garbage collection for unreferenced blobs |
| **Audit + status** | Every write is recorded; `GET /status` reports counts, leases and store size |
| **No license, no daemon zoo** | One Python 3.9+ process, SQLite, local files; runs on a laptop |

## Quickstart

```bash
git clone https://github.com/<you>/designctl.git
cd designctl

# start the server (creates a token at ~/.config/designctl/token on first run)
python3 designctl.py
# designctl on http://127.0.0.1:3091 store=~/.local/share/designctl/store

# in another shell
export DESIGNCTL_URL=http://127.0.0.1:3091
export DESIGNCTL_TOKEN=$(cat ~/.config/designctl/token)
CLI=./bin/designctl
```

Try the end-to-end demo (isolated store, random port):

```bash
./examples/demo.sh
```

### A minimal multi-agent session

```bash
$CLI init chip
$CLI block chip amp

# agent A: create an object and check in revision 1
$CLI checkout chip amp/netlist.scs --actor A --ticket T1 --create
#   -> {"workspace_file": ".../workspaces/T1/amp/netlist.scs", ...}
# edit the workspace file, then:
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 0 -m "initial netlist"
#   -> {"rev": 1, "sha256": "a2e7..."}

# agent B tries the same object while A still holds the lease
$CLI checkout chip amp/netlist.scs --actor B --ticket T2
#   -> 409 object locked by A ticket=T1 until ...

# A edits, B/other agent pushed meanwhile: stale base is rejected
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 0 -m "stale"
#   -> 409 conflict: current rev is 1, expected 0
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 1 -m "bias tweak"

# milestone: snapshot + verified restore
$CLI snapshot chip exp1 --actor A
$CLI restore-snapshot chip exp1
#   -> {"verified": 1, "mismatches": []}

# evidence + human signoff
$CLI evidence chip --ticket T1 --kind sim --payload '{"gain_db": 60.2, "spec": "pass"}'
$CLI signoff chip exp1 --actor human-syc --decision approved -m "reviewed"
```

Human review page: `http://127.0.0.1:3091/review?project=chip`.

## Concurrency model

1. **Lease before write.** `checkout` grants a TTL lease (default 900 s) on an object. A second writer gets `409` until the lease is released, renewed or expires.
2. **Check in with a base.** `checkin` carries `base_rev`. If the object moved on, check-in fails with `409`, and the agent must re-read and retry.
3. **Snapshot instead of "save the folder".** A snapshot is a recursive `path -> {rev, sha256}` manifest. `restore` rebuilds into a directory and verifies each blob hash.
4. **Content-addressed blobs.** Identical content is stored once; revisions are immutable; restore is verifiable.
5. **Evidence is data, not prose.** Results (`/chip` simulations, DRC/LVS logs, measurements) are JSON evidence linked to ticket + project; reviewers inspect evidence, not agent claims.
6. **Audit everything.** Every write goes through the server and is recorded.

## Packages and gates

A **package** is a directory treated as one design object (a cellview is a set of files). Check-in
snapshots every member atomically; check-out materializes them; diff lists added/removed/changed
members; restore verifies every member hash.

```bash
$CLI checkout chip amp/cv/amp_sch --actor A --ticket T1 --create --kind package
# edit files under the workspace directory
$CLI checkin  chip amp/cv/amp_sch --actor A --ticket T1 --base 0 -m "cellview v1"
$CLI diff     chip amp/cv/amp_sch --a 1 --b 2     # per-member added/removed/changed
$CLI snapshot chip cellview-v1 --actor A
$CLI restore-snapshot  chip cellview-v1                     # verifies every member sha256
```

A **gate** is a project command executed before check-in. It must print one JSON line with
`{"pass": true|false, "metrics": {...}}`; the result is stored as `gate` evidence and a failing gate
blocks the new revision. Snapshot promotion can require that the gate passed after the latest change.

```bash
$CLI gate set chip --command 'python3 scripts/regress.py' --actor human
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 3 -m "fix"
$CLI snapshot chip milestone-2 --actor A --require-gate
```

## PDK option scan

Before registering a PDK you can scan it for the options that matter:

```bash
designctl pdk scan /home/syc/pdk/tsmc180bcd_gen2
# {"routing_layers":["M1",...,"M6"],"cut_layers":["VIA1",...],
#  "metal_stack_candidates":["M1",...,"M6"],
#  "capacitor_candidates":["mimcap_2fF","momcap_1fF"],
#  "evidence":[{"file":"tech/tech.lef","line":12,"text":"LAYER M6"}],
#  "note":"heuristic scan: confirm version, metal stack and capacitor options with the PDK owner before use"}
```

The scan is a heuristic: it proposes candidates and points at the evidence; a human/admin confirms the options
when registering the PDK.

## Process requirements in gates

A project gate can enforce the confirmed process (version, process code, options, corners):

```bash
designctl gate set chip --command "run_regression.sh" \
  --require-version v1p6b --require-process-code T18BCD \
  --require-option metal_stack=1P6M --require-option mim_cap=MIM_2fF \
  --require-corners tt,ff,ss
```

Any check-in whose stamped process does not match returns `409 process check failed: ...` and emits a
notification. `gate set` with only `require` (empty command) is valid: it acts as a pure process guard.

## Scheduled backups and notifications

```bash
# install the user timer on this host (hourly, keeps 48, verifies every backup)
systemctl --user enable --now designctl-backup.timer

# notifications (gate failures, process mismatch, merge conflicts, signoffs)
designctl notifications --project chip --since 1796900000
```

`DESIGNCTL_WEBHOOK` (optional) receives a JSON POST per event; delivery status is stored with the
notification. Backup env: `DESIGNCTL_BACKUP_ROOT` (default `/mnt/ROCKY9DVD/design-store-backups`),
`DESIGNCTL_BACKUP_KEEP` (default 48), `DESIGNCTL_BACKUP_MIRROR` (optional second disk).

## PDK is a read-only, confirmed input

A PDK is **not editable** through designctl and not every role can register one. It is a controlled
reference:

- `pdk register` is **admin only**: name (process code), version, root, key files (sha256 recorded),
  and the allowed **options** for that process.
- Project process binding must name a **version** and choose options explicitly; unknown option values
  are rejected. Example options: `metal_stack=1P6M`, `mim_cap=MIM_2fF`.
- `process set` is **admin only** and records `confirmed_by` / `confirmed_at` — the explicit
  confirmation of "this project uses this PDK release with these options".
- Editing the PDK files after registration is **detected** (`sha256` drift). A drifted PDK blocks
  check-in (`409`) until the process is re-confirmed; a deliberate override requires `force_pdk` and a
  documented change note.
- PDK files themselves never enter the store; designctl only records paths + hashes.

```bash
# admin registers the PDK once (read-only afterwards)
designctl pdk register tsmc180bcd_gen2 v1p6b --root /home/syc/pdk/tsmc180bcd_gen2 \
  --files=/home/syc/pdk/.../c018.scs \
  --option metal_stack=1P5M,1P6M --option mim_cap=MIM_1fF,MIM_2fF

# project owner confirms the exact PDK release + options
designctl process set chip --name tsmc180bcd_gen2 --version v1p6b \
  --process-code T18BCD --option metal_stack=1P6M --option mim_cap=MIM_2fF \
  --corners tt,ff,ss
designctl process get chip     # shows options, confirmed_by/at, integrity
```

## Project-bound process (PDK)

A process is **per project**, not global: `proj_a` can use `tsmc180bcd_gen2`, `proj_b` a different PDK or
a different version of the same PDK. The binding is a project attribute; every sim revision and every
snapshot carries the process that was in effect.

```bash
designctl process set chip --name tsmc180bcd_gen2 --version v1p6b \
  --pdk /home/syc/pdk/tsmc180bcd_gen2 --models /home/syc/pdk/.../c018bcd_gen2_v1d6.scs \
  --corners tt,ff,ss
designctl process get chip
```

- `checkin` stamps the project process into the revision (or an explicit `process` override for that
  revision); `note` returns it, so a result is always traceable to process + version.
- `snapshot` captures the process; `manifest?snapshot=` returns it.
- Changing the project process affects **new revisions only** — history keeps the process each
  revision was made with.
- If the model file path exists on the host, its sha256 is recorded (`models_sha256`) for provenance.

## Analog library layout: circuit / tb / sim

For analog projects, split the store into three libraries with a one-way dependency
**circuit ← tb ← sim**:

| Library | Contents |
|---|---|
| `circuit` | schematics, layouts, symbols, extracted views, design netlists |
| `tb` | testbenches, stimuli, loads, checkers |
| `sim` | simulation decks/corner configs; each sim revision **pins** the circuit and tb revisions it used |

```bash
designctl library create chip circuit --kind circuit
designctl library create chip tb --kind tb
designctl library create chip sim --kind sim

# design work
designctl checkout chip amp/amp_sch --actor A --ticket T1 --create --library circuit
# testbench
designctl checkout chip tb/amp/ac_tb --actor B --ticket T2 --create --library tb
# simulation config pins design + testbench revisions
designctl checkin chip sim/amp/tt_27c_ac --actor C --ticket T3 --base 0 \
  -m "ac tt 27C" --ref amp/amp_sch@7 --ref tb/amp/ac_tb@3
```

Full layout and rules: [examples/analog-layout.md](examples/analog-layout.md). `manifest --library circuit`
filters by library; `note` returns the pinned refs; snapshots record the library of every object.

## Change notes (Markdown)

A revision is not just a hash — it can carry a structured Markdown note. Agents attach it on
check-in; reviewers read it in `/review` or fetch it per revision.

```bash
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 3 \
  -m "bias tweak" --note-file notes/bias-tweak-r4.md

$CLI note chip amp/netlist.scs 4          # fetch the note for revision 4
$CLI history chip amp/netlist.scs --notes # history including notes
```

Template: [examples/change-note-template.md](examples/change-note-template.md) — problem, requirement,
change, why, verification, risks. Notes are capped at 64 KiB, stored in the store, and rendered
(escaped) in the human review page. `revert`, `rollback` and `merge` accept `--note-file` too, so
recovery and merge actions are documented the same way.

## When two agents want the same file

| Situation | What the system does | What to do |
|---|---|---|
| Two agents write the same object on the same branch | The second write checkout gets `409` (holder + ticket + expiry). Leases are per (object, branch) | `--wait N` to block until free, switch to a read checkout, or give the second agent a branch |
| One file "split" between two agents | Not supported on a single path — leases serialize writers | Split by object/block (recommended); if unavoidable, one branch per agent and merge afterwards |
| Merge from two branches | `merge/preview` shows fast-forward vs conflicts with 3-way diffs; real merge refuses conflicts (409, nothing written) | Review the diffs, revert/rollback one side, re-apply, or explicitly `strategy=source`; then merge |
| Agent died while holding a lease | Others stay blocked until TTL expiry | Admin `lease takeover` (recorded with reason), then continue |

```bash
# block up to 120s for a lease instead of failing immediately
designctl checkout chip amp/netlist.scs --actor B --ticket T2 --wait 120

# preview a merge: fast-forward list, conflicts with base/source/target diffs
designctl merge chip feature-x --target main --preview

# stuck agent: admin takes the lease over (audited)
designctl lease takeover chip amp/netlist.scs --actor B --ticket T2 -m "agent A dead"
```

## Durability and disaster recovery

- **Power loss / hard crash**: the store uses SQLite WAL with `synchronous=FULL`, and the server runs
  `PRAGMA quick_check` on startup. A kill -9 (or power loss) leaves a consistent store; WAL is replayed
  on the next start. `GET /verify` reports `integrity_check`, referenced-blob presence and a bounded
  hash sample.
- **Backup**: `designctl backup --to /path/to/backup` takes a consistent online backup (SQLite backup
  API, no downtime), copies blobs, writes a manifest with counts + db sha256, then verifies the result.
- **Accidental store deletion / disk loss**: `designctl restore --from <backup> --to <store> [--force]`
  restores into a fresh directory and verifies it before the service starts.
- **Roll back to a generation**: every snapshot is a generation. `designctl generations <project>` lists
  them; `designctl rollback <project> <snapshot> --mode commit` moves the project (or a branch with
  `--branch`) back to that generation as new audited revisions; `revert <project> <path> <rev>` does one
  object.
- **Accidental edit / wrong check-in**: `revert` (one object) or `rollback` (whole project to a snapshot)
  — history is never rewritten, so a bad state is always recoverable.

Recommended operating practice: one backup per milestone (right after `snapshot`), and before any large
batch of agent work.

## Roles and tokens

A token file may be a single plain token (admin mode) or JSON with several roles:

```json
{"tokens": [
  {"token": "...", "name": "agent-A", "roles": ["writer"]},
  {"token": "...", "name": "human-reviewer", "roles": ["reviewer"]},
  {"token": "...", "name": "observer", "roles": ["reader"]}
]}
```

| Role | Can |
|---|---|
| `admin` | everything, including gate config and GC |
| `writer` | checkout/checkin, snapshots, evidence, manifests, restore (agents) |
| `reviewer` | read + `POST /signoff` (humans) |
| `reader` | read-only (observers, CI) |

Agents should use a `writer` token; humans a `reviewer` token. That separation is what makes "agents implement, humans sign" enforceable instead of a promise.

## Check-in / check-out and rollback

```bash
# write checkout (lease) vs read checkout (no lock)
$CLI checkout chip amp/netlist.scs --actor A --ticket T1
$CLI checkout chip amp/netlist.scs --actor reviewer --ticket R1 --read
$CLI checkout chip amp/netlist.scs --actor A --ticket T1 --rev 3      # inspect an old revision
$CLI checkout-many chip T1 amp/a.scs amp/b.scs amp/cv/amp_sch          # batch, all-or-nothing

# unchanged content -> no revision, lease released
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 5

# rollback one object to revision 2 (creates revision 6, audited)
$CLI checkout chip amp/netlist.scs --actor A --ticket T1
$CLI revert chip amp/netlist.scs 2 --actor A --ticket T1 -m "rollback to r2"

# rollback the whole project to a milestone snapshot
$CLI rollback chip exp1 --mode commit        # new revisions on every changed object
$CLI rollback chip exp1 --mode checkout      # materialize the snapshot elsewhere
$CLI leases chip                              # who holds what
```

## Branches and merge

```bash
$CLI branch create chip feature-x --from main --actor A
$CLI checkout chip amp/netlist.scs --actor A --ticket F1 --branch feature-x
$CLI checkin  chip amp/netlist.scs --actor A --ticket F1 --branch feature-x --base 2 -m "experiment"
$CLI snapshot chip feature-x-v1 --actor A --branch feature-x

$CLI merge chip feature-x --target main --actor A -m "merge feature-x"
# conflict when both main and the branch changed the same object:
#   409 merge conflicts: amp/netlist.scs (pass strategy=source to take the branch content)
$CLI merge chip feature-x --target main --strategy source --actor A
$CLI branch close chip feature-x --status merged
```

Branch semantics: a branch starts with a copy of the base branch heads; check-in on a branch only moves
that branch; main is never touched until you merge. Snapshots record their branch. Merges are
fast-forward when only the branch moved, and refuse (409) when both sides changed the same object
unless you choose `strategy=source`.

## API overview

All endpoints are JSON. Auth: header `X-Design-Token`. Full reference: [docs/API.md](docs/API.md).

| Method | Path | Purpose |
|---|---|---|
| POST | `/project` | create project |
| POST | `/block` | create block |
| POST | `/checkout` | checkout: `mode=read/write`, `rev=N`, `paths=[...]` batch, `branch` |
| POST | `/pdk` | register a PDK (admin only; read-only afterwards) |
| POST | `/pdk/scan` | heuristic scan of a PDK tree for metal/cap options |
| GET | `/notifications` | recent notifications (gate/process/merge/signoff) |
| GET | `/pdks` | list registered PDKs with integrity status |
| POST | `/process` | confirm the project process/PDK binding (admin) |
| GET | `/process` | read the project process binding |
| POST | `/library` | create a circuit/tb/sim library |
| GET | `/libraries` | list libraries with object counts |
| POST | `/checkin` | commit a new revision (`base_rev` required, optional `refs` pins) |
| POST | `/lease/release` | drop a lease |
| POST | `/lease/renew` | extend a lease TTL |
| GET | `/status` | counts, active leases, store size |
| GET/POST | `/manifest` | current or snapshot manifest |
| POST | `/snapshot` | create immutable snapshot |
| POST | `/snapshot/diff` | compare two snapshots |
| POST | `/restore` | rebuild snapshot with sha256 verification |
| GET/POST | `/history` | revision history of an object |
| GET/POST | `/diff` | text/binary diff between two revisions |
| POST/GET | `/evidence` | attach / query evidence |
| GET/POST | `/changes` | recent changes + active leases |
| GET/POST | `/context` | machine-readable state bundle for agents |
| POST | `/signoff` | record a human approval/rejection |
| GET | `/audit` | write-operation audit trail |
| GET | `/review` | human review HTML page |
| GET | `/note` | fetch the Markdown change note of one revision |
| GET | `/generations` | list milestone snapshots (generations) | 
| GET | `/verify` | integrity + referenced blobs + counts |
| POST | `/revert` | revert one object to an old revision (new revision) |
| POST | `/rollback` | move project to a snapshot (`commit`) or materialize it (`checkout`) |
| POST | `/branch` | create a branch from main/another branch |
| GET | `/branches` | list branches with status and committed object counts |
| POST | `/branch/close` | mark a branch merged/closed |
| POST | `/merge` | merge a branch into main (fast-forward, conflicts, `strategy=source`) |
| POST | `/merge/preview` | dry-run merge: fast-forward vs conflicts + 3-way diffs |
| POST | `/lease/takeover` | admin takeover of a stalled lease (audited) |
| GET | `/leases` | active leases (path, holder, ticket, expiry) |
| POST | `/gc` | unreferenced-blob garbage collection (dry-run by default) |
| GET | `/health` | liveness |

## Storage layout

```
$DESIGNCTL_STORE/                 (default ~/.local/share/designctl/store)
├── design.db                     SQLite: projects, objects, revisions, leases, snapshots, evidence, audit
├── blobs/<aa>/<sha256>           content-addressed objects
├── workspaces/<ticket>/<path>    per-ticket work areas
└── projects/<project>/restore-*  snapshot restore outputs
```

Environment: `DESIGNCTL_STORE`, `DESIGNCTL_TOKEN_FILE`, `DESIGNCTL_TOKEN`, `DESIGNCTL_HOST`, `DESIGNCTL_PORT`.

## Human workflow

- Open `/review?project=<name>` to see changes, snapshots and signoffs.
- Approve a milestone with `POST /signoff` (or `designctl signoff`); agents cannot self-sign.
- Use the same CLI for manual inspect/restore/diff; no GUI client required.
- Audit trail is append-only and available via `GET /audit`.

## Design principles

1. **Machine-first**: every operation is a JSON call or a JSON-emitting CLI; the web page is a read-only reviewer surface.
2. **Humans review, not operate**: humans check changes/evidence and sign off; they do not need to babysit checkouts.
3. **One source of truth**: the manifest is authoritative; agent scratch memory is not.
4. **Lease + base revision**: prevent, detect and reject concurrent writes instead of merging silently.
5. **Everything reproducible**: revisions and snapshots are content-addressed and verifiable.
6. **Evidence over claims**: acceptance is based on attached, machine-checkable evidence.

## Status and limitations

- v0 is **file-level**; a Virutoso cellview is a multi-file object, and package-level transactions are roadmap work.
- Single node, SQLite, token auth; no RBAC, no multi-site cache, no replication yet.
- No branches/merge yet: linear revisions + snapshots.
- Not a Git replacement: use Git for code/scripts, designctl for design data, link them by ticket/revision id.
- Do not expose the port to the internet; put it behind an authenticated gateway if needed.

## Roadmap

1. ~~cellview/package objects + multi-file transactions~~ (v0.2)
2. Virtuoso/OA-aware package detection (automatic member discovery from cellview structure)
3. ~~branches and merge (fast-forward + conflicts)~~ (v0.5)
4. ~~merge preview, lease wait/takeover (same-file contention)~~ (v0.7)
5. ~~Markdown change notes per revision~~ (v0.8)
6. ~~circuit/tb/sim library taxonomy with sim refs~~ (v0.9)
7. ~~project-bound process (PDK) stamped into revisions and snapshots~~ (v0.10)
8. ~~read-only PDK registry, option validation, drift detection~~ (v0.11)
9. ~~PDK option scan, process requirements in gates, scheduled backup + notifications~~ (v0.12)
4. ~~backup/restore/verify and generation rollback~~ (v0.6)
5. 3-way diff and merge policies
6. ~~check-in/out modes, revert and snapshot rollback~~ (v0.4)
4. ~~regression gate: check-in triggers verification, pass required to promote~~ (v0.2)
5. ~~RBAC (admin/writer/reviewer/reader tokens)~~ (v0.3)
6. notifications (chat/email) for signoff and blockers
7. multi-node store + scheduled GC

## Integrations

- **Agents**: see [docs/AGENT-INTEGRATION.md](docs/AGENT-INTEGRATION.md) for a recommended ticket workflow and a ready-to-paste prompt.
- **EDA pipelines**: post simulation/verification metrics as evidence (`POST /evidence`); bind them to the revision that produced them.
- **CI**: call `GET /manifest` to pin the exact design state for a build, and `POST /signoff` for human gates.

## Contributing

Issues and pull requests are welcome. Run the tests first:

```bash
python3 tests/test_designctl.py
```

This project is intentionally small: stdlib only, no build step, one server file plus one CLI. Keep it that way unless there is a strong reason.

## License

MIT — see [LICENSE](LICENSE).
