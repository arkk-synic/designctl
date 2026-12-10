# Agent integration

designctl is designed to be the **shared design-data substrate for a group of AI agents** working on one
chip project. This page describes a recommended workflow and a prompt you can paste into an agent's
system instructions.

## The contract

0. **Use a `writer` token.** Agents get `writer`; humans get `reviewer`; CI/observers get `reader`.
   Never reuse a human's reviewer token from an agent.
1. **One ticket = one unit of work.** An agent works under a ticket id. Use it as `ticket` in every
   API call, and in evidence.
1. **Choose the right checkout.** `mode=write` when you will edit; `mode=read` for inspection,
   review or parallel reading; `paths=[...]` to reserve several objects at once; `rev=N` to reopen a
   historical revision.
2. **Lease before any write.** Call `checkout` on the exact object you will edit. Never edit a file
   outside your ticket workspace, and never modify another agent's workspace.
3. **A `409` is normal.** It means someone else holds the lease or the revision moved on. Back off
   (a few seconds, with jitter), re-read the object with `history`/`context`, then retry.
4. **Check in with `base_rev`.** An unchanged check-in is a no-op and releases your lease — use it to
   close a checkout you no longer need.
5. **Roll back deliberately.** `revert` one object to an old revision (creates a new revision, never
   rewrites history). `rollback <snapshot> --mode commit` moves the whole project to a milestone; it
   requires all leases released (or `--force`). Record the snapshot name in your report.
6. **Check in with `base_rev`.** The revision you started from is the base. If check-in is rejected,
   re-read, re-apply your change if it still makes sense, and retry with the new base.
5. **Snapshot at milestones.** A milestone (first working simulation, layout complete, tape-out
   candidate) is a `snapshot`. Progress must be reproducible from a snapshot.
6. **Attach a change note.** Every check-in (and revert/rollback/merge) should carry a Markdown
   note using [examples/change-note-template.md](../examples/change-note-template.md): problem,
   requirement/ticket, what changed, why this way, how verified, remaining risks. Use
   `--note-file <path>` so the note is reviewable and stored with the revision.
7. **Evidence, not claims.** Every result you report must be attached with `evidence` (command, metrics,
   artifact paths, revision). Reviewers look at evidence.
7. **Humans sign.** Never call `signoff` as an agent. Sign-off is reserved for humans.
8. **Renew long leases.** A TTL default of 900 s is short for long regressions; call
   `POST /lease/renew` (or `designctl renew`) while working, before the lease expires.
9. **Do not fabricate state.** If `context`/`manifest` does not show an object or revision, it does not
   exist for the team. Ask or wait.

## Suggested loop

```
context(project)                      # what exists, what is leased, recent snapshots/evidence
  -> choose target object(s)
  -> checkout(project, path, actor, ticket)      # retry on 409 with backoff
  -> edit workspace file
  -> checkin(project, path, actor, ticket, base_rev, message)
  -> run simulation/verification (e.g. /chip service or EDA tool)
  -> evidence(project, ticket, kind, payload)     # bind metrics to revision
  -> if milestone: snapshot(project, name, actor)
  -> report: what changed, evidence, open questions
```

## Gate process requirements and notifications

- A project gate may require specific process fields (`version`, `process_code`, `options`,
  `corners_include`). Check-in fails if the project process does not match — do not bypass it; ask an
  admin to confirm the correct process.
- Gate failures, process mismatches, merge conflicts and signoffs create notifications
  (`GET /notifications`). Humans see them; agents should treat unread process/merge conflict events as
  work to resolve, not to silence.
- Backups run hourly via `designctl-backup.timer`; restoration remains a human/admin action.

## PDK is read-only and must be confirmed

- Never modify PDK/model/tech files, and never register or change a PDK — registration and project
  process confirmation are **admin-only** actions.
- Before simulating, read `process get <project>` and check: process name (code), **version**,
  `options` (metal stack, MIM cap, ...), `integrity.ok`. If any is missing or drifted, stop and ask for
  confirmation; do not guess.
- `checkin` is stamped with that binding. A PDK drift (`409`) means the files changed since confirmation
  — re-confirm with an admin; `force_pdk=true` only if explicitly decided and explained in the note.

## Process (PDK) is per project

- Before any sim, read the project process: `designctl process get <project>`. Do not assume a PDK.
- The project binding is stamped into every new revision automatically. Only override it
  (`checkin process={...}`) when the run deliberately uses a different process (e.g., a cross-process
  comparison) — and say so in the change note.
- Snapshots capture the process; a result from an old revision keeps its original process even after
  the project moves to a new PDK version.
- If the model file is on the host, its sha256 is recorded for provenance. Never edit PDK/model files
  under the store.

## Library discipline (analog)

- **circuit**: design agents only. Schematics/layouts/symbols/extracted views; never put testbench or
  sim config here.
- **tb**: verification agents. Testbenches/stimuli/checkers. A tb revision may reference circuit
  revisions (`refs`) but the circuit must never reference a tb.
- **sim**: run agents. Simulation decks and corner configs. A sim check-in **must** pin the circuit and
  tb revisions it ran against (`refs`), and its results go to `/evidence`. Do not store large raw
  results in the store; reference artifact paths.
- Create libraries once per project (`library create ... --kind circuit|tb|sim`), then use
  `--library` on checkout for new objects and `manifest --library` to review one library at a time.
- A milestone snapshot covers all libraries in one manifest; back up after the snapshot.

## Two agents, one file

