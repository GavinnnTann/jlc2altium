"""Bare-board netlist from the Gerber + drill set, compared with the Altium pad/via dump.

    gerber-netlist <gerber folder or .zip> <dump.txt> [--allow-short GND,AGND]

<dump.txt> is the output of `altium-pcb dump` (P| pad lines and V| via lines). The copper of each layer is split into
connected pieces (read with jlc_dfm's Gerber reader), pieces on different layers are joined by every plated hole that
touches them, and each pad is put on the piece under its centre (top pads on the top layer, bottom pads on the bottom
layer, through-hole pads on all of them). This is what a fab's netlist extraction sees, so it catches what the Altium
checks cannot: copper that is in the files but not in the design, and the reverse.

Copper layers are found the way jlc-dfm finds them (Altium extensions, KiCad names or X2 attributes) and named
L1 (top) to Ln (bottom), so any layer count works.

Reports:
  - opens: a net whose pads sit on more than one connected piece;
  - shorts: a piece carrying two nets (net ties belong here: list their nets with --allow-short);
  - no-connect pads that touch copper of another pad, and pads with no copper under them;
  - copper islands that reach no pad (dead copper; an NPTH pad's copper flash, drilled away, shows here too);
  - dead vias, found iteratively: a via is live while at least two of its layer pieces hold a pad or another live via.
    A dead via that still carries its layer's path through its own pad cannot simply be deleted: check that the two
    track ends meet at its centre first. Dead branches are pieces reached only through dead vias; a dead tail hanging
    off live copper (one track from a pad to a dead via) shows only through its via;
  - the smallest gaps between different nets, per layer.

Dump and Gerbers must come from the same board state: re-dump after any copper change.
Exit status: 0 clean, 1 findings. Needs gerbonara and shapely (the tools environment has them).
"""
import argparse
import collections
import re
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import jlc_dfm as J  # noqa: E402
from shapely import STRtree  # noqa: E402
from shapely.geometry import Point  # noqa: E402

LAYERS: list[str] = []          # L1 (top) .. Ln (bottom), set by load()
SIDE_RANK = {"top": 0, "inner": 1, "bottom": 2}


def load(src: Path):
    """Copper layers {L1..Ln: Layer} in stack order, and the plated holes."""
    if src.suffix.lower() == ".zip":
        tmp = Path(tempfile.mkdtemp(prefix="gerber_netlist_"))
        with zipfile.ZipFile(src) as z:
            z.extractall(tmp)
        src = tmp
    copper, holes = [], []
    for p in sorted(q for q in src.rglob("*") if q.is_file()):
        if p.suffix.lower() in J.DRILL_EXT:
            if re.search(r"^M48|^;TYPE=|^%|^T\d+C", p.read_text(errors="replace")[:2000], re.M):
                holes += J.read_drill(p)
            continue
        c = J.classify(p)
        if c and c[0] in ("copper", "plane"):
            copper.append((SIDE_RANK.get(c[1], 1), c[2] or 0, p, c))
    if len(copper) < 1:
        raise SystemExit(f"no copper layers found in {src}")
    copper.sort(key=lambda t: t[:2])
    LAYERS[:] = [f"L{i + 1}" for i in range(len(copper))]
    lay = {name: J.read_gerber(p, "copper", c[1], c[2]) for name, (_, _, p, c) in zip(LAYERS, copper)}
    for name, (_, _, p, c) in zip(LAYERS, copper):
        print(f"{name}: {p.name}" + (" (plane layer: read as written, check it is plotted positive)"
                                      if c[0] == "plane" else ""))
    return lay, [h for h in holes if h.plated]


