# designctl API reference (v0)

Base URL: `http://127.0.0.1:3091` (configurable with `DESIGNCTL_HOST` / `DESIGNCTL_PORT`).
All requests/responses are JSON. Authentication: header `X-Design-Token: <token>`.
The token is created at `~/.config/designctl/token` on first start (override with `DESIGNCTL_TOKEN` / `DESIGNCTL_TOKEN_FILE`).

A token file may be a single plain token (= admin mode) or JSON with roles:

```json
{"tokens": [
  {"token": "...", "name": "agent-A", "roles": ["writer"]},
  {"token": "...", "name": "human-reviewer", "roles": ["reviewer"]},
  {"token": "...", "name": "observer", "roles": ["reader"]}
]}
```

| Role | Permissions |
|---|---|
| `admin` | everything (project/block, gate config, GC, signoff) |
| `writer` | checkout/checkin, lease, snapshot, evidence, restore (agents) |
| `reviewer` | read-only + `POST /signoff` (humans) |
| `reader` | read-only GET endpoints (observers, CI) |

Missing/invalid token → `401`; valid token without the required role → `403`.

Responses are `{"ok": true, ...}` on success. Errors are `{"ok": false, "error": "..."}` with HTTP status:

| Status | Meaning |
|---|---|
| 400 | invalid input / missing field / bad JSON |
| 401 | missing or wrong token |
| 403 | token lacks the required role |
| 404 | unknown object/project/snapshot/route |
| 409 | lease conflict, stale base revision, or no active lease |
| 413 | request body > 1 MB (files go through the workspace, not HTTP) |
| 500 | server error |

## Objects and revisions

### POST /project

```bash
curl -s -X POST localhost:3091/project \
  -H "X-Design-Token: $T" -H 'Content-Type: application/json' \
  -d '{"name":"chip","actor":"alice"}'
# {"ok":true,"project":"chip","id":"prj-..."}
```

### POST /pdk  (admin) / GET /pdks

Register a PDK once. Registration records the root, key files with sha256, version and allowed options.
After registration the PDK is read-only (there is no update/delete API); editing files on disk is
detected as drift.

```bash
curl -s -X POST localhost:3091/pdk -H "X-Design-Token: $ADMIN" \
  -d '{"name":"tsmc180bcd_gen2","version":"v1p6b","root":"/home/syc/pdk/tsmc180bcd_gen2",
       "files":["/home/syc/pdk/.../c018.scs"],
       "options":{"metal_stack":["1P5M","1P6M"],"mim_cap":["MIM_1fF","MIM_2fF"]}}'
# {"ok":true,"id":"pdk-...","name":"tsmc180bcd_gen2","version":"v1p6b","files":[...],"options":{...}}
```

`GET /pdks?name=&version=` lists registered PDKs with a live `integrity` check.

### POST /pdk/scan

Heuristic scan of a PDK tree: proposes routing/cut layers, capacitor candidates and evidence. Confirm the
results with the PDK owner; the scan is not authority.

```bash
curl -s -X POST localhost:3091/pdk/scan -H "X-Design-Token: $ADMIN" \
  -d '{"root":"/home/syc/pdk/tsmc180bcd_gen2"}'
# {"ok":true,"routing_layers":["M1",...,"M6"],"cut_layers":["VIA1"],
#  "capacitor_candidates":["mimcap_2fF"],"evidence":[{"file":"tech/tech.lef","line":12,...}]}
```

### POST /process / GET /process?project=chip

Set/confirm the project process. **Admin only.** `version` is required; if `pdk_id` (or name+version)
matches a registered PDK, the chosen `options` are validated against the allowed values, and
`confirmed_by`/`confirmed_at` are recorded. `integrity` reports whether the PDK files still match.

