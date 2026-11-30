"""PCB helpers for Altium through altium-mcp: dump, STEP export, schematic relink, ECO.

    altium-pcb dump   <board.PcbDoc> <out.txt>             parts, pads and vias, mm from the board origin
    altium-pcb step   <board.PcbDoc> <out.step> [--copper] board + every 3D body as a STEP assembly, no dialog
    altium-pcb relink <board.PcbDoc> <sheet.SchDoc> ...    give rebuilt sheets back the unique IDs the PCB links by
    altium-pcb eco    <board.PcbDoc> [--timeout 150]       Update PCB (Import Changes) and execute it

Altium must be running. Each command runs one DelphiScript through altium-mcp's run_altium_script (the same bridge
jlc-fab-export uses) and opens the board if it is not open yet.

dump: one line per object, the format jlc-dfm --names and gerber-netlist read (mm, Altium top view):
    C|designator|footprint|layer|x|y|rotation|bbox left|bbox bottom|bbox right|bbox top
    P|designator|pad|net|x|y|layer|shape|x size|y size|rotation|hole
    V|net|x|y|diameter|hole|low layer|high layer          (free vias)
  Pad layer 1 is top, 32 bottom, 74 multi-layer; shape 1 round/obround, 2 rectangle, 9 rounded rectangle; net "-" =
  no net. Dump again after any board change: the other tools assume the dump matches the files they check.

step: PCBServer.Board3DModelExporter, so no export dialog opens. Every pad hole is drilled (AllHoles alone drills
none: electrical, mechanical and free pad holes each have their own switch). Copper is left out unless --copper. The
export marks the board modified in Altium although nothing changed: save it before the next fab export.

relink: `capture build` (or any rebuild) re-places every part with a new unique ID, and the PCB links each footprint
to its schematic part by that ID (Component.SourceUniqueId). Run this after a rebuild once a PCB exists, BEFORE
Update PCB: every sheet part with a footprint of the same designator gets that footprint's ID back, so the ECO
changes only what really changed. New parts keep their IDs. The sheet is saved.

eco: starts altium_eco_watch.ps1 (UI Automation, Windows), then runs WorkspaceManager:Compare (ObjectKind=Project,
Action=UpdateMe) with the board focused. The Engineering Change Order dialog is a form the script sandbox cannot
close; the watcher presses "Execute Changes", then "Close", and logs what it saw. It executes EVERY change in the
dialog: run `capture audit` (or Design > Show Differences) first and only use it when the changes are the ones you
expect. Read the ECO log it prints.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "fab"))
from jlc_fab_export import pas, run_script  # noqa: E402  (altium-mcp bridge through tools/altium_call.py)

OPEN_BOARD = """    Board := PCBServer.GetPCBBoardByPath('{pcb}');
    if Board = nil then
    begin
        Client.ShowDocument(Client.OpenDocument('PCB', '{pcb}'));
        Board := PCBServer.GetPCBBoardByPath('{pcb}');
    end;
"""

DUMP_PAS = """var
    Board : IPCB_Board;
    It : IPCB_BoardIterator;
    Comp : IPCB_Component;
    GIt : IPCB_GroupIterator;
    Pad : IPCB_Pad;
    Via : IPCB_Via;
    R : TCoordRect;
    OX, OY : Integer;
    NetName : String;
    Lines : TStringList;
