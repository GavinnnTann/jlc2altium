"""Plan label blocks for the designators silk_solve.py could not place (altium-mcp label_blocks + a MILP).

The singles from <solve.json> are fixed and the unplaced designators hidden; block options for each candidate group
(rows of parts, or one part) come from altium-mcp's label_blocks.block_options; a MILP picks blocks so that every
designator is in one block and no two blocks (labels or link graphics) clash. Apply the chosen blocks with
get_label_block_options + place_label_block, which records them so check_silkscreen accepts their labels.

    silk-blocks <solve.json> <plan.json> [--groups groups.json] [--count N] [--link auto|leader|index]

--groups: JSON list of designator lists to try as one block (a row of passives, say); every unplaced designator
also gets a block of its own. Reads the same altium-mcp snapshot as silk-solve (--snapshot).

Needs scipy and altium-mcp's server folder (ALTIUM_MCP_SERVER, set by jlc2altium's install.ps1).
"""
import argparse
import json
import sys
import time

import os  # noqa: E402
sys.path.insert(0, os.environ.get("ALTIUM_MCP_SERVER", os.path.expanduser("~/src/altium-mcp/server")))
import silkscreen as S  # noqa: E402
import label_blocks as L  # noqa: E402
import numpy as np  # noqa: E402
from scipy.optimize import milp, LinearConstraint, Bounds  # noqa: E402
from scipy.sparse import coo_matrix  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("solve")
ap.add_argument("plan")
ap.add_argument("--snapshot", default=r"C:\Users\Public\altium_mcp\silk_data.txt")
ap.add_argument("--groups", default="")
ap.add_argument("--count", type=int, default=12)
ap.add_argument("--max-distance", type=float, default=500.0)
ap.add_argument("--link", default="auto")
ap.add_argument("--block-cost", type=float, default=25.0, help="fixed cost per block (prefer fewer links)")
ap.add_argument("--unplaced-cost", type=float, default=1000.0)
ap.add_argument("--clear", type=float, default=4.5)
args = ap.parse_args()

board = S.Board(open(args.snapshot, encoding="utf-8").read())
sol = json.load(open(args.solve))
for d, p in sol["placed"].items():
    c = board.components[d]
    w0, h0 = c.text_size0()
    w, h = (h0, w0) if p["rotation"] % 180 == 90 else (w0, h0)
    c.text_box = (p["x"] - w / 2, p["y"] - h / 2, p["x"] + w / 2, p["y"] + h / 2)
    c.text_rotation = p["rotation"]
pool = list(sol["unplaced"])
if not pool:
    json.dump(dict(plan=[], unplaced=[]), open(args.plan, "w"), indent=1)
    print("nothing to plan: silk_solve placed every designator")
    sys.exit(0)
for d in pool:
    board.components[d].visible = False

groups = json.load(open(args.groups)) if args.groups else []
# every pool designator also gets a block of its own
for d in pool:
    if [d] not in groups:
        groups.append([d])
groups = [g for g in groups if all(d in pool for d in g)]

t0 = time.time()
opts = []      # (group index, option)
for gi, members in enumerate(groups):
    try:
        axis, ordered, options = L.block_options(board, members, count=args.count, min_height=40.0,
                                                 max_distance=args.max_distance, link=args.link)
    except Exception as e:  # noqa: BLE001
        print(f"group {members}: {e}", file=sys.stderr)
        continue
    for o in options:
        opts.append((gi, o))
    print(f"{' '.join(members):32s} {len(options)} options"
          + (f", best {options[0].cost:.0f} {options[0].link} {options[0].style}" if options else ""),
          file=sys.stderr)
print(f"{len(opts)} options in {time.time() - t0:.1f}s", file=sys.stderr)


def rects(o):
    out = [r for (r, _, _, _) in o.labels.values()]
    for g in o.graphics:
        out += L._graphic_rects(g)
    return out


R = [rects(o) for _, o in opts]
BB = [L._bounds(r) for r in R]
n = len(opts) + len(pool)
cost = [o.cost + args.block_cost for _, o in opts] + [args.unplaced_cost] * len(pool)
rows, cols, vals, lo, hi = [], [], [], [], []
r = 0
for k, d in enumerate(pool):
    for j, (gi, o) in enumerate(opts):
        if d in o.members:
            rows.append(r); cols.append(j); vals.append(1)
    rows.append(r); cols.append(len(opts) + k); vals.append(1)
    lo.append(1); hi.append(1); r += 1
pairs = 0
for i in range(len(opts)):
    for j in range(i + 1, len(opts)):
        if opts[i][0] == opts[j][0]:
            continue
        if S._rect_rect_dist(BB[i], BB[j]) >= args.clear:
            continue
        if set(opts[i][1].members) & set(opts[j][1].members):
            continue      # already exclusive through the cover rows
        if any(S._rect_rect_dist(a, b) < args.clear for a in R[i] for b in R[j]):
            rows += [r, r]; cols += [i, j]; vals += [1, 1]; lo.append(-np.inf); hi.append(1); r += 1
            pairs += 1
A = coo_matrix((vals, (rows, cols)), shape=(r, n)).tocsr()
res = milp(c=np.array(cost), constraints=[LinearConstraint(A, lo, hi)], integrality=np.ones(n),
           bounds=Bounds(0, 1), options={"time_limit": 200, "disp": False})
print(f"MILP {n} vars {r} rows {pairs} clashes: {res.message} obj {res.fun:.0f}", file=sys.stderr)
x = np.round(res.x).astype(int)
plan, unplaced = [], []
for j, (gi, o) in enumerate(opts):
    if x[j]:
        plan.append(dict(members=list(o.members), link=o.link, style=o.style, cost=round(o.cost, 1),
                         summary=getattr(o, "summary", ""),
                         labels={d: [round((q[0] + q[2]) / 2, 2), round((q[1] + q[3]) / 2, 2), rot]
                                 for d, (q, rot, _, _) in o.labels.items()},
                         graphics=o.graphics))
for k, d in enumerate(pool):
    if x[len(opts) + k]:
        unplaced.append(d)
json.dump(dict(plan=plan, unplaced=unplaced), open(args.plan, "w"), indent=1)
for p in plan:
    print(f"{' '.join(p['members']):32s} {p['link']:7s} {p['style']:8s} {p['cost']:6.1f}  {p['summary']}")
print("unplaced:", unplaced)
