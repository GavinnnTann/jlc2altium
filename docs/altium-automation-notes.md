# Altium automation notes

Things that went wrong while driving Altium Designer 26.11 through
altium-mcp on a four-layer board, from library work to the JLC order, and
what to do instead. The skills point here. Each note cost at least one lost
edit, a wrong board or a stuck session.

## Documents, saving and git

- **Another project is often focused.** Tools that act on "the current
  document" act on whatever Altium has in front. Check `get_project_info`
  first. `capture` and `jlc-fab-export` name their project by path, but the
  interactive tools do not.
- **`SaveDoc` can fail without a word.** A script that dies mid-command
  leaves "a command is currently active", the next save is refused, and
  `run_altium_script` dismisses the prompt. Check the file's modified time
  after every save, and never close and reopen a board that may be unsaved:
  the reopen reverts it to the last good save. A lone
  `PCBServer.PostProcess` closes a command left open.
- **Never switch, pull or check out git branches under open Altium
  documents.** Altium asks whether to reload the changed files, altium-mcp
  answers the prompt, and `DoFileLoad` on an open document merges the old and
  new versions into one. The next `capture audit` saves the merge over the
  file.
  - Close the affected documents first (`Client.CloseDocument`).
  - If it happened anyway: close them, `git checkout --` the files, then
    re-run `capture audit` and `capture erc`.
  - `gh pr merge --delete-branch` does this too: it checks out the stale
    local `main` before fast-forwarding. Fast-forward local `main` to the
    branch tip first, or merge without `--delete-branch` and delete the
    branch afterwards.
- **Close a library in Altium before a tool rewrites it on disk**
  (`lcsc2altium-cli`, a generator script), then reopen it. Altium keeps its
  own copy of an open library.
- **A schematic rebuilt after layout loses its PCB links.** `capture build`
  re-places every part with a new unique ID, so the next Update PCB deletes
  and re-adds every footprint on that sheet. To recover, run
  `altium-pcb relink <board> <sheets>` before the ECO: it sets each schematic
  part's `UniqueId` (writable on `ISch_Component`) back to the PCB
  component's `SourceUniqueId`. Then read the ECO's change list before
  executing it.
- **Document paths are matched as text.** `GetPCBBoardByPath` and
  `GetDocumentByPath` return nil for `C:/x/board.PcbDoc` when Altium has
  `C:\x\board.PcbDoc` open. Pass Windows paths with backslashes.

## run_altium_script

- **`Exit` in the script body skips the sandbox's result.** The result is
  written after your code, so the tool reports "no result after N s" although
  the script ran. Use if/else.
- **It closes Altium dialogs while it waits**, including the user's. Ask
  before running scripts while someone is working in Altium.
- **Modal forms are not closed.** The ECO dialog (`WorkspaceManager:Compare`,
  ObjectKind=Project, Action=UpdateMe, PCB focused) is a form, not a message
  box, so the script waits until it times out. `altium-pcb eco` presses its
  buttons from outside with UI Automation; otherwise run the ECO by hand.
- **One `var` declaration per line.** The sandbox's lint reads
  `var A : X; B : Y;` on one line as undeclared variables.
- **Don't modify objects inside a board-iterator loop.** BeginModify/EndModify
  on vias inside the loop never finished. Collect the objects first, then
  change them after the loop.
- `TPolySegment.Create` hung a script (and left a command open, see
  `SaveDoc` above). Write `Seg := TPolySegment;` instead.
- The sandbox's lint refuses nested procedures with their own `var` block.
- `eRule_UnRoutedNet` is not declared in DelphiScript. The un-routed net
  rule's kind is `eRule_BrokenNets`.
- Deleting a few specific objects on a busy board: one spatial iterator per
  target (a small area around it, then match net, layer and coordinates, and
  stop unless exactly one object matches). A board iterator per target timed
  out.

## PCB objects

- **A board outline set by script needs two more calls.** After setting
  `BoardOutline` segments, call `BoardOutline.SetState_XSizeYSize` and
  `Board.UpdateBoardOutline`, or the board keeps its old bounds. The
  "Default Layer Stack Region" also keeps the old shape. Redraw it with
  `PCBServer.PCBContourFactory` and `Region.SetOutlineContour`.
