"""Joint designator placement for one board side (altium-mcp's silkscreen checks + a MILP).

Reads altium-mcp's board snapshot (refresh it first: check_silkscreen, or view_silkscreen with refresh), generates
every legal spot per designator with altium-mcp's own Placer (silk, mask, edge, cut-outs, bodies, readability), then
picks one spot per designator with scipy's HiGHS MILP: no two labels closer than the silk rule, none that reads as a
same-type neighbour's unless that neighbour's own label is closer to it (altium-mcp's elimination rule), ICs,
connectors, switch, LEDs and antenna first. Prints the designators with no spot, and re-checks the result with
evaluate(), the rules check_silkscreen applies. Apply the JSON with altium-mcp's set_designator_positions
(absolute x, y in mils, rotation). Placing every label at once beats one at a time on a dense board: on a 4-layer
board with 97 parts it placed 69 of 69 top-side designators with no rule problem in a few seconds.

    silk-solve <side T|B> <out.json> [--per-group N] [--diversity mil] [--max-gap mil] [--exclude D1,D2]
               [--orientation auto|horizontal|horizontal_only] [--zones zones.json] [--vias dump --via-cost c]

--snapshot: altium-mcp's board snapshot (default its bridge folder's silk_data.txt). --zones: JSON
{"T": [[x1, y1, x2, y2], ...], "B": [...]} in mils, areas no designator may touch (a coin motor's disc, a label
area). --vias: an `altium-pcb dump` file whose via holes cost --via-cost each under a label (ink over a filled and
capped via prints, but reads worse). Designators left unplaced can go into label blocks: see silk-blocks.

Needs scipy and altium-mcp's server folder (ALTIUM_MCP_SERVER, set by jlc2altium's install.ps1).
"""
import argparse
import json
import math
import sys
import time

import os  # noqa: E402
sys.path.insert(0, os.environ.get("ALTIUM_MCP_SERVER", os.path.expanduser("~/src/altium-mcp/server")))
import silkscreen as S  # noqa: E402
import numpy as np  # noqa: E402
from scipy.optimize import milp, LinearConstraint, Bounds  # noqa: E402
from scipy.sparse import coo_matrix  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("side")
ap.add_argument("out")
ap.add_argument("--snapshot", default=r"C:\Users\Public\altium_mcp\silk_data.txt")
ap.add_argument("--per-group", type=int, default=10)
ap.add_argument("--diversity", type=float, default=8.0)
ap.add_argument("--max-gap", type=float, default=50.0)
ap.add_argument("--clear", type=float, default=4.5, help="designator-to-designator clearance in the solve")
ap.add_argument("--exclude", default="", help="designators left where they are (obstacles)")
ap.add_argument("--unplaced-cost", type=float, default=400.0)
ap.add_argument("--time", type=float, default=240.0)
ap.add_argument("--orientation", default="auto")
ap.add_argument("--zones", default="")
ap.add_argument("--vias", default="")
ap.add_argument("--via-cost", type=float, default=6.0)
args = ap.parse_args()

board = S.Board(open(args.snapshot, encoding="utf-8").read())
side = args.side
exclude = {d for d in args.exclude.split(",") if d}
scope = sorted(d for d, c in board.components.items() if c.side == side and c.visible and d not in exclude)
opt = S.Options(max_gap=args.max_gap, extra_clearance=0.5, orientation=args.orientation)
placer = S.Placer(board, scope, opt)
zones = json.load(open(args.zones)).get(side, []) if args.zones else []
via_holes = []
if args.vias:
    for line in open(args.vias, encoding="utf-8"):
        f = line.split("|")
        if f[0] == "V":
            via_holes.append((float(f[2]) / 0.0254, float(f[3]) / 0.0254, float(f[5]) / 0.0254 / 2))


def rect_hits_circle(r, x, y, rad):
    dx = max(r[0] - x, 0.0, x - r[2])
    dy = max(r[1] - y, 0.0, y - r[3])
    return dx * dx + dy * dy < rad * rad


def zone_clash(r):
    c = board.s2s
    return any(not (r[2] + c <= z[0] or z[2] + c <= r[0] or r[3] + c <= z[1] or z[3] + c <= r[1]) for z in zones)


def gen(comp):
    raw = placer.raw_candidates(comp)
    raw.sort(key=lambda c: c.cost)
    groups, out = {}, []
    for cand in raw:
        key = (cand.rotation, cand.side_name)
        chosen = groups.setdefault(key, [])
        if len(chosen) >= args.per_group:
            continue
        cx, cy = cand.center
        if any(abs(cx - x) < args.diversity and abs(cy - y) < args.diversity for x, y in chosen):
            continue
        rect = cand.rect
        if placer.blockers(rect, comp.side) or zone_clash(rect):
            continue
        gap, d_own, other, d_other, same, d_same = placer.association(comp, rect)
        if gap > args.max_gap:
            continue
        area = max(1e-9, (rect[2] - rect[0]) * (rect[3] - rect[1]))
        inside = S.rect_overlap_area(rect, comp.extent) > 0.99 * area
        bad = False
        for owner, body in placer.bodies[comp.side].query(rect):
            if owner != comp.designator and S._covers(body, comp.extent):
                continue
            if S.rect_overlap_area(rect, body) / area > 0.25:
                bad = True
                break
        if bad:
            continue
        lx, ly = cx, cy
        band = S.ambiguity_band(d_own)
        dep = None
        if same is not None and d_same < d_own + band:
            if S._in_line(lx, ly, comp.extent) and not S._in_line(lx, ly, same.extent):
                pass
            else:
                dep = (same.designator, d_same)
        if (not inside and placer.misleading(comp, gap, d_own, other, d_other, float("inf"))
                and not (S._in_line(lx, ly, comp.extent) and not S._in_line(lx, ly, other.extent))):
            continue
        cost = cand.cost + placer.soft_penalty(comp, rect)
        cost += args.via_cost * sum(1 for vx, vy, vr in via_holes if rect_hits_circle(rect, vx, vy, vr))
        out.append(dict(rect=rect, rot=cand.rotation, cost=cost, side=cand.side_name, dep=dep, gap=gap))
        chosen.append((cx, cy))
    return out


