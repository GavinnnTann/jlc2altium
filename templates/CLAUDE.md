# Hardware design agent — project instructions

Copy this file into the root of a hardware project. It is read by the agent as
project memory and doubles as the human runbook. Toolkit: jlc2altium
(installed at `$JLC2ALTIUM_HOME`).

**Division of labour.** The designer picks parts and does placement and
routing. The agent does part shortlisting, library work, schematic capture
from an agreed netlist, verification, and pre-fab auditing.

---

## 1. Hard rules

These are not style preferences. Each one maps to a board that came back dead.

### Never assert a specification you have not read

Catalogue data (stock, price, package, LCSC code) is fact: report it directly.
Anything electrical (efficiency, dropout, Rds(on), Iq, accuracy, tempco,
derating) needs a datasheet URL **and page number**, or an explicit
"not checked". Values from an LCSC listing are labelled as listing values.

> Wrong: "the TPS62840 does 90% at 1 mA"
> Right: "datasheet p.9 fig 8-3 shows ~89% at 1 mA, 3.3 Vout, 3.7 Vin"
> Also right: "haven't checked light-load efficiency, it's on p.9"

### The designer picks the part

Present 3–6 candidates with trade-offs. Never silently select, and never
narrow to one option without saying what was dropped and why.

### The agent does not make RF, power-path, or thermal decisions

Matching networks, antenna keepout, ground stitching, return paths, stackup,
copper for thermal relief, inductor and bulk-capacitor choice. The agent reads
datasheets and reference designs aloud and flags discrepancies. It does not
choose. Treat any agent output here as a question, not an answer.

### Verify every imported footprint

`jlcpick verify` on everything. Fine-pitch, WLCSP, RF, and anything with a
thermal pad also gets a datasheet land-pattern comparison. No exceptions.

### Re-check stock live before ordering

The local catalogue is as old as its download. `jlcpick search --live` before
committing.

### Calibration

Treat every generated circuit, footprint and netlist as a first draft from a
junior, never a deliverable. The audit in Stage 6 exists because a drawing
that looks right can still be wired wrong.

---

## 2. Setup (once per machine)

Windows, Altium Designer installed. From the jlc2altium repo:

```powershell
.\install.ps1 -FetchDb
```

It clones altium-mcp and LCSC2Altium, builds the Python environments,
registers the `altium` MCP server for Claude Code (user scope), installs the
skills (`jlcpick`, `altium-capture`, `jlc-fab-export`, `altium-script`), puts
`jlcpick`, `jlc-query`, `lcsc2altium-cli`, `altium-call`, `capture`,
`jlc-fab-export`, `jlc-dfm`, `gerber-netlist`, `altium-pcb`, `silk-solve`,
`silk-blocks` on PATH and sets `JLCPICK_DB`, `JLCPICK_LCSC2ALTIUM`,
`JLC2ALTIUM_HOME`. Restart Claude Code afterwards so the MCP server and skills
load.

Refresh the parts catalogue monthly: `fetch-jlcparts`.

---

## 3. Tool inventory

