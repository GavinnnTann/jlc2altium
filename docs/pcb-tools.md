# PCB tools: DFM pre-check, Gerber netlist, Altium helpers, silkscreen

Tools for the stretch between a placed board and a JLC order. They came out
of a four-layer board taken from schematic to order with jlc2altium, and each
one answers a question the Altium checks alone did not.

| Command | Question it answers | Needs Altium |
|---|---|---|
| `jlc-dfm` | Do the files I upload meet JLC's published limits? | no |
| `gerber-netlist` | Do the Gerbers connect what the design connects, and nothing else? | no (needs a dump) |
| `altium-pcb dump` | Pads, vias and parts as text, for the two above | yes |
| `altium-pcb step` | A STEP of the board and its bodies, without the export dialog | yes |
| `altium-pcb relink` | A sheet was rebuilt after layout: how do I keep my placement? | yes |
| `altium-pcb eco` | Run Update PCB from a script | yes |
| `silk-solve`, `silk-blocks` | Place every designator at once on a dense board | no (needs altium-mcp's snapshot) |

`install.ps1` puts all of them on PATH and installs what they need
(gerbonara, shapely, scipy, numpy, matplotlib) in the tools environment.

## A typical run before an order

```powershell
jlc-fab-export --config MyBoard\jlc-fab.json                         # Gerbers, BOM, CPL
altium-pcb dump MyBoard\MyBoard.PcbDoc MyBoard\board_dump.txt         # parts, pads, vias
$zip = "MyBoard\Project Outputs for MyBoard\JLC\MyBoard_Gerber.zip"
jlc-dfm $zip --names MyBoard\board_dump.txt --png                     # JLC limits
gerber-netlist $zip MyBoard\board_dump.txt --allow-short GND,AGND     # opens, shorts, dead copper
```

Dump the board again after any copper change: the dump and the Gerbers must
describe the same board.

## jlc-dfm: JLC DFM pre-check on the Gerbers

JLC's own DFM check (the order page, JLCDFM) is closed source. `jlc-dfm`
checks the files you actually upload against the limits on JLC's
[Rigid PCB Capabilities](https://jlcpcb.com/capabilities/pcb-capabilities)
page (multilayer, 1 oz outer copper). Each limit in `fab/jlc_dfm.py` quotes
the row it comes from. It is a pre-check: JLC's tool decides.

```powershell
jlc-dfm <gerber folder or .zip> [--out <folder>] [--names <dump.txt>] [--mask-colour green] [--min-via-drill 0.15] [--png]
```

It checks:

- **Copper:**
  - track width and spacing;
  - pad to track, SMD pad to pad;
  - copper to the board edge and the cut-outs.
- **Holes:**
  - drill sizes and annular rings;
  - hole-to-hole spacing;
  - via hole to other-net copper, PTH and NPTH to copper. These are the rules
    Altium's rule set does not have.
- **Solder mask:** mask dams (`--mask-colour`: black and white need 0.13 mm,
  the other colours 0.10), and mask openings shared by two pads.
- **Silkscreen:** line width and distance to pads.
- **Board:** outline size, inner corners of cut-outs, via-in-pad.

Gerbers carry no nets, so two pieces of copper that are not joined yet count
as two "nets". `--names` (an `altium-pcb dump` file) names the parts and nets
in the report and marks same-net pairs as notes, not errors.

Output, next to the input or in `--out`:

| File | Contents |
|---|---|
| `jlc_dfm_report.md` | the files read, then one table row per rule and every finding with its coordinates |
| `jlc_dfm_report.json` | the same, for scripts |
| `jlc_dfm_report.png` | with `--png`: both sides with the findings circled |

Exit status: 0 clean, 1 warnings only, 2 errors. **Read the "Files read"
list:**

- a layer it could not parse is reported as an error (`file_not_read`);
- a copper layer that reads as empty is a warning (`empty_layer`).

Neither is ever reported as a clean layer. A parser bug once made every copper
layer unreadable while the report said 0 errors.

Layers are found by Altium extension (GTL, G1.., GBL, GTS, GTO, GTP, GM1/GKO,
...), KiCad names (F_Cu, In1_Cu, Edge_Cuts, ...) or Gerber X2 attributes, and
drill files by .TXT/.DRL/.XLN with their plated/non-plated type.

## gerber-netlist: bare-board netlist from the Gerbers

```powershell
gerber-netlist <gerber folder or .zip> <dump.txt> [--allow-short GND,AGND]
```

It rebuilds the board's connectivity the way a fab's netlist extraction does:

1. Each copper layer is split into connected pieces.
2. Every plated hole joins the pieces it touches.
3. Each pad from the dump is put on the piece under its centre: top pads on
   the top layer, bottom pads on the bottom layer, through-hole pads on all
   layers.

So it catches what is in the files but not in the design, and the reverse:

- **opens:** a net whose pads sit on two or more pieces;
- **shorts:** a piece carrying two nets. List real net ties with
  `--allow-short`;
- no-connect pads touching another pad's copper, and pads with no copper
  under them;
- **dead copper:** islands that reach no pad (an NPTH pad's drilled-away
  flash shows here too);
- **dead vias:** a via is live while at least two of its layers lead to a pad
  or another live via. It also lists dead branches, the copper reached only
  through dead vias;
- the smallest gaps between different nets, per layer.

Before deleting a dead via, check that its two track ends meet at its
centre. On one board, three dead vias each carried their layer's track
through their own pad, and deleting them would have opened the track.

Any layer count works: copper layers are found as `jlc-dfm` finds them and
named L1 (top) to Ln (bottom). Exit status: 0 clean, 1 findings.

## altium-pcb: helpers that run inside Altium

Each subcommand runs one DelphiScript through altium-mcp, the same bridge
`jlc-fab-export` uses, and opens the board if it is not open.

```powershell
altium-pcb dump   <board.PcbDoc> <out.txt>
altium-pcb step   <board.PcbDoc> <out.step> [--copper]
altium-pcb relink <board.PcbDoc> <sheet.SchDoc> [...]
altium-pcb eco    <board.PcbDoc> [--timeout 150]
```

- **`dump`**: one line per part (`C|`), pad (`P|`) and free via (`V|`), in mm
  from the board origin, Altium top view. The full format is in
  `tools/altium_pcb.py`. `jlc-dfm --names`, `gerber-netlist` and
  `silk-solve --vias` read it. It is also the way to check a bottom-side
  part's pin 1: read its pad positions, not its rotation.
- **`step`**: a STEP assembly of the board and every 3D body, through
  `PCBServer.Board3DModelExporter`, so no dialog opens. Every pad hole is
  drilled. Copper is left out unless `--copper`.
  - Use it to check the board in a case, since Altium's PCB and 3D views
    cannot be screenshotted.
  - Altium marks the board modified afterwards although nothing changed:
    save it before the next fab export.
- **`relink`**: rebuilding a sheet (`capture build`) gives every part a new
  unique ID. The PCB links each footprint to its schematic part by that ID, so
  the next Update PCB would delete and re-add every footprint on the sheet.
  - Run `relink` after the rebuild and before Update PCB. Each part with a
    footprint of the same designator gets that footprint's ID back.
  - New parts keep theirs.
  - The sheet is saved.
- **`eco`**: runs Update PCB (Import Changes) for the board's project. The
  Engineering Change Order dialog is a form the script sandbox cannot close,
  so `tools/altium_eco_watch.ps1` presses Execute Changes and Close through
  Windows UI Automation and logs what it saw.
  - **It executes every change in the dialog.** Run `capture audit` (or
    Design > Show Differences) first, and use it only when the changes are the
    ones you expect.
  - Read the log it prints.

Close your own Altium dialogs before running any of these:
`run_altium_script` closes them while it waits.

## silk-solve and silk-blocks: designators, all at once

Placing designators one at a time on a dense board paints you into a corner.
`silk-solve` gets every legal spot for every designator on one side from
altium-mcp's own silkscreen placer (silk, mask, edge, cut-outs, bodies,
readability). Then one MILP (scipy's HiGHS) picks a spot per designator, with
three rules:

- no two labels closer than the silk rule;
- no label that reads as a neighbour's;
- ICs, connectors, switches, LEDs and antennas placed first.

It re-checks the result with altium-mcp's own `evaluate`.

```powershell
# refresh altium-mcp's snapshot first: check_silkscreen (or view_silkscreen with refresh)
silk-solve T top.json [--zones zones.json] [--vias board_dump.txt] [--exclude J1,U2]
silk-blocks top.json top_blocks.json [--groups groups.json]
```

- Apply `top.json` with altium-mcp's `set_designator_positions` (x, y in
  mils, rotation).
- Designators with no spot go to `silk-blocks`. It plans label blocks (a row
  of labels with leader lines or an index) for them, with a second MILP. Apply
  those with `get_label_block_options` + `place_label_block`.
- `--zones`: areas no label may touch.
- `--vias`: a via hole under a label adds `--via-cost`.

On a 97-part four-layer board, `silk-solve` placed all 69 top-side
designators with no rule problem in a few seconds.

After moving designators by script, save, close and reopen the board before
trusting DRC (stale text boxes). altium-mcp's `view_silkscreen` does not draw
board cut-outs, though its placer keeps labels off them: look at the result
with the cut-outs in mind.