begin
""" + OPEN_BOARD + """    if Board = nil then
        ResultText := 'ERROR: could not open the board'
    else
    begin
        OX := Board.XOrigin; OY := Board.YOrigin;
        Lines := TStringList.Create;
        It := Board.BoardIterator_Create;
        It.AddFilter_ObjectSet(MkSet(eComponentObject));
        It.AddFilter_LayerSet(AllLayers);
        It.AddFilter_Method(eProcessAll);
        Comp := It.FirstPCBObject;
        while Comp <> nil do
        begin
            R := Comp.BoundingRectangleNoNameComment;
            Lines.Add('C|' + Comp.Name.Text + '|' + Comp.Pattern + '|' + IntToStr(Comp.Layer) + '|'
                + FloatToStr(CoordToMMs(Comp.X - OX)) + '|' + FloatToStr(CoordToMMs(Comp.Y - OY)) + '|'
                + FloatToStr(Comp.Rotation) + '|' + FloatToStr(CoordToMMs(R.Left - OX)) + '|'
                + FloatToStr(CoordToMMs(R.Bottom - OY)) + '|' + FloatToStr(CoordToMMs(R.Right - OX)) + '|'
                + FloatToStr(CoordToMMs(R.Top - OY)));
            GIt := Comp.GroupIterator_Create;
            GIt.AddFilter_ObjectSet(MkSet(ePadObject));
            Pad := GIt.FirstPCBObject;
            while Pad <> nil do
            begin
                if Pad.Net <> nil then NetName := Pad.Net.Name else NetName := '-';
                Lines.Add('P|' + Comp.Name.Text + '|' + Pad.Name + '|' + NetName + '|'
                    + FloatToStr(CoordToMMs(Pad.X - OX)) + '|' + FloatToStr(CoordToMMs(Pad.Y - OY)) + '|'
                    + IntToStr(Pad.Layer) + '|' + IntToStr(Pad.TopShape) + '|' + FloatToStr(CoordToMMs(Pad.TopXSize))
                    + '|' + FloatToStr(CoordToMMs(Pad.TopYSize)) + '|' + FloatToStr(Pad.Rotation) + '|'
                    + FloatToStr(CoordToMMs(Pad.HoleSize)));
                Pad := GIt.NextPCBObject;
            end;
            Comp.GroupIterator_Destroy(GIt);
            Comp := It.NextPCBObject;
        end;
        Board.BoardIterator_Destroy(It);
        It := Board.BoardIterator_Create;
        It.AddFilter_ObjectSet(MkSet(eViaObject));
        It.AddFilter_LayerSet(AllLayers);
        It.AddFilter_Method(eProcessAll);
        Via := It.FirstPCBObject;
        while Via <> nil do
        begin
            if Via.Net <> nil then NetName := Via.Net.Name else NetName := '-';
            Lines.Add('V|' + NetName + '|' + FloatToStr(CoordToMMs(Via.X - OX)) + '|'
                + FloatToStr(CoordToMMs(Via.Y - OY)) + '|' + FloatToStr(CoordToMMs(Via.Size)) + '|'
                + FloatToStr(CoordToMMs(Via.HoleSize)) + '|' + IntToStr(Via.LowLayer) + '|' + IntToStr(Via.HighLayer));
            Via := It.NextPCBObject;
        end;
        Board.BoardIterator_Destroy(It);
        Lines.SaveToFile('{out}');
        ResultText := 'lines ' + IntToStr(Lines.Count);
        Lines.Free;
    end;
end;
"""

STEP_PAS = """var
    Board : IPCB_Board;
    Ex : IPCB_Board3DModelExporter;
    Prj : IDispatch;
    I : Integer;
begin
""" + OPEN_BOARD + """    if Board = nil then
        ResultText := 'ERROR: could not open the board'
    else
    begin
        Prj := nil;
        for I := 0 to GetWorkspace.DM_ProjectCount - 1 do
            if GetWorkspace.DM_Projects(I).DM_GetDocumentFromPath('{pcb}') <> nil then
                Prj := GetWorkspace.DM_Projects(I);
        if Prj = nil then Prj := GetWorkspace.DM_FocusedProject;
        Ex := PCBServer.Board3DModelExporter;
        Ex.SetState_ExportComponentOptions(eBoard3DModelExportComponentOptions_AllComponents);
        Ex.SetState_ExportModelsOption(eBoard3DModelExportModelsOptions_AsStep);
        Ex.SetState_ExportCopperOption({copper});
        Ex.SetState_ExportHolesOption(eBoard3DModelExportHolesOptions_AllHoles);
        Ex.SetState_IncludeElectricalPadHoles(True);
        Ex.SetState_IncludeMechanicalPadHoles(True);
        Ex.SetState_IncludeFreePadHoles(True);
        Ex.SetState_ComponentSuffixType(eBoard3DModelExportComponentSuffix_None);
        Ex.ExportBoard3DModel('{out}', eBoard3DModelExportFormat_Step, Board, Prj);
        ResultText := 'exported';
    end;