```bash
curl -s -X POST localhost:3091/process -H "X-Design-Token: $ADMIN" \
  -d '{"project":"chip","process":{"name":"tsmc180bcd_gen2","version":"v1p6b",
       "pdk_id":"pdk-...","process_code":"T18BCD",
       "options":{"metal_stack":"1P6M","mim_cap":"MIM_2fF"},"corners":["tt","ff","ss"]}}'
```

## Project process binding

Bind a process (PDK) to the project. It is stamped into every new sim revision and captured by snapshots.

```bash
curl -s -X POST localhost:3091/process -H "X-Design-Token: $T" \
  -d '{"project":"chip","process":{"name":"tsmc180bcd_gen2","version":"v1p6b",
       "pdk":"/home/syc/pdk/tsmc180bcd_gen2","models":"/home/syc/pdk/.../c018bcd_gen2_v1d6.scs",
       "corners":["tt","ff","ss"]}}'
# {"ok":true,"project":"chip","process":{"name":"tsmc180bcd_gen2","version":"v1p6b",...}}
```

`name` is required; `version`, `pdk`, `models`, `corners`, `notes` are optional. If `models` exists on
the host, `models_sha256` is recorded. Changing the process affects only new revisions.

### POST /library

Create an analog library. `kind` is `circuit`, `tb` or `sim`.

```bash
curl -s -X POST localhost:3091/library -H "X-Design-Token: $T" \
  -d '{"project":"chip","name":"circuit","kind":"circuit","actor":"A"}'
# {"ok":true,"project":"chip","library":"circuit","kind":"circuit"}
```

### GET /libraries?project=chip

```json
{"ok":true,"project":"chip","libraries":[
 {"name":"circuit","kind":"circuit","objects":3},
 {"name":"sim","kind":"sim","objects":2}]}
```

### POST /gate  (process requirements)

A gate may carry `require` fields; check-in fails with `409 process check failed` when the stamped
process does not match. A gate with `require` and an empty `command` is a pure process guard.

```bash
curl -s -X POST localhost:3091/gate -H "X-Design-Token: $ADMIN" \
  -d '{"project":"chip","command":"run_regression.sh",
       "require":{"version":"v1p6b","process_code":"T18BCD",
                  "options":{"metal_stack":"1P6M","mim_cap":"MIM_2fF"},
                  "corners_include":["tt","ff","ss"]}}'
```

### GET /notifications?project=chip&since=...&limit=100

Notifications for gate failures, process mismatches, merge conflicts and signoffs. If
`DESIGNCTL_WEBHOOK` is set, each event is POSTed as JSON; `webhook_status` records delivery.

```json
{"ok":true,"notifications":[{"id":"ntf-...","kind":"merge.conflict","project":"chip",
 "ref":"f2->main","message":"merge conflicts: amp/netlist.scs","webhook_status":"off"}]}
```

### POST /block

```bash
curl -s -X POST localhost:3091/block -H "X-Design-Token: $T" \
  -d '{"project":"chip","name":"amp","actor":"alice"}'
```

### POST /checkout

Acquires a lease on `project:path` and materializes the current revision at
`<store>/workspaces/<ticket>/<path>`.

Fields: `project`, `actor`, `ticket`, `ttl` (seconds, default 900), `mode` (`read` or `write`),
`rev` (optional revision to materialize), `branch` (default `main`), `library` (optional; required to be an
existing library when creating an object in it), `wait_seconds` (optional: block and retry while the
object is locked, up to this many seconds; write mode only), `create` (bool; write mode only),
`kind` (`file` or `package`; write/create only), `force` (overwrite a dirty workspace when checking out
an old revision), `paths` (batch mode: list of `"path"` strings or
`{path, create, kind, rev, force, branch}` objects).

Semantics:

- `mode=write` (default) acquires a TTL lease on the object; a second writer gets `409`.
- `mode=read` never locks; suitable for reviewers, parallel readers and CI. `read` cannot create objects.
- `rev=N` materializes that historical revision instead of the current one; in `read` mode it overwrites
  the workspace copy, in `write` mode pass `force=true` to overwrite dirty files.
