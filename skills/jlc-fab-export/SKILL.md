---
name: jlc-fab-export
description: Package an Altium PCB project for a JLCPCB board + assembly (PCBA) order in one step - Gerber RS-274X and NC drill zipped for upload, an Excel BOM with JLC/LCSC part numbers (Comment, Designator, Footprint, LCSC), an Excel CPL / pick-and-place file with rotations (Designator, Mid X, Mid Y, Layer, Rotation), and a README that lists blockers, edge-clearance and rotation warnings; then a JLC DFM pre-check of the Gerbers (jlc-dfm) and a bare-board netlist check (gerber-netlist: opens, shorts, dead vias). Use when asked to export, package or prepare fabrication / PCBA files for JLC, to make a JLC BOM or CPL, to DFM-check Gerbers against JLC's limits, or to check whether a board is ready to order.
---

# JLC fabrication + assembly package

Toolkit: the jlc2altium repo (`$JLC2ALTIUM_HOME`, set by `install.ps1`).
Script: `fab/jlc_fab_export.py`, on PATH as `jlc-fab-export`. Full reference:
`docs/jlc-fab-export.md`.

It reads the project open in Altium through the altium-mcp bridge and writes
everything JLC's order page asks for into one folder.

## Rules that come first

- If the project has a hardware `CLAUDE.md`, follow it.
- **Never upload or order.** Ordering is the designer's step on jlcpcb.com.
- **Report blockers as blockers.** Do not soften them. The script exits with
  status 2 and the README starts with NOT READY TO ORDER when there are any.
- **The designer decides the order-form questions:**
  - edge rails or a panel
  - PCBA type (Economic / Standard)
  - board thickness and finish
  - moving parts away from the board edge

  Present JLC's guidance (linked in the README) and the options.
- **Stock in the README is a dated snapshot.** Say so. Live stock is on
  JLC's BOM-matching page.

## Run it

Altium must be running with the project open. Check the user is not in an
Altium dialog first: `run_altium_script` closes them.

```powershell
jlc-fab-export --init MyBoard\MyBoard.PrjPcb                 # once: writes MyBoard\jlc-fab.json
jlc-fab-export --config MyBoard\jlc-fab.json --make-outline  # first export of a board
jlc-fab-export --config MyBoard\jlc-fab.json                 # every export after that
```

- **`--init`** writes `jlc-fab.json` next to the project. It also seeds
  `docs/cpl-rotations.md` in the hardware project's root (the nearest folder
  up with a `CLAUDE.md`).
- **`--make-outline`** copies the board shape onto Mechanical 1 as 0.1 mm
  tracks and arcs, which become the `.GM1` outline, then **saves the PCB**.
  Tell the user. It refuses to run if Mechanical 1 already has free tracks or
  arcs, or if any document is unsaved.
- **`--skip-gerbers`** writes the BOM, CPL and checks only.
- **`--drc`** also runs Altium's DRC. That writes a report and marks the
  violations on the board, so use it only when asked.
- **`--qty N`** sets the number of boards for the price column.

## Before you export

These caught a real board. More in `$JLC2ALTIUM_HOME/docs/altium-automation-notes.md`.

- **Save after DRC or a STEP export** (`altium-pcb step`). Both mark the board modified, and the
  outputs come from Altium's open documents. After `run_drc` the PcbDoc is
  also not focused (`GetCurrentPCBBoard` is nil): reopen and show it first.
- **Board cut-outs are not copied by `--make-outline`.** It draws the outer
  board shape only, so a cut-out (antenna notch, slot) is missing from the
  `.GM1`. Draw its contour on the outline layer yourself and check the
  outline Gerber.
- **Bottom-side parts: check pin 1 from the pads, not the rotation.** Altium
  flips a bottom part about its X axis and then rotates it ("bottom, 180"
  only mirrors X). A connector placed from the rotation value alone had every
  contact on the wrong pin. `altium-pcb dump` lists every pad's position.
- **Altium's rules do not cover JLC's hole rules**, and neither does this
  export: via hole to other-net copper 0.2 mm, NPTH to copper 0.2 mm, via hole
  to a pad hole 0.45 mm. `jlc-dfm` checks them (next section). Report what
  fails; do not change the board to fix it: that is the designer's layout.