end;
"""

RELINK_PAS = """var
    Doc : ISch_Document;
    It : ISch_Iterator;
    C : ISch_Component;
    Board : IPCB_Board;
    PC : IPCB_Component;
    Guard, I, Fixed, Same, Diff, NoPcb : Integer;
    Old, Missing : String;
    Comps : TInterfaceList;
begin
""" + OPEN_BOARD + """    Doc := OpenSchDoc('{sheet}');
    if (Board = nil) or (Doc = nil) then
        ResultText := 'ERROR: could not open the board or the sheet'
    else
    begin
        Comps := TInterfaceList.Create;
        It := Doc.SchIterator_Create;
        It.AddFilter_ObjectSet(MkSet(eSchComponent));
        C := It.FirstSchObject; Guard := 0;
        while (C <> nil) and (Guard < 5000) do
        begin
            Guard := Guard + 1;
            Comps.Add(C);               { collect first: changing objects inside the iterator loop is unsafe }
            C := It.NextSchObject;
        end;
        Doc.SchIterator_Destroy(It);
        Fixed := 0;
        SchServer.ProcessControl.PreProcess(Doc, '');
        for I := 0 to Comps.Count - 1 do
        begin
            C := Comps[I];
            PC := Board.GetPcbComponentByRefDes(C.Designator.Text);
            if PC <> nil then
            begin
                Old := PC.SourceUniqueId;
                Old := Copy(Old, Pos('\\', Old) + 1, 20);
                if (Old <> '') and (C.UniqueId <> Old) then
                begin
                    SchServer.RobotManager.SendMessage(C.I_ObjectAddress, c_BroadCast, SCHM_BeginModify, c_NoEventData);
                    C.UniqueId := Old;
                    SchServer.RobotManager.SendMessage(C.I_ObjectAddress, c_BroadCast, SCHM_EndModify, c_NoEventData);
                    Fixed := Fixed + 1;
                end;
            end;
        end;
        SchServer.ProcessControl.PostProcess(Doc, '');
        SaveDoc('{sheet}');
        Same := 0; Diff := 0; NoPcb := 0; Missing := '';
        for I := 0 to Comps.Count - 1 do
        begin
            C := Comps[I];
            PC := Board.GetPcbComponentByRefDes(C.Designator.Text);
            if PC = nil then begin NoPcb := NoPcb + 1; Missing := Missing + C.Designator.Text + ' '; end
            else if Pos(C.UniqueId, PC.SourceUniqueId) > 0 then Same := Same + 1
            else Diff := Diff + 1;
        end;
        ResultText := 'restored ' + IntToStr(Fixed) + ' | linked ' + IntToStr(Same) + ', different ' + IntToStr(Diff)
            + ', not on the PCB ' + IntToStr(NoPcb) + ': ' + Missing;
    end;
end;
"""

ECO_PAS = """var
    Board : IPCB_Board;
    Prj : IDispatch;
begin
    Prj := GetWorkspace.DM_OpenProject('{prj}', True);
""" + OPEN_BOARD + """    if (Board = nil) or (Prj = nil) then
        ResultText := 'ERROR: could not open the board'
    else
    begin
        Client.ShowDocument(Client.GetDocumentByPath('{pcb}'));
        ResetParameters;
        AddStringParameter('ObjectKind', 'Project');
        AddStringParameter('Action', 'UpdateMe');
        RunProcess('WorkspaceManager:Compare');
        ResultText := 'compare run; components on the board: '
            + IntToStr(Board.GetPrimitiveCounter.GetObjectCount(eComponentObject));
    end;