- `paths=[...]` checks out several objects in one call. Batch `write` is all-or-nothing: if any object
  conflicts, leases acquired by the same call are released and the request fails with `409`.
- The response reports `checked_out_rev` and `current_rev` separately — check in against `current_rev`
  (`base_rev`) even when you checked out an old revision.
- `branch` selects the branch head; leases are per (object, branch), so the same object can be edited on
  `main` and on a feature branch at the same time.

For a `package`, `path` is a workspace directory; checkout materializes every member of the selected
revision into it.

```bash
curl -s -X POST localhost:3091/checkout -H "X-Design-Token: $T" \
  -d '{"project":"chip","path":"amp/netlist.scs","actor":"A","ticket":"T1","create":true}'
# {"ok":true,"object":"amp/netlist.scs","rev":0,
#  "workspace_file":"/.../workspaces/T1/amp/netlist.scs","local_dirty":false,
#  "lease_expires_at":1796894394.7}
```

Conflict while another writer holds the lease:

```json
{"ok":false,"error":"object locked by A ticket=T1 until 17:20:12"}
```

Re-checkout by the same `actor`+`ticket` renews the lease. A different actor/ticket gets `409`.

### POST /checkin

Fields: `project`, `path`, `actor`, `ticket`, `base_rev` (required unless `force`), `message`,
`branch` (default `main`), `note` (optional Markdown change note, <= 64 KiB),
`refs` (optional list of `{"path": "...", "rev": N}` pins; referenced objects and revisions must exist),
`process` (optional: override the project process for this revision),
`force_pdk` (optional bool: allow check-in even if the PDK drifted; must be justified in the note),
`workspace_file` (optional, defaults to the ticket workspace path), `force` (bool).

The revision is stamped with the project process unless `process` is given. If the registered PDK files
drifted (sha256 changed), check-in returns `409` with the mismatched files until the process is
re-confirmed or `force_pdk=true` is passed with a documented note. `refs` is how a **sim**
revision records the exact circuit and testbench revisions it ran against:

```json
{"project":"chip","path":"sim/amp/tt_27c_ac","actor":"C","ticket":"T3","base_rev":0,
 "refs":[{"path":"amp/amp_sch","rev":7},{"path":"tb/amp/ac_tb","rev":3}],
 "note":"# sim ac tt"}
```

The note is the "why" of the change: problem, requirement, what changed, why this way, how it was
verified. `revert`, `rollback` and `merge` accept the same `note` field. Template:
[`examples/change-note-template.md`](../examples/change-note-template.md).

```bash
curl -s -X POST localhost:3091/checkin -H "X-Design-Token: $T" \
  -d '{"project":"chip","path":"amp/netlist.scs","actor":"A","ticket":"T1","base_rev":0,"message":"initial"}'
# {"ok":true,"object":"amp/netlist.scs","rev":1,"sha256":"a2e7...","size":297}
```

- Stale base → `409 conflict: current rev is N, expected M`.
- No lease / wrong holder → `409`.
- Check-in deletes the lease.
- **No-op check-in**: if the content is identical to the current revision, no revision is created, the
  lease is released and the response carries `"unchanged": true`.
- **Package objects**: check-in hashes every file under the workspace directory (ignoring `.git`,
  `__pycache__`, `.DS_Store`, `*.pyc`) and stores one immutable package manifest; the response adds
  `"kind": "package"` and `"members": <count>`.
- **Gate**: when the project has an enabled gate, check-in runs it first (see below). `gate: false`
  skips it for this call; `gate_timeout` sets seconds (default 300). A failing gate returns `409` and
  creates **no** revision.

### POST /gate / GET /gate

Configure the project regression gate. The command runs with `cwd` = the workspace directory of the
object being checked in; it must print a single JSON line
`{"pass": true|false, "metrics": {...}, "artifacts": [...]}`.