def read_dump(path):
    """Pads (name, net, layers, x, y, mechanical) and vias (net, x, y, diameter) from an `altium-pcb dump` file."""
    pads, vias = [], []
    for line in open(path, encoding="utf-8", errors="replace"):
        f = line.rstrip("\n").split("|")
        if f[0] == "P" and len(f) >= 7:
            layers = {1: [LAYERS[0]], 32: [LAYERS[-1]]}.get(int(f[6]), list(LAYERS))   # 1 top, 32 bottom, else all
            pads.append((f"{f[1]}.{f[2]}", f[3], layers, float(f[4]), float(f[5]), f[2] == ""))
        elif f[0] == "V" and len(f) >= 6:
            vias.append((f[1], float(f[2]), float(f[3]), float(f[4])))
    return pads, vias


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("src", help="Gerber folder or .zip")
    ap.add_argument("dump", help="pad/via dump from `altium-pcb dump`")
    ap.add_argument("--allow-short", default="", help="nets joined on purpose (net ties), comma list, e.g. GND,AGND")
    a = ap.parse_args(argv)
    lay, plated = load(Path(a.src))
    pads, vias = read_dump(a.dump)
    allowed = set(filter(None, a.allow_short.split(",")))
    trees = {n: STRtree(lay[n].comps) for n in LAYERS}

    def pieces_at(L, geom):
        return [int(i) for i in trees[L].query(geom) if lay[L].comps[int(i)].intersects(geom)]

    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    hole_pieces = []
    for h in plated:
        got = {n: pieces_at(n, Point(h.x, h.y).buffer(h.d / 2 + 0.005)) for n in LAYERS}
        hole_pieces.append(got)
        nodes = [(n, i) for n, idx in got.items() for i in idx]
        for x in nodes[1:]:
            ra, rb = find(nodes[0]), find(x)
            if ra != rb:
                parent[ra] = rb
    for n in LAYERS:
        for i in range(len(lay[n].comps)):
            find((n, i))
    for n in LAYERS:
        print(f"{n}: {len(lay[n].comps)} copper pieces")
    print(f"plated holes {len(plated)}, pads {len(pads)}, vias {len(vias)}")

    findings = 0
    root_nets, root_pads, net_roots = collections.defaultdict(set), collections.defaultdict(list), collections.defaultdict(set)
    piece_pads = collections.defaultdict(set)
    nc, off = [], []
    for name, net, layers, x, y, mech in pads:
        if mech and net == "-":
            continue
        hits = [(L, i) for L in layers for i in pieces_at(L, Point(x, y))]
        if not hits:
            off.append(name)
            continue
        for h in hits:
            piece_pads[h].add(name)
        roots = {find(h) for h in hits}
        for r in roots:
            root_pads[r].append(name)
            if net != "-":
                root_nets[r].add(net)
                net_roots[net].add(r)
        if net == "-":
            nc.append((name, roots))
    print("\npads with no copper under their centre:", off or "none")
    findings += len(off)
    opens = {n: r for n, r in net_roots.items() if len(r) > 1}
    print("opens:", len(opens))
    for n, roots in sorted(opens.items()):
        print(f"  {n}: " + " | ".join(",".join(sorted(root_pads[r])[:6]) for r in roots))
    findings += len(opens)
    shorts = [(sorted(ns), sorted(root_pads[r])[:10]) for r, ns in root_nets.items() if len(ns) > 1]
    print("pieces with more than one net:", len(shorts))
    for ns, ps in shorts:
        ok = set(ns) <= allowed
        print(f"  {'allowed (net ties)' if ok else 'SHORT'}: {ns}  pads {ps}")
        findings += 0 if ok else 1
    bad_nc = [(name, sorted(set().union(*(root_nets[r] for r in roots))))
              for name, roots in nc if any(p != name for r in roots for p in root_pads[r])]
    print(f"no-connect pads: {len(nc)}, touching other copper: {len(bad_nc)}")
    for name, ns in bad_nc:
        print(f"  {name}: {ns}")
    findings += len(bad_nc)

    print("\ncopper islands with no pad (an NPTH pad's copper flash is drilled away):")
    has_pad = set(root_pads)
    for L in LAYERS:
        dead = sorted(((lay[L].comps[i].area, lay[L].comps[i].representative_point()) for i in range(len(lay[L].comps))
                       if find((L, i)) not in has_pad), key=lambda d: -d[0])
        print(f"  {L}: {len(dead)}" + ("; " + ", ".join(f"{s:.3f} mm2 at ({p.x:.2f}, {p.y:.2f})" for s, p in dead[:6]) if dead else ""))

    # dead vias, iteratively
    hole_at = {(round(h.x, 3), round(h.y, 3)): k for k, h in enumerate(plated)}
    info, piece_vias = [], collections.defaultdict(set)
    for vi, (net, x, y, dia) in enumerate(vias):
        k = hole_at.get((round(x, 3), round(y, 3)))
        if k is None:
            k = min(range(len(plated)), key=lambda j: (plated[j].x - x) ** 2 + (plated[j].y - y) ** 2)
        pcs = hole_pieces[k]
        info.append((vi, net, x, y, dia, pcs))
        for L, idx in pcs.items():
            for i in idx:
                piece_vias[(L, i)].add(vi)
    live, changed = {v[0] for v in info}, True
    while changed:
        changed = False
        for vi, net, x, y, dia, pcs in info:
            if vi in live and sum(1 for L, idx in pcs.items()
                                  if any(piece_pads[(L, i)] or (piece_vias[(L, i)] & live) - {vi} for i in idx)) < 2:
                live.discard(vi)
                changed = True
    dead = [v for v in info if v[0] not in live]
    print(f"\ndead vias (fewer than two layers that lead to a pad or a live via): {len(dead)}")
    for vi, net, x, y, dia, pcs in dead:
        use = [L for L, idx in pcs.items() if any(piece_pads[(L, i)] or (piece_vias[(L, i)] & live) - {vi} for i in idx)]
        print(f"  {net} ({x:.3f}, {y:.3f}) {dia} mm: useful layer(s) {use or 'none'}")
    pad_area = {v[0]: 3.14159 * (v[4] / 2) ** 2 for v in info}
    branches = [(L, i) for (L, i), vs in piece_vias.items()        # copper beyond the dead vias' own pads
                if not piece_pads[(L, i)] and not (vs & live)
                and lay[L].comps[i].area - sum(pad_area[v] for v in vs) > 0.01]
    print(f"dead branches (copper reached only through dead vias): {len(branches)}")
    for L, i in branches:
        print(f"  {L} {lay[L].comps[i].area:.3f} mm2 at {tuple(round(c, 2) for c in lay[L].comps[i].bounds)}")
    findings += len(branches)

    print("\nsmallest gaps between different nets:")
    for L in LAYERS:
        comps, gaps = lay[L].comps, []
        for i, c in enumerate(comps):
            ri = find((L, i))
            for j in trees[L].query(c.buffer(0.15)):
                j = int(j)
                if j > i and find((L, j)) != ri:
                    d = c.distance(comps[j])
                    if d < 0.15:
                        gaps.append((d, sorted(root_nets.get(ri, {"(no pad)"}))[0], sorted(root_nets.get(find((L, j)), {"(no pad)"}))[0]))
        gaps.sort()
        print(f"  {L}: {len(gaps)} under 0.15 mm" + ("; smallest " + ", ".join(f"{d:.4f} {a}/{b}" for d, a, b in gaps[:3]) if gaps else ""))
    print(f"\n{'CLEAN' if not findings else str(findings) + ' finding(s)'}")
    return 0 if not findings else 1


if __name__ == "__main__":
    sys.exit(main())