end;
"""


def _board(path: str) -> Path:
    p = Path(path).expanduser().resolve()
    if p.suffix.lower() != ".pcbdoc" or not p.is_file():
        raise SystemExit(f"not a PcbDoc: {p}")
    return p


def _project_of(pcb: Path) -> Path:
    """The .PrjPcb next to (or above) the board that lists it."""
    for folder in (pcb.parent, *list(pcb.parents)[1:3]):
        for prj in sorted(folder.glob("*.PrjPcb")):
            text = prj.read_text(encoding="utf-8", errors="replace").lower()
            if f"documentpath={os.path.relpath(pcb, prj.parent).lower()}" in text.replace("/", "\\"):
                return prj
    raise SystemExit(f"no .PrjPcb next to {pcb} lists it: open the project in Altium and add the board first")


def _check(result: str) -> str:
    if result.startswith("ERROR"):
        raise SystemExit(result)
    return result


def cmd_dump(a) -> int:
    pcb, out = _board(a.pcb), Path(a.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    r = _check(run_script(DUMP_PAS.replace("{pcb}", pas(pcb)).replace("{out}", pas(out)), timeout=a.timeout))
    if not out.is_file():
        raise SystemExit(f"Altium wrote no dump ({r})")
    kinds = {}
    for line in out.read_text(encoding="utf-8", errors="replace").splitlines():
        kinds[line[:1]] = kinds.get(line[:1], 0) + 1
    print(f"{out}: {kinds.get('C', 0)} parts, {kinds.get('P', 0)} pads, {kinds.get('V', 0)} vias")
    return 0


def cmd_step(a) -> int:
    pcb, out = _board(a.pcb), Path(a.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    before = out.stat().st_mtime if out.exists() else None
    copper = "eBoard3DModelExportCopperOptions_CopperAll" if a.copper else "eBoard3DModelExportCopperOptions_CopperNone"
    _check(run_script(STEP_PAS.replace("{pcb}", pas(pcb)).replace("{out}", pas(out)).replace("{copper}", copper),
                      timeout=a.timeout))
    if not out.is_file() or out.stat().st_mtime == before:
        raise SystemExit(f"Altium wrote no STEP file at {out}")
    print(f"{out}: {out.stat().st_size / 1e6:.1f} MB. Altium now marks the board modified (nothing changed): "
          "save it before the next fab export.")
    return 0


def cmd_relink(a) -> int:
    pcb = _board(a.pcb)
    for sheet in a.sheets:
        s = Path(sheet).expanduser().resolve()
        if not s.is_file():
            raise SystemExit(f"no such sheet: {s}")
        r = _check(run_script(RELINK_PAS.replace("{pcb}", pas(pcb)).replace("{sheet}", pas(s)), timeout=a.timeout))
        print(f"{s.name}: {r}")
    print("Now run Update PCB (altium-pcb eco, or Design > Update PCB Document) and read the change list.")
    return 0


def cmd_eco(a) -> int:
    pcb = _board(a.pcb)
    prj = _project_of(pcb)
    log = Path(os.environ.get("TEMP", tempfile.gettempdir())) / "altium_eco_watch.log"
    log.unlink(missing_ok=True)
    watcher = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                str(HERE / "altium_eco_watch.ps1"), "-TimeoutSec", str(a.timeout)])
    time.sleep(2)                       # let the watcher find Altium before the dialog opens
    try:
        r = _check(run_script(ECO_PAS.replace("{pcb}", pas(pcb)).replace("{prj}", pas(prj)), timeout=a.timeout + 60))
    finally:
        try:
            watcher.wait(timeout=a.timeout + 30)
        except subprocess.TimeoutExpired:
            watcher.kill()
    print(r)
    print(f"ECO watcher log ({log}):")
    print(log.read_text(encoding="utf-8-sig", errors="replace") if log.exists() else "  (no log: the watcher did not run)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="altium-pcb", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("dump", help="parts, pads and vias to a text file")
    p.add_argument("pcb")
    p.add_argument("out")
    p.add_argument("--timeout", type=int, default=300)
    p.set_defaults(fn=cmd_dump)
    p = sub.add_parser("step", help="STEP assembly of the board and its 3D bodies")
    p.add_argument("pcb")
    p.add_argument("out")
    p.add_argument("--copper", action="store_true", help="include copper (slower, much larger)")
    p.add_argument("--timeout", type=int, default=600)
    p.set_defaults(fn=cmd_step)
    p = sub.add_parser("relink", help="restore the unique IDs that link sheet parts to their footprints")
    p.add_argument("pcb")
    p.add_argument("sheets", nargs="+")
    p.add_argument("--timeout", type=int, default=300)
    p.set_defaults(fn=cmd_relink)
    p = sub.add_parser("eco", help="Update PCB and execute the change order (UI Automation)")
    p.add_argument("pcb")
    p.add_argument("--timeout", type=int, default=150, help="seconds the watcher waits for the dialog")
    p.set_defaults(fn=cmd_eco)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