if not scope:
    raise SystemExit(f"no visible designators on side {side} in the snapshot: refresh it with check_silkscreen")
t0 = time.time()
cands = {d: gen(board.components[d]) for d in scope}
print(f"candidates: {sum(len(v) for v in cands.values())} for {len(scope)} designators "
      f"({time.time() - t0:.1f}s)", file=sys.stderr)
none = [d for d in scope if not cands[d]]
if none:
    print("no legal spot at all: " + ", ".join(none), file=sys.stderr)

# variables
idx = {}
names = []
costs = []
for d in scope:
    for k, c in enumerate(cands[d]):
        idx[(d, k)] = len(names)
        names.append((d, k))
        costs.append(c["cost"])
uidx = {}
PRIORITY = ("U", "J", "SW", "ANT", "MK", "D", "Q")
for d in scope:
    uidx[d] = len(names)
    names.append((d, None))
    costs.append(args.unplaced_cost * (5 if S.designator_prefix(d) in PRIORITY else 1))
n = len(names)

rows, cols, vals, lo, hi = [], [], [], [], []
r = 0
# one choice per designator
for d in scope:
    for k in range(len(cands[d])):
        rows.append(r); cols.append(idx[(d, k)]); vals.append(1)
    rows.append(r); cols.append(uidx[d]); vals.append(1)
    lo.append(1); hi.append(1); r += 1


def rdist(a, b):
    dx = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
    dy = max(0.0, max(a[1], b[1]) - min(a[3], b[3]))
    return math.hypot(dx, dy)


# bounding boxes per designator for a quick neighbour test
bb = {}
for d in scope:
    if cands[d]:
        xs = [c["rect"] for c in cands[d]]
        bb[d] = (min(q[0] for q in xs), min(q[1] for q in xs), max(q[2] for q in xs), max(q[3] for q in xs))
pairs = 0
for i, a in enumerate(scope):
    if a not in bb:
        continue
    for b in scope[i + 1:]:
        if b not in bb or rdist(bb[a], bb[b]) >= args.clear:
            continue
        for ka, ca in enumerate(cands[a]):
            hits = [kb for kb, cb in enumerate(cands[b]) if rdist(ca["rect"], cb["rect"]) < args.clear]
            if not hits:
                continue
            rows.append(r); cols.append(idx[(a, ka)]); vals.append(1)
            for kb in hits:
                rows.append(r); cols.append(idx[(b, kb)]); vals.append(1)
            lo.append(-np.inf); hi.append(1); r += 1
            pairs += len(hits)
# elimination dependencies
deps = 0
for d in scope:
    for k, c in enumerate(cands[d]):
        if c["dep"] is None:
            continue
        x_des, t = c["dep"]
        rows.append(r); cols.append(idx[(d, k)]); vals.append(1)
        if x_des in cands:
            xs = board.components[x_des].skeleton
            for j, cx_ in enumerate(cands[x_des]):
                q = cx_["rect"]
                if S._point_rect_dist((q[0] + q[2]) / 2, (q[1] + q[3]) / 2, xs) < t - 0.5:
                    rows.append(r); cols.append(idx[(x_des, j)]); vals.append(-1)
        lo.append(-np.inf); hi.append(0); r += 1
        deps += 1
A = coo_matrix((vals, (rows, cols)), shape=(r, n)).tocsr()
print(f"MILP: {n} vars, {r} rows, {pairs} conflict pairs, {deps} dependencies", file=sys.stderr)
res = milp(c=np.array(costs), constraints=[LinearConstraint(A, lo, hi)], integrality=np.ones(n),
           bounds=Bounds(0, 1), options={"time_limit": args.time, "disp": False, "mip_rel_gap": 0.002})
print(f"status {res.status}: {res.message} obj={res.fun} ({time.time() - t0:.1f}s)", file=sys.stderr)
x = np.round(res.x).astype(int)
placed, unplaced = {}, []
for j, (d, k) in enumerate(names):
    if x[j] != 1:
        continue
    if k is None:
        unplaced.append(d)
    else:
        c = cands[d][k]
        q = c["rect"]
        placed[d] = dict(x=round((q[0] + q[2]) / 2, 2), y=round((q[1] + q[3]) / 2, 2), rotation=int(c["rot"]),
                         side=c["side"], gap=round(c["gap"], 1), cost=round(c["cost"], 1), rect=q)

# independent check with the module's own evaluate (the rules check_silkscreen applies)
proposals = {d: (p["rect"], p["rotation"]) for d, p in placed.items()}
problems = S.evaluate(board, proposals)
bad = {d: p for d, p in problems.items() if p}
json.dump(dict(placed={d: {k: v for k, v in p.items() if k != "rect"} for d, p in placed.items()},
               unplaced=unplaced, none=none, problems=bad), open(args.out, "w"), indent=1)
print(f"placed {len(placed)}, unplaced {len(unplaced)}: {', '.join(unplaced)}")
print(f"evaluate problems: {len(bad)}")
for d, p in bad.items():
    print(" ", d, p)