```bash
curl -s -X POST localhost:3091/gate -H "X-Design-Token: $T" \
  -d '{"project":"chip","command":"python3 scripts/regress.py","actor":"human"}'
curl -s "localhost:3091/gate?project=chip" -H "X-Design-Token: $T"
```

Environment available to the command: `DESIGNCTL_PROJECT`, `DESIGNCTL_ACTOR`,
`DESIGNCTL_TICKET`, `DESIGNCTL_WORKSPACE`. Every run is stored as `gate` evidence
(stdout/stderr/return code/result/duration).

### GET /note?project=chip&path=amp/netlist.scs&rev=4

Fetch the Markdown change note and refs of a revision.

```json
{"ok":true,"object":"amp/netlist.scs","rev":4,"sha":"...","actor":"A","ticket":"T1",
 "message":"bias tweak","branch":"main","note":"# Change note\n\n## Problem\n..."}
```

`GET /history` accepts `&notes=1` to include notes, refs and process in the revision list. Notes are
also rendered (escaped) in `/review`.

### POST /lease/takeover  (admin)

Take a lease over from a dead or stuck agent. The previous holder is recorded in the audit log.

```bash
curl -s -X POST localhost:3091/lease/takeover -H "X-Design-Token: $T" \
  -d '{"project":"chip","path":"amp/netlist.scs","branch":"main","actor":"B","ticket":"T2","reason":"A dead"}'
# {"ok":true,"holder":"B","ticket":"T2","taken_from":{"holder":"A","ticket":"T1"},...}
```

Only admin tokens may call it (`403` otherwise). Prefer normal wait/retry; use takeover only when the
holder is confirmed dead and its TTL has not yet expired.

### POST /lease/renew

Extends an active lease (useful for long simulation/regression runs). Same identity as checkout
(`actor` + `ticket`) or `409`.

```bash
curl -s -X POST localhost:3091/lease/renew -H "X-Design-Token: $T" \
  -d '{"project":"chip","path":"amp/netlist.scs","actor":"A","ticket":"T1","ttl":1800}'
```

### POST /lease/release

```bash
curl -s -X POST localhost:3091/lease/release -H "X-Design-Token: $T" \
  -d '{"project":"chip","path":"amp/netlist.scs","actor":"A"}'
```

### POST /revert

Revert one object to an old revision by creating a **new** revision with the old content (audited;
never rewrites history). Requires an active lease held by the caller.

```bash
curl -s -X POST localhost:3091/revert -H "X-Design-Token: $T" \
  -d '{"project":"chip","path":"amp/netlist.scs","rev":2,"actor":"A","ticket":"T1","message":"rollback to r2"}'
# {"ok":true,"object":"amp/netlist.scs","rev":6,"reverted_from":2,"sha256":"..."}
```

### POST /rollback

Move the whole project to a snapshot.

- `mode=commit` (default): for every object whose content differs from the snapshot, create a new
  revision with the snapshot content. Refuses with `409` while any lease is active unless `force=true`.
- `mode=checkout`: materialize the snapshot into a directory (same as `/restore`).

```bash
curl -s -X POST localhost:3091/rollback -H "X-Design-Token: $T" \
  -d '{"project":"chip","name":"exp1","mode":"commit","actor":"A","ticket":"T1"}'
# {"ok":true,"changed":[{"path":"amp/netlist.scs","rev":7,"sha256":"..."}],"skipped":[],"missing":[]}
```

### GET /leases?project=chip

```json
{"ok":true,"leases":[{"holder":"A","ticket":"T1","path":"amp/netlist.scs","expires_at":1796899999.0}]}
```

## Snapshots and manifests

### POST /snapshot

Immutable `path -> {rev, sha256, kind}` manifest for one branch (default `main`).

```bash
curl -s -X POST localhost:3091/snapshot -H "X-Design-Token: $T" \
  -d '{"project":"chip","name":"exp1","actor":"A","branch":"feature-x"}'
# {"ok":true,"snapshot":"exp1","branch":"feature-x","objects":1,"uncommitted_leases":[]}
```