- **Mask and tenting are rules.** Via tenting is a Solder Mask Expansion rule
  (writing `Via.IsTenting_Top` does nothing); a part's mask or paste change
  is a rule scoped `InComponent('X')`. After a mask rule change, save, close
  and reopen the board before trusting DRC's slivers.

## After you export: check the files themselves

The export checks the files against the board. Two more checks read the
Gerbers the way JLC will (reference: `$JLC2ALTIUM_HOME/docs/pcb-tools.md`):

```powershell
altium-pcb dump MyBoard\MyBoard.PcbDoc MyBoard\board_dump.txt     # pads and vias as text, Altium open
jlc-dfm <out_dir>\<name>_Gerber.zip --names MyBoard\board_dump.txt --png
gerber-netlist <out_dir>\<name>_Gerber.zip MyBoard\board_dump.txt --allow-short <net-tie nets>
```

- **`jlc-dfm`**: JLC's published limits on the upload (widths, spacing,
  edges, holes, rings, mask dams, silk). Exit 2 = errors.
  - Relay the counts by rule.
  - Read its "Files read" list: an unreadable or empty copper layer is
    flagged, never clean.
  - Ask the designer for the mask colour (`--mask-colour`) and whether the
    0.10 mm via drill applies.
- **`gerber-netlist`**: connectivity rebuilt from the Gerbers. It finds
  opens, shorts, dead copper and dead vias that DRC passes.
  - Net ties must be listed with `--allow-short`, or they read as shorts.
  - Before suggesting a dead via be deleted, check that its two track ends
    meet at its centre.

Dump again after any copper change: the dump and the Gerbers must be the same
board.

## What it writes (default `Project Outputs for <project>\JLC\`)

| File | Upload to |
|---|---|
| `<name>_Gerber.zip` | PCB order: copper, mask, paste, silk, `.GM1` outline, Excellon drill (plated, non-plated, slots) |
| `<name>_BOM_JLC.xlsx` | Assembly BOM: one row per LCSC part number, designators grouped |
| `<name>_CPL_JLC.xlsx` | Assembly CPL: pad-centre X/Y in mm from the board origin, Top/Bottom, rotation |
| `JLC_ORDER_README.md` | read first: blockers, checks, warnings, excluded parts, order-form decisions |

There are CSV copies of the BOM and CPL for diffs, and `gerber\` holds
Altium's raw output. The script adds `JLC Fabrication.OutJob` to the project
and rewrites it on every run, so change `fab/jlc_fab_export.py`, not the
OutJob.

## Reading the result

The script prints a JSON summary: `ready`, `blockers`, `warnings`, paths.
Relay it.

**Blockers:**
- unrouted connections
- schematic/PCB mismatch (ECO not run)
- a part to be placed with no LCSC number
- missing Gerber layers or drill file
- outline not matching the board
- copper outside the outline
- a plated hole or slot not on a copper pad (Gerber/drill units, format or
  origin disagree)

**Warnings:**
- parts closer than 2.5 mm to the edge. JLC's assembly T&C ask for 2.5 mm from
  component body to board edge; rails are the usual fix.
- unsaved documents
- bottom-side parts
- one part number with two comments
- silkscreen off the board

**Not placed by JLC.** These are listed with the reason:
- Component Kind "No BOM", net ties, graphical, jumpers
- a Comment containing `DNP`
- `exclude_designators` (hand-fitted parts)

**Consigned parts** (`consigned_designators` in `jlc-fab.json`) are parts the
designer sends JLC to place, typically a module JLC does not stock. They need
no LCSC code. They go into the CPL, and into the BOM with an empty LCSC column
and the Comment (put the MPN there) as the part name. The README shows them as
`consigned`, with a warning: ship them first (they land in "My Parts Lib"),
match each line by MPN on the BOM page, and check pin 1 in the preview.
Whether a part is consigned, hand-fitted or replaced by a stocked one is the
designer's call. A part with no LCSC code that is in neither list is a
blocker: say which of the three it needs, don't pick one.

**Rotations** are Altium's plus the corrections in `docs/cpl-rotations.md`.
Footprints not yet in that log are listed as unconfirmed. After an order, log
every correction JLC made in the placement preview, and every footprint that
came out right with `0`. The next export applies them.