1. **Same object, same branch**: the write lease serializes you. On `409` you can
   - `checkout ... --wait N` to block-retry (preferred for short waits),
   - take a `mode=read` checkout for reading/review,
   - or ask for a branch (`branch create ...`) and work there.
   Never spin in a tight retry loop; never try to bypass a lease.
2. **One file split between two agents**: do not work one path from two places. Split the work by
   object/block whenever possible. If unavoidable, give each agent its own branch, then merge.
3. **Merge conflicts**: always run `merge --preview` first; it returns 3-way diffs for conflicting
   objects. Pick a resolution (revert one side, rollback, re-apply on one branch, or explicitly
   `--strategy source` with human approval). A real merge writes nothing when there are conflicts.
4. **Dead holder**: ask the human/admin to run `lease takeover`; do not wait forever and do not edit
   outside a lease.

## Durability and recovery

- The store is crash-safe (SQLite WAL + synchronous=FULL). You do not need to do anything after a
  crash; agents resume from `GET /context`.
- **Backup before risky batches.** A human (or a trusted admin agent) should run
  `designctl backup --to <dir>` before large multi-agent work and after each milestone snapshot.
- **Recovery ladder**: wrong edit on one object → `revert`; wrong project state → `rollback` to the last
  good snapshot; store damaged/deleted → stop the service and `designctl restore --from <backup>
  --to <store>`; check health with `designctl verify`.
- Agents must never run restore or delete store files; that is a human/admin action.

## Branches

- Do risky or long experiments on a **feature branch**: `branch create <project> feature-x --from main`,
  then `checkout ... --branch feature-x`, `checkin ... --branch feature-x`.
- Main is untouched until you merge. Leases are per (object, branch), so main work can continue in parallel.
- Merge with `merge <project> feature-x --target main`. Fast-forward means main had not changed that
  object; a `409 merge conflicts` means both sides changed the same object — report it to a human (or use
  `--strategy source` only when explicitly asked to take the branch content).
- Snapshot a branch before merging (`snapshot ... --branch feature-x`) so the merge can be rolled back.
- Close the branch with `branch close <project> feature-x --status merged` after a successful merge.

## Packages and gates

- A cellview or other multi-file object is a **package**: checkout the directory, edit members, check
  in once. The revision is atomic; `diff` shows added/removed/changed members; `restore` verifies every
  member hash.
- If the project has a **gate**, check-in runs it automatically. A gate must print one JSON line
  (`{"pass": ..., "metrics": ...}`); a failure means no revision is created. Treat gate evidence as
  part of your report, and never claim "verified" without it.
- Milestone snapshots can be promoted with `--require-gate`, which enforces a passing gate after the
  latest change.

## Conflict handling pseudo-code

```python
def with_lease(project, path, actor, ticket, edit_fn, base_attempts=3):
    for attempt in range(base_attempts):
        r = api.checkout(project=project, path=path, actor=actor, ticket=ticket)
        if r.get("ok"):
            edit_fn(r["workspace_file"])
            c = api.checkin(project=project, path=path, actor=actor, ticket=ticket,
                            base_rev=r["rev"], message="...")
            if c.get("ok"):
                return c
            if c.get("http") != 409:
                raise RuntimeError(c)
        else:
            if r.get("http") != 409:
                raise RuntimeError(r)
            time.sleep(2 + random.random() * 3)
    raise RuntimeError("could not acquire lease / check in after retries")
```

## Evidence schema (recommended)

```json
{
  "project": "chip",
  "ticket": "T-123",
  "kind": "sim",
  "actor": "agent-A",
  "payload": {
    "revision": {"object": "amp/netlist.scs", "rev": 2, "sha256": "..."},
    "command": "spectre -format nutascii ...",
    "tool": {"name": "spectre", "version": "..."},
    "inputs": {"pdk": "...", "corner": "tt"},
    "metrics": {"gain_db_dc": 60.2, "ugf_hz": 1250000, "pm_deg": 61.0},
    "specs": {"gain_db_dc": ">=60", "pass": true},
    "artifacts": ["/abs/path/spectre.log", "/abs/path/raw"]
  }
}
```

## Prompt snippet (paste into an agent's system instructions)

```
You are an IC design agent working under ticket <TICKET> in project <PROJECT>.
Design data is managed by designctl at http://127.0.0.1:3091 (CLI: designctl, JSON output).

Rules:
1. Before editing any design object, acquire a lease with `designctl checkout <PROJECT> <PATH>
   --actor <AGENT> --ticket <TICKET>`. Never edit another agent's workspace or bypass a lease.
2. Check in with `--base <rev>` using the revision returned by checkout. On HTTP 409
   (lease conflict or stale base), back off, re-read (history/context), and retry; do not force.
3. After simulations/checks, attach results as evidence with the ticket, command, tool
   versions, metrics, and artifact paths.
4. Create snapshots at milestones (`designctl snapshot <PROJECT> <NAME> --actor <AGENT>`).
5. Never sign off; sign-off belongs to humans. Report blockers instead of inventing results.
6. Use `designctl context <PROJECT>` to get the machine-readable project state before planning.
```

## Multi-agent packing

- **Scale agents, not objects**: keep the number of agents reasonable relative to the number of
  independent objects. Leases serialize writers, so N agents on one object is wasted effort.
- **Partition by block**: assign each agent a block (or a set of cells) and keep the write scopes
  disjoint. Use `ticket` names that encode the block.
- **Evidence is the bottleneck**: reviewers can only approve what has evidence. Plan verification
  before implementation.