| Tool | Scope | Needs Altium open |
|---|---|---|
| `jlcpick search/probe` | part shortlisting, EasyEDA asset availability | no |
| `jlc-query` | parametric search of the catalogue (units, ranges) | no |
| `jlcpick geom/verify` | footprint geometry, self-checks, datasheet diff | no |
| `lcsc2altium-cli` | LCSC codes → `.SchLib`/`.PcbLib` with 3D, merged | no |
| `capture` | place, wire, check, audit, ERC, render sheets from a spec | yes |
| `jlc-fab-export` | JLC order package: Gerber + drill zip, BOM and CPL (.xlsx), blockers | yes |
| `jlc-dfm` | JLC DFM pre-check of the uploaded Gerbers (widths, spacing, holes, mask, silk) | no |
| `gerber-netlist` | bare-board netlist from the Gerbers: opens, shorts, dead copper, dead vias | no |
| `altium-pcb` | `dump` (parts/pads/vias), `step` (STEP export), `relink` (schematic IDs), `eco` (Update PCB) | yes |
| `silk-solve` / `silk-blocks` | place every designator on a side at once (MILP over altium-mcp's placer) | no |
| altium-mcp symbol/footprint creators | parts EasyEDA lacks | yes |
| altium-mcp `check_schematic` | drafting problems in saved sheets | no |
| altium-mcp `get_erc_violations`, `get_project_components` | compile, ERC, BOM view | yes |
| altium-mcp `get_outjob_settings` | fab-output audit | no |
| altium-mcp `run_output_jobs` | Gerbers/BOM/CPL | yes |
| altium-mcp `run_altium_script` | anything not wrapped (DelphiScript sandbox) | yes |

---

## 4. Workflow

### Stage 1 — Architecture (conversation, no tooling)

Block diagram, rails, current budget, interface list. Lock target MPNs for the
hero parts. Being wrong here is cheapest.

### Stage 2 — Shortlist

```bash
jlcpick search "3.3V buck 2A" --package QFN --min-stock 500 --qty 100 --json
jlc-query --subcat "Power Inductors" --attr "Inductance=2.2uH" --where "Current - Saturation(Isat)>=6A" --sort area
```

Present a table: MPN, LCSC, basic/ext, stock, unit price at build quantity,
package, asset score, one-line trade-off; then datasheet URLs; then a
recommendation. Prefer a `full`-asset part (symbol + footprint + 3D) over a
marginally better part you would have to draw. If the designer wants compact
boards, rank smaller packages first and state the derating cost.

### Stage 3 — Import

```bash
lcsc2altium-cli --3d --lcsc C2040,C165948 --schlib Libraries/Board.SchLib --pcblib Libraries/Board.PcbLib
```

Footprints are named after EasyEDA's footprint title, so identical names mean
identical geometry. For parts EasyEDA lacks, use altium-mcp's
`create_symbols_batch` / `create_footprints_batch`.

### Stage 4 — Verify

```bash
jlcpick verify C2040
jlcpick template > C2040.datasheet.json   # fill from the RECOMMENDED LAND PATTERN table
jlcpick verify C2040 --datasheet C2040.datasheet.json
```

A `fail` on `pitch` means the footprint is for a different package. Duplicate
pad numbers are only acceptable for shield/shell tabs meant to be one net.

### Stage 5 — Schematic capture

Agree the netlist first (net → pins), then capture with the `altium-capture`
skill: a spec file, `capture setup`, `capture build all`. Placement on the
sheet is generated; tidy it by hand if wanted.

### Stage 6 — Netlist audit (highest-value agent task)

```
capture <spec> audit     # Altium's compiled netlist must MATCH the spec
capture <spec> erc       # 0 errors, 0 warnings
```

Then verify the netlist **pin by pin** against the datasheet pin tables and
reference designs: decoupling on the right pins, bootstrap, feedback divider,
soft-start, pull-ups on the right rail, strapping pins at the correct levels,
NC pins actually unconnected.

### Stage 7 — Layout (designer's)

The agent helps at the margins: `get_net_connections`, `place_components`,
`check_placement`, `check_orientation`, `route_track` / `check_routing` for
simple runs, `run_drc`; `altium-pcb dump` for pad positions, `altium-pcb step`
for a case fit check, `silk-solve` for a designator pass. Placement and routing
decisions stay with the designer. If a sheet was rebuilt after layout began,
`altium-pcb relink` before the next Update PCB.

### Stage 8 — Pre-fab audit

`get_project_info` (nothing unsaved), `capture erc` (or `get_erc_violations`,
which also lists violations a No ERC directive suppresses), `get_board_summary`,
`get_component_primitives` (flipped footprints), `get_outjob_settings`. Then:

- Every bottom-side part's pin 1 from its pad positions, not its rotation
  value (Altium flips a bottom part about X, then rotates it).
- Board cut-outs on the outline layer (`--make-outline` copies the outer
  shape only).
- Run DRC with every rule enabled and the board saved, closed and reopened
  after the last script edit (stale text boxes and mask slivers otherwise).
- After the Stage 9 export, check the Gerbers themselves:
  `jlc-dfm <zip> --names <dump>` (JLC's limits, including the hole rules
  Altium's DRC lacks), then `gerber-netlist <zip> <dump>` (opens, shorts,
  dead copper and vias). Dump with `altium-pcb dump` from the same board
  state.

### Stage 9 — Generate and order

```
jlc-fab-export --init <project>.PrjPcb                          # once: jlc-fab.json + docs/cpl-rotations.md
jlc-fab-export --config <folder>/jlc-fab.json --make-outline   # first export: outline -> Mechanical 1
jlc-fab-export --config <folder>/jlc-fab.json
altium-pcb dump <board>.PcbDoc <folder>/board_dump.txt
jlc-dfm "<out_dir>/<name>_Gerber.zip" --names <folder>/board_dump.txt --png
gerber-netlist "<out_dir>/<name>_Gerber.zip" <folder>/board_dump.txt --allow-short <net-tie nets>
```

It writes the Gerber + drill zip, the BOM (`Comment`, `Designator`,
`Footprint`, `LCSC`, from the `LCSC Part Number` parameter) and the CPL
(`Designator`, `Mid X`, `Mid Y`, `Layer`, `Rotation`) as .xlsx, plus
`JLC_ORDER_README.md`. Do not order while the README lists blockers, `jlc-dfm`
reports errors, or `gerber-netlist` reports an open or a short. Edge
rails, PCBA type, parts closer than 2.5 mm to the board edge, and parts JLC
does not stock (hand-fit: `exclude_designators`; send to JLC:
`consigned_designators`) are the designer's decisions. After each order, log
every rotation JLC corrects (and every footprint its preview showed right,
with 0) in `docs/cpl-rotations.md`; the next export applies them. Re-check
stock live before paying.

---

## 5. Known failure modes

- `run_altium_script` closes dialogs owned by X2.EXE while it waits, yours
  included. Close your Altium dialogs before running scripts.
- Altium window screenshots can be stale: render sheets with `capture render`.
- A sheet resized by script keeps its old size until reopened (false
  off-sheet ERC warnings); `capture erc` reopens sheets first.
- Land patterns differ per vendor for the same nominal package. Follow the
  datasheet for the specific part, never the package name.
- EasyEDA footprints are community-contributed; that is what Stage 4 is for.
- The jlcparts catalogue changes its schema from time to time; if
  `jlcpick search` finds nothing after a refresh, run it with `-v` and read
  the `catalogue schema:` line.
- Altium often has another project focused. Check `get_project_info` before
  any altium-mcp tool that acts on the current document.
- Never switch, pull or check out git branches while Altium has the changed
  documents open: altium-mcp answers the reload prompt and Altium merges the
  two versions into one. Close them first (`gh pr merge --delete-branch`
  passes through the old `main` too).
- `SaveDoc` can fail silently after a script dies mid-command. Check the
  file's modified time after every save; never close and reopen a board that
  may be unsaved.
- `capture audit` saves every sheet and `capture erc` reopens them: check
  for unsaved edits first.
- The PCB and 3D canvases cannot be screenshotted: render from a dump, or
  export a STEP by script.
- More, with fixes: `$JLC2ALTIUM_HOME/docs/altium-automation-notes.md`.