`uncommitted_leases` is non-empty when work areas are dirty; the snapshot still captures committed
revisions only.

### GET /manifest?project=chip[&branch=feature-x][&library=circuit][&snapshot=exp1][&expand=1]

```json
{"ok":true,"project":"chip","manifest":{"amp/netlist.scs":{"rev":2,"sha256":"...","kind":"file","library":"circuit"},
 "amp/cv/amp_sch":{"rev":1,"sha256":"...","kind":"package","library":"circuit"}}}
```

With `expand=1`, package entries include their `members` map (`relpath -> {sha256,size}`).

### POST /restore

```bash
curl -s -X POST localhost:3091/restore -H "X-Design-Token: $T" \
  -d '{"project":"chip","name":"exp1","dest":"/tmp/chip-exp1"}'
# {"ok":true,"restored_to":"/tmp/chip-exp1","objects":1,"verified":1,"mismatches":[]}
```

Every restored file is hashed and compared with the manifest entry; mismatches are listed.
For package objects, every member is restored and verified, and `verified` counts files, not objects.

### GET /history?project=chip&path=amp/netlist.scs

```json
{"ok":true,"object":"amp/netlist.scs","current_rev":2,
 "revisions":[{"rev":1,"sha":"...","size":297,"actor":"A","ticket":"T1","message":"initial","created_at":...},
              {"rev":2,"sha":"...","size":302,"actor":"A","ticket":"T1","message":"bias tweak","created_at":...}]}
```

### GET /diff?project=chip&path=amp/netlist.scs&a=1&b=2

Text revisions → unified diff; binary revisions → sha256/size summary.

```json
{"ok":true,"object":"amp/netlist.scs","a":1,"b":2,"kind":"text",
 "diff":"--- rev1\n+++ rev2\n@@ ..."}
```

For package objects, diff returns member sets instead:

```json
{"ok":true,"object":"amp/cv/amp_sch","a":1,"b":2,"kind":"package",
 "added":["layout.oa"],"removed":[],"changed":["netlist.scs"],
 "details":[{"path":"netlist.scs","kind":"text","diff":"..."}]}
```

## Branches and merge

### POST /branch

Create a branch starting from a copy of the base branch heads (`from` defaults to `main`).

```bash
curl -s -X POST localhost:3091/branch -H "X-Design-Token: $T" \
  -d '{"project":"chip","name":"feature-x","from":"main","actor":"A"}'
# {"ok":true,"branch":"feature-x","from":"main","objects":1}
```

Branch names are unique per project and cannot be `main`. A branch records its base heads
(`branch_bases`), which is what merge uses to tell "only the branch changed" from a conflict.

### GET /branches?project=chip

```json
{"ok":true,"project":"chip","branches":[
 {"name":"feature-x","base_branch":"main","status":"active","committed_objects":2}]}
```

### POST /branch/close

```bash
curl -s -X POST localhost:3091/branch/close -H "X-Design-Token: $T" \
  -d '{"project":"chip","name":"feature-x","status":"merged","actor":"A"}'
```

`status` is `merged` or `closed`; the branch and its revisions stay in the store.

### POST /merge/preview

Dry-run a merge. Nothing is written; conflicts include base/source/target shas and 3-way unified diffs.

```bash
curl -s -X POST localhost:3091/merge/preview -H "X-Design-Token: $T" \
  -d '{"project":"chip","source":"feature-x","target":"main"}'
# {"ok":true,"fast_forward":["amp/netlist.scs"],"skipped":[],"conflicts":[],"writable":true}

# with a conflict:
# {"ok":true,"writable":false,"conflicts":[
#   {"path":"amp/netlist.scs","base_sha":"...","source_sha":"...","target_sha":"...",
#    "diff_source_vs_base":"--- base\n+++ source\n...","diff_target_vs_base":"..."}]}
```

### POST /merge