- **Via tenting is a rule, not a via property.** Writing
  `Via.IsTenting_Top` does nothing. Add a Solder Mask Expansion rule scoped
  to vias with `SetState_IsTenting_Top/Bottom(True)`.
- **Change a placed part's pad mask or paste with a rule** scoped
  `InComponent('U1')`, not by writing the pad: writing
  `Pad.SolderMaskExpansion` raised a blank error and left the PCB command
  open. After a mask rule change, DRC can report stale slivers until the
  board is saved, closed and reopened.
- **A text's bounding box is computed when the text is added.** Moving it by
  script leaves the box (and DRC, and alignment) at the old place: remove the
  text, move it, add it again. Designators restyled by script keep stale
  boxes until the board is closed and reopened. Place them afterwards with
  altium-mcp `set_designator_positions`.
- **Bottom-side rotation is not the rotation seen from the component side.**
  Altium flips a bottom part about its X axis, then rotates it, so "bottom,
  rotation 180" only mirrors X. A connector placed from a plan that meant
  "180 seen from below" had every contact on the wrong pin. Check a bottom
  part's pin 1 from its pad positions, never from the rotation value.
- **Syncing thousands of copper objects in one script** stalled and left the
  PcbDoc unusable. Sync by difference (dump, diff, delete by index, add), and
  dump again after any repour: polygon pieces share the board iterator, so
  indices shift.

## DRC

- **Batch DRC stops at 500 violations.** For a full run, set
  `Rule.DRCEnabled := False` on the rules that do not fit the board yet,
  run, then re-enable them and save.
- **After `run_drc` the PcbDoc is not focused** (`GetCurrentPCBBoard` is
  nil). Use `GetPCBBoardByPath`, or `Client.OpenDocument` +
  `Client.ShowDocument`. DRC also marks the board modified: save before
  exporting.
- **Altium's rule set does not cover JLC's hole rules**: via hole to
  other-net copper 0.2 mm, NPTH to copper 0.2 mm, via hole to a pad hole
  0.45 mm (JLC capabilities, Drilling). `jlc-dfm` checks them on the
  Gerbers.
- **DRC passes, but are the Gerbers connected?** `gerber-netlist` rebuilds the
  netlist from the files and the pad dump. On one board it found 10 dead vias
  that both Altium's Net Antennae rule and a router's own check had missed: a
  via counts as a valid track end.
- A 0.15 mm hole reads 5.9055 mil, so a hole-size rule with a 0.15 mm minimum
  flags every one. Set the minimum to 5.9 mil.

## Views and 3D

- **The PCB and 3D canvases cannot be captured** (DirectX): `get_screenshot`
  returns an old GDI frame, and a copy of the window shows the canvas blank.
  Render from a component or copper dump instead (`altium-pcb dump`). For 3D,
  export a STEP by script (`altium-pcb step`): `PCBServer.Board3DModelExporter`
  + `ExportBoard3DModel(path, eBoard3DModelExportFormat_Step, Board, Project)`.
  - The STEP export drills no pad holes unless
    `SetState_IncludeElectricalPadHoles`, `...MechanicalPadHoles` and
    `...FreePadHoles` are all set.
  - The export marks the board modified.
- **A PcbLib cannot be screenshotted either.** Render footprint previews
  from `get_footprint_primitives`.
- altium-mcp's `view_silkscreen` does not draw board cut-outs (its placer
  does keep labels off them).

## altium-monkey

- Tracks carry both `layer` and `v7_layer_id`; Altium reads the V7 id first,
  so set both.
- A parsed footprint cannot gain primitives, and removing records is unsafe.
  Rebuild the footprint with a generator.
- After `add_embedded_3d_model`, set `standoff_height` explicitly: it is not
  inferred, and a body left at 0 can sit inside the board.
- To check a saved schematic's netlist without Altium (read-only, unlike
  `capture audit`):
  ```python
  import altium_monkey as am
  from altium_monkey.altium_netlist_compilation import compile_netlist
  from altium_monkey.altium_prjpcb import AltiumPrjPcb
  nl = compile_netlist([am.AltiumSchDoc(p) for p in sheets], AltiumPrjPcb(prjpcb))
  for net in nl.nets:
      print(net.name, sorted(f"{t.designator}.{t.pin}" for t in net.terminals))
  ```
  Compare pin groups, not net names: nets named by ports come out
  auto-named (`NetJ1_12`).
