"""Offline tests of jlc_dfm (JLC DFM pre-check) and gerber_netlist (bare-board netlist).

No Altium or network. The board is a synthetic 10 x 10 mm two-layer set: two 0.15 mm tracks 0.05 mm apart on top,
a 0.10 mm via (JLC's minimum is 0.15), and an Altium-style pad/via dump for the netlist check.
"""

import contextlib
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gerber_netlist as N  # noqa: E402
import jlc_dfm as J  # noqa: E402


def gbr(*body: str) -> str:
    return "%FSLAX46Y46*%\n%MOMM*%\n" + "".join(body) + "M02*\n"


def xy(x: float, y: float) -> str:
    return f"X{round(x * 1e6)}Y{round(y * 1e6)}"


TOP = gbr("%ADD10C,0.150000*%\n%ADD11C,0.300000*%\n",
          "D10*\n", xy(1, 5), "D02*\n", xy(9, 5), "D01*\n",          # track A
          xy(1, 5.2), "D02*\n", xy(9, 5.2), "D01*\n",                  # track B, 0.05 mm from A
          "D11*\n", xy(5, 8), "D03*\n")                                # via pad
BOTTOM = gbr("%ADD11C,0.300000*%\n", "D11*\n", xy(5, 8), "D03*\n")
OUTLINE = gbr("%ADD10C,0.100000*%\n", "D10*\n", xy(0, 0), "D02*\n", xy(10, 0), "D01*\n", xy(10, 10), "D01*\n",
              xy(0, 10), "D01*\n", xy(0, 0), "D01*\n")
DRILL = "M48\n;TYPE=PLATED\nMETRIC,TZ,000.000\nT01C0.100\n%\nG90\nG05\nT01\nX5.0Y8.0\nM30\n"


def board(folder: Path, top: str = TOP) -> Path:
    for ext, text in (("GTL", top), ("GBL", BOTTOM), ("GM1", OUTLINE), ("TXT", DRILL)):
        (folder / f"demo.{ext}").write_text(text, encoding="ascii")
    return folder


def dump(folder: Path, extra: str = "") -> Path:
    p = folder / "dump.txt"
    p.write_text("C|R1|R0402|1|5|5|0|1|4.9|9|5.1\n"
                 "P|R1|1|NETA|1|5|1|1|0.15|0.15|0|0\n"
                 "P|R1|2|NETA|9|5|1|1|0.15|0.15|0|0\n"
                 "P|R2|1|NETB|1|5.2|1|1|0.15|0.15|0|0\n"
                 "P|R2|2|NETB|9|5.2|1|1|0.15|0.15|0|0\n" + extra +
                 "V|NETC|5|8|0.3|0.1|1|32\n", encoding="utf-8")
    return p


def run_quiet(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = fn(*args)
    return code, out.getvalue()


# --------------------------------------------------------------- jlc_dfm

def test_two_layer_set_is_read_with_its_outline_and_drill():
    with tempfile.TemporaryDirectory() as td:
        layers, holes, outline, n_cuts, notes, _ = J.load_set(board(Path(td)))
        roles = sorted((l.role, l.side) for l in layers)
        assert roles == [("copper", "bottom"), ("copper", "top")], roles
        assert len(holes) == 1 and abs(holes[0].d - 0.10) < 1e-6 and holes[0].plated
        assert outline is not None and abs(outline.area - 100.0) < 0.01 and n_cuts == 0


def test_spacing_and_via_drill_below_jlc_minimum_are_errors():
    with tempfile.TemporaryDirectory() as td:
        layers, holes, outline, n_cuts, notes, _ = J.load_set(board(Path(td)))
        found = J.Checker(layers, outline, n_cuts, holes, J.Names(None), "green", 0.15).run()
        errors = {f.rule for f in found if f.severity == "error"}
        assert {"spacing", "via_drill"} <= errors, sorted(errors)
        gap = min(f.value for f in found if f.rule == "spacing" and f.severity == "error")
        assert abs(gap - 0.05) < 0.002, gap


def test_main_writes_the_report_and_exits_2_on_errors():
    with tempfile.TemporaryDirectory() as td:
        (Path(td) / "g").mkdir()
        src, out = board(Path(td) / "g"), Path(td) / "out"
        code, text = run_quiet(J.main, [str(src), "--out", str(out)])
        assert code == 2, text
        md = (out / "jlc_dfm_report.md").read_text(encoding="utf-8")
        assert "spacing" in md and "via_drill" in md and (out / "jlc_dfm_report.json").is_file()


def test_a_layer_that_cannot_be_read_is_an_error_not_a_clean_layer():
    with tempfile.TemporaryDirectory() as td:
        src = board(Path(td), top=gbr("D10*\n", xy(1, 1), "D03*\n"))          # aperture D10 never defined
        code, _ = run_quiet(J.main, [str(src), "--out", str(Path(td) / "out")])
        md = (Path(td) / "out" / "jlc_dfm_report.md").read_text(encoding="utf-8")
        assert code == 2 and "file_not_read" in md, md[:600]


def test_a_copper_layer_that_reads_as_empty_is_a_warning():
    with tempfile.TemporaryDirectory() as td:
        src = board(Path(td), top="this is not a gerber file\n")           # gerbonara reads this as an empty layer
        _, _ = run_quiet(J.main, [str(src), "--out", str(Path(td) / "out")])
        md = (Path(td) / "out" / "jlc_dfm_report.md").read_text(encoding="utf-8")
        assert "| warning | empty_layer | 1 |" in md, md[:600]


# --------------------------------------------------------------- gerber_netlist

def test_netlist_two_layer_board_is_clean():
    with tempfile.TemporaryDirectory() as td:
        src = board(Path(td))
        code, text = run_quiet(N.main, [str(src), str(dump(Path(td)))])
        assert N.LAYERS == ["L1", "L2"], N.LAYERS
        assert code == 0 and "opens: 0" in text and "CLEAN" in text, text


def test_netlist_finds_an_open_and_a_short():
    with tempfile.TemporaryDirectory() as td:
        src = board(Path(td))
        # R3.1 is on NETA but sits on track B (NETB): NETA is split (open) and track B carries two nets (short)
        code, text = run_quiet(N.main, [str(src), str(dump(Path(td), "P|R3|1|NETA|9|5.2|1|1|0.15|0.15|0|0\n"))])
        assert code == 1 and "opens: 1" in text and "SHORT" in text, text


def test_netlist_allows_listed_net_ties():
    with tempfile.TemporaryDirectory() as td:
        src = board(Path(td))
        extra = "P|NT1|1|NETA|9|5.2|1|1|0.15|0.15|0|0\n"
        _, text = run_quiet(N.main, [str(src), str(dump(Path(td), extra)), "--allow-short", "NETA,NETB"])
        assert "allowed (net ties)" in text and "SHORT" not in text, text


if __name__ == "__main__":
    passed = failed = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"  PASS  {name}")
            passed += 1
        except AssertionError as exc:
            print(f"  FAIL  {name}: {exc}")
            failed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  ERROR {name}: {type(exc).__name__}: {exc}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