Merge `source` into `target` (default `main`).

```bash
curl -s -X POST localhost:3091/merge -H "X-Design-Token: $T" \
  -d '{"project":"chip","source":"feature-x","target":"main","actor":"A","ticket":"T1","message":"merge"}'
# {"ok":true,"source":"feature-x","target":"main",
#  "merged":[{"path":"amp/netlist.scs","rev":6,"sha256":"...","mode":"fast-forward"}],
#  "skipped":[],"conflicts":[]}
```

- **fast-forward**: the target head still equals the branch base → new target revisions take the branch content.
- **conflict**: both the target and the branch changed the same object since the branch base → `409`
  with the conflicting paths and nothing is written. Pass `"strategy": "source"` to take the branch
  content anyway (`mode: "source-wins"`).
- Objects created only on the branch are added to the target when merged.

## Generations, verification and recovery

### GET /generations?project=chip

Milestone snapshots are the project's **generations**.

```json
{"ok":true,"project":"chip","generations":[
  {"snapshot":"exp1","branch":"main","created_at":1796890000.0,"actor":"A","objects":3}],
 "revisions":7,"latest_change":1796890000.0}
```

### GET /verify

Integrity and storage health.

```json
{"ok":true,"store":"/path/store","problems":[],"referenced_blobs":5,"hashed_sample":5,
 "missing_blobs":0,"corrupt_blobs":0,
 "counts":{"projects":1,"objects":1,"revisions":3,"snapshots":1,...}}
```

`ok` is false when the SQLite integrity check fails or a referenced blob is missing/corrupt.

### Backup and restore (local CLI, not HTTP)

Backup and restore operate on local files and belong to the CLI on the store host:

```bash
designctl backup --to /backups/2026-12-10-1     # consistent online backup + verification
designctl verify                                 # integrity + referenced blobs
designctl restore --from /backups/2026-12-10-1 --to /path/new-store [--force]
```

A backup contains `design.db`, `blobs/`, and `backup-manifest.json` (counts, db sha256, verification
report). Restore verifies the backup, copies it into the destination and verifies again; run it with
the service stopped. A backup can be restored into a fresh store after a disk loss or accidental
deletion.

### Rolling back to a generation

```bash
designctl generations chip
designctl rollback chip exp1 --mode commit          # main -> exp1 as new audited revisions
designctl rollback chip exp1 --mode commit --branch feature-x
designctl revert chip amp/netlist.scs 2             # one object to revision 2
```

## Evidence and review

### POST /evidence

Attach machine-checkable results to a ticket/project.

```bash
curl -s -X POST localhost:3091/evidence -H "X-Design-Token: $T" \
  -d '{"project":"chip","ticket":"T1","kind":"sim","actor":"A",
       "payload":{"job":"job-123","metrics":{"gain_db":60.2},"artifacts":["/path/raw"]}}'
# {"ok":true,"evidence_id":"ev-..."}
```

### GET /evidence?project=chip[&ticket=T1][&kind=sim][&limit=50]

```json
{"ok":true,"evidence":[{"id":"ev-...","ticket":"T1","project":"chip","kind":"sim",
 "payload":"{...}","actor":"A","created_at":...}]}
```

### GET /changes?project=chip[&since=<epoch>][&limit=100]

Recent revisions plus active leases:

```json
{"ok":true,"changes":[{"rev":2,"sha":"...","actor":"A","ticket":"T1","message":"...","path":"amp/netlist.scs","created_at":...}],
 "active_leases":[{"holder":"A","ticket":"T1","path":"amp/netlist.scs","expires_at":...}]}
```

### GET /context?project=chip

Compact state bundle intended for an LLM prompt:

```json
{"ok":true,"project":"chip","objects":[...],"active_leases":[...],
 "recent_snapshots":[...],"recent_evidence":[...],"hint":"acquire lease before editing; ..."}
```

### POST /signoff

