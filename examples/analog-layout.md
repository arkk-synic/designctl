# Analog project layout: circuit / tb / sim

A recommended three-library split for analog/mixed-signal work. The rule is a one-way dependency:
**circuit ← tb ← sim**. A circuit never references a testbench; a testbench never references a sim
config; a sim config references the exact circuit and testbench revisions it ran against.

```text
project: chip
├── library: circuit            (design under test)
│   ├── amp/amp_sch             # cellview package (schematic + symbol + extracted views)
│   ├── amp/amp_lay             # layout package
│   └── bias/bias_gen           # another block
├── library: tb                 (testbenches / stimuli / checkers)
│   ├── amp/ac_tb               # ac testbench for amp
│   ├── amp/tran_tb             # transient testbench
│   └── common/stimuli          # shared sources, loads, measurement blocks
└── library: sim                (simulation configuration + run records)
    ├── amp/tt_27c_ac           # deck/corner config for amp ac @ tt, 27C
    ├── amp/ff_125c_ac          # another corner
    └── amp/mc_bias             # Monte-Carlo setup
```

## Process / PDK binding

The PDK is a **read-only, confirmed input**. Register it once as admin (with allowed options such as
metal stack and MIM capacitor), then bind the project process to a specific version and option set:

```bash
designctl pdk register tsmc180bcd_gen2 v1p6b --root /home/syc/pdk/tsmc180bcd_gen2 \
  --files=/home/syc/pdk/tsmc180bcd_gen2/v1p6b/models/spectre/c018bcd_gen2_v1d6.scs \
  --option metal_stack=1P5M,1P6M --option mim_cap=MIM_1fF,MIM_2fF

designctl process set chip --name tsmc180bcd_gen2 --version v1p6b --process-code T18BCD \
  --option metal_stack=1P6M --option mim_cap=MIM_2fF --corners tt,ff,ss
```

`process get` must show the version, options and `integrity.ok`. If PDK files change, check-in is
blocked until the process is re-confirmed.

Every new revision is stamped with the project process (`process` in the revision; visible via
`designctl note`), and every snapshot captures it. Changing the process affects new revisions only.
A sim revision may override the process explicitly for cross-process comparisons — record why in its
change note.

## What belongs where

| Library | Put here | Do not put here |
|---|---|---|
| **circuit** | schematics, layouts, symbols, extracted views, design netlists, design-specific models | testbench stimuli, corner lists, sim decks, result dumps |
| **tb** | testbenches, stimuli, loads, measurement/checker code, verification harnesses | design changes, corner/run configuration, results |
| **sim** | simulation decks/configs (corner, temperature, analyses), analysis setup, run manifests | design or testbench edits; large raw results (store those as evidence artifacts) |

## Traceability: pin what you ran

A sim check-in records the circuit and testbench revisions it depends on:

```bash
designctl checkout chip sim/amp/tt_27c_ac --actor A --ticket T1 --create --library sim
# write the sim deck, then:
designctl checkin chip sim/amp/tt_27c_ac --actor A --ticket T1 --base 0 \
  -m "ac tt 27C" \
  --ref circuit/amp/amp_sch@7 --ref tb/amp/ac_tb@3 \
  --note-file notes/sim-ac-tt.md
```

The note and the refs together answer: *which design, which testbench, which deck, which corner,
and how was it verified*. `designctl note` returns the refs; `/history --notes` lists them.

## Workflow

1. Create the three libraries once per project (`library create ... --kind ...`).
2. Design agents work in **circuit**; verification agents in **tb**; run/sim agents in **sim**.
3. A testbench check-in may reference circuit revisions (refs optional but recommended).
4. A sim check-in **must** reference the circuit + tb revisions it used.
5. After running, attach metrics/artifacts as `/evidence` on the sim ticket.
6. Snapshot milestones (all libraries in one manifest) and back up.
7. Long experiments: branch (`branch create`) instead of touching mainline sim history.