Human approval/rejection of a snapshot. Agents must not call this on their own behalf.

```bash
curl -s -X POST localhost:3091/signoff -H "X-Design-Token: $T" \
  -d '{"project":"chip","snapshot":"exp1","actor":"human-syc","decision":"approved","note":"reviewed"}'
# {"ok":true,"signoff_id":"sig-..."}
```

Snapshot promotion gate: `{"require_gate": true}` refuses the snapshot unless a passing gate evidence
exists with a timestamp at or after the latest revision in the project.

### GET /status

```json
{"ok":true,"counts":{"projects":1,"blocks":1,"objects":3,"revisions":7,"snapshots":2,
 "evidence":4,"signoffs":1,"gates":1},"active_leases":0,"store_bytes":12345,"blob_files":9}
```

### POST /snapshot/diff

Compare two snapshots to see what a milestone changed (object level; package members expanded).

```bash
curl -s -X POST localhost:3091/snapshot/diff -H "X-Design-Token: $T" \
  -d '{"project":"chip","a":"exp1","b":"exp2"}'
# {"ok":true,"added":[...],"removed":[...],"changed":["amp/netlist.scs"],
#  "package_changes":[{"path":"amp/cv/amp_sch","added":["layout.oa"],"removed":[],"changed":["netlist.scs"]}]}
```

### POST /gc

Garbage-collect blobs not referenced by any revision/package manifest. Dry-run by default;
`{"dry_run": false}` deletes. Admin role required.

```bash
curl -s -X POST localhost:3091/gc -H "X-Design-Token: $T" -d '{"dry_run": true}'
# {"ok":true,"dry_run":true,"referenced_blobs":9,"garbage_blobs":0,"garbage_bytes":0,"removed":0}
```

### GET /review?project=chip

HTML page listing recent changes, snapshots and signoffs. Read-only; no token required on localhost
(put it behind an authenticated proxy otherwise).

### GET /audit?limit=100

```json
{"ok":true,"audit":[{"ts":...,"actor":"A","action":"checkin","target":"chip:amp/netlist.scs","detail":"{...}"}]}
```

### GET /health

```json
{"ok":true,"host":"127.0.0.1","port":3091,"store":"/.../store"}
```

## CLI → API mapping

| CLI | API |
|---|---|
| `designctl init` | `POST /project` |
| `designctl block` | `POST /block` |
| `designctl checkout` | `POST /checkout` (`--read`, `--rev N`) |
| `designctl checkout-many` | `POST /checkout` with `paths` |
| `designctl revert` | `POST /revert` |
| `designctl rollback` | `POST /rollback` |
| `designctl branch create/list/close` | `POST /branch`, `GET /branches`, `POST /branch/close` |
| `designctl merge` | `POST /merge` |
| `designctl generations` | `GET /generations` |
| `designctl verify` | `GET /verify` |
| `designctl backup` | local: consistent backup + verification |
| `designctl restore` | local: restore a backup (service stopped) |
| `designctl checkin` | `POST /checkin` |
| `designctl release` | `POST /lease/release` |
| `designctl manifest` | `GET /manifest` |
| `designctl snapshot` | `POST /snapshot` |
| `designctl snapshot-diff` | `POST /snapshot/diff` |
| `designctl renew` | `POST /lease/renew` |
| `designctl status` | `GET /status` |
| `designctl gc` | `POST /gc` |
| `designctl gate set/get` | `POST/GET /gate` |
| `designctl restore-snapshot` | `POST /restore` |
| `designctl history` | `GET /history` |
| `designctl diff` | `GET /diff` |
| `designctl evidence` | `POST /evidence` |
| `designctl changes` | `GET /changes` |
| `designctl context` | `GET /context` |
| `designctl signoff` | `POST /signoff` |
| `designctl audit` | `GET /audit` |

CLI configuration: `DESIGNCTL_URL`, `DESIGNCTL_TOKEN`, `DESIGNCTL_TOKEN_FILE`.
