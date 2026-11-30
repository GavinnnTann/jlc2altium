"""DFM check of a Gerber + Excellon set against JLCPCB's published manufacturing limits (bare board).

Why this exists: JLCPCB's own DFM (the online check on the order page, JLCDFM, JLCONE) is closed source, and no open
source checker implements its rules (searched 2026-11-23: DRCBotV2 is a generic Gerber DRC, the JLC rule sets for KiCad
check a KiCad board, not Gerbers). This tool checks the files you actually upload, with the limits from JLC's "Rigid PCB
Capabilities" page (https://jlcpcb.com/capabilities/pcb-capabilities, read 2026-11-23; each limit below quotes its row).
Where JLC publishes no number (hole to board edge), the limit says where it came from.

It is a pre-check, not JLC's verdict: their tool decides. Gerbers carry no nets, so copper that is not yet joined by a
track counts as two "nets" here, exactly as it does for a fab's netlist extraction; give --names (a pad dump from
`altium-pcb dump`) to name parts and nets in the report and to mark same-net pairs.

    jlc-dfm <gerber folder or .zip> [--out <folder>] [--names <dump.txt>] [--mask-colour green]
            [--min-via-drill 0.15] [--png]

Layers are found by Altium extension (GTL, G1.., GBL, GTS, GBS, GTO, GBO, GTP, GBP, GM1/GKO), KiCad names
(F_Cu, In1_Cu, B_Cu, F_Mask, Edge_Cuts, ...) or Gerber X2 FileFunction; drills by .TXT/.DRL/.XLN (plated or not from
the file's own TYPE / X2 attributes). Coordinates in the report are mm in the Gerber frame (jlc-fab-export writes them
relative to the board origin, so they match Altium).

The limits are JLC's multilayer, 1 oz outer copper rows. Writes jlc_dfm_report.md and .json (and .png with --png)
next to the input or into --out. Exit status: 0 clean, 1 warnings only, 2 errors. Needs gerbonara and shapely
(matplotlib for --png); install.ps1 puts them in the tools environment.
"""
import argparse
import json
import math
import re
import sys
import tempfile
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from pathlib import Path

from gerbonara import ExcellonFile, GerberFile
from gerbonara import graphic_primitives as gp
from gerbonara.utils import MM
from shapely import STRtree
from shapely.affinity import rotate, translate
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.geometry.polygon import orient
from shapely.ops import nearest_points, polygonize, unary_union

CAP = "https://jlcpcb.com/capabilities/pcb-capabilities"
# (error below, warning below, source). None = no such level.
LIMITS = {
    "track_width": (0.076, 0.09, "Traces: min track width (1 oz, multilayer) 0.09 mm; '3 mil is acceptable in BGA "
                    "fan-outs' (warning between 3 mil and 0.09)"),
    "spacing": (0.076, 0.09, "Traces: min spacing (1 oz, multilayer) 0.09 mm; 3 mil only in BGA fan-outs"),
    "pad_to_track": (None, 0.10, "Traces: pad to track clearance (1 oz) 'Min. 0.1 mm'"),
    "smd_pad_to_pad": (None, 0.15, "Traces: SMD pad to pad clearance (different nets) 0.15 mm"),
    "edge_copper": (0.20, 0.40, "Outline: copper clearance from routed board edges >= 0.2 mm; warning adds the board "
                    "edge tolerance +/-0.2 mm (regular precision)"),
    "hole_edge": (0.25, 0.40, "not on the capabilities page: JLC support (EasyEDA forum) suggests >= 0.4 mm from a "
                  "drill hole to the outline and >= 0.25 mm for NPTH"),
    "via_drill": (0.15, 0.20, "Drilling: min via hole 0.15 mm (0.10 only for <= 1 mm boards with ENIG/OSP); "
                  "preferred min via hole 0.2 mm"),
    "via_ring": (0.05, 0.075, "Drilling: via diameter 0.1 mm (0.15 mm preferred) larger than the hole"),
    "pth_ring": (0.15, 0.20, "Traces: PTH annular ring, multilayer 1 oz: recommended 0.20, absolute minimum 0.15 mm"),
    "npth_drill": (0.50, None, "Drilling: min non-plated hole 0.50 mm"),
    "drill_max": (6.3, None, "Drilling: drill diameter 0.15-6.3 mm"),
    "via_hole_to_hole": (0.20, None, "Drilling: via hole-to-hole spacing 0.2 mm"),
    "pad_hole_to_hole": (0.45, None, "Drilling: pad hole-to-hole spacing 0.45 mm"),
    "via_hole_to_copper": (0.20, None, "Traces: via hole to track 0.2 mm; inner layer via hole to copper 0.2 mm"),
    "pth_to_copper": (0.28, 0.35, "Traces: PTH to track 0.35 mm recommended, minimum 0.28 mm (inner layers: 0.3)"),
    "npth_to_copper": (0.20, None, "Traces: NPTH to track 0.2 mm"),
    "mask_to_trace": (None, 0.09, "Solder mask: keep >= 0.09 mm between mask openings and neighbouring traces"),
    "silk_width": (None, 0.15, "Silkscreen: minimum line width >= 0.15 mm"),
    "silk_to_pad": (None, 0.15, "Silkscreen: pad to silkscreen 0.15 mm (JLC clips silk off pads)"),
    "board_min": (3.0, None, "PCB specifications: minimum dimensions 3 x 3 mm"),
}
MASK_BRIDGE = {"green": 0.10, "red": 0.10, "yellow": 0.10, "blue": 0.10, "purple": 0.10, "black": 0.13, "white": 0.13}
VIA_MAX_DRILL = 0.40         # plated holes up to this size count as vias (Gerbers do not say)
TOL = 0.001                  # grading allowance: circles are 64-gons (radius short by ~0.1 %) and Gerber/drill units
                             # round; a design at a limit (0.25/0.15 via-in-pad ring 0.05) read 0.0498 without it

ALTIUM = {"GTL": ("copper", "top", 0), "GBL": ("copper", "bottom", 99), "GTS": ("mask", "top", 0),
          "GBS": ("mask", "bottom", 0), "GTO": ("silk", "top", 0), "GBO": ("silk", "bottom", 0),
          "GTP": ("paste", "top", 0), "GBP": ("paste", "bottom", 0), "GKO": ("outline", "", 0),
          "GM1": ("outline", "", 0), "GML": ("outline", "", 0), "GM": ("outline", "", 0)}
KICAD = [(r"F[_.]Cu", ("copper", "top", 0)), (r"B[_.]Cu", ("copper", "bottom", 99)),
         (r"In(\d+)[_.]Cu", ("copper", "inner", None)), (r"F[_.]Mask", ("mask", "top", 0)),
         (r"B[_.]Mask", ("mask", "bottom", 0)), (r"F[_.]Silk", ("silk", "top", 0)), (r"B[_.]Silk", ("silk", "bottom", 0)),
         (r"F[_.]Paste", ("paste", "top", 0)), (r"B[_.]Paste", ("paste", "bottom", 0)), (r"Edge[_.]Cuts", ("outline", "", 0))]
DRILL_EXT = {".txt", ".drl", ".xln", ".exc", ".drd"}


@dataclass
class Finding:
    rule: str
    severity: str            # error | warning | info
    layer: str
    x: float
    y: float
    value: float | None
    limit: float | None
    what: str
    where: str = ""


@dataclass
class Layer:
    name: str
    role: str
    side: str
    order: int
    file: str
    feats: list = field(default_factory=list)      # (geometry, kind, width)
    geom: object = None                            # merged dark minus clear
    comps: list = field(default_factory=list)      # connected copper / opening pieces


# --------------------------------------------------------------------------- reading

def classify(path: Path):
    ext = path.suffix.upper().lstrip(".")
    m = re.fullmatch(r"G(\d+)", ext)
    if m:
        return ("copper", "inner", int(m.group(1)))
    m = re.fullmatch(r"GP(\d+)", ext)
    if m:
        return ("plane", "inner", int(m.group(1)))
    if ext in ALTIUM:
        return ALTIUM[ext]
    for pat, role in KICAD:
        m = re.search(pat, path.name, re.I)
        if m:
            if role[2] is None:
                return (role[0], role[1], int(m.group(1)))
            return role
    try:
        head = path.read_text(errors="replace")[:4000]
    except OSError:
        return None
    m = re.search(r"%TF\.FileFunction,([^*]+)\*%", head)
    if m:
        f = m.group(1).split(",")
        side = {"Top": "top", "Bot": "bottom"}.get(f[-1], "")
        if f[0] == "Copper":
            n = int(f[1][1:]) if f[1].startswith("L") else 0
            return ("copper", "top" if f[-1] == "Top" else "bottom" if f[-1] == "Bot" else "inner", n)
        role = {"Soldermask": "mask", "Legend": "silk", "Paste": "paste", "Profile": "outline"}.get(f[0])
        if role:
            return (role, side, 0)
    return None


def arc_points(cx, cy, x1, y1, x2, y2, clockwise, err=0.002):
    return list(gp.approximate_arc(cx, cy, x1, y1, x2, y2, clockwise, max_error=err))


def arcpoly_points(p):
    """outline of a gerbonara ArcPoly with its arcs as points. Its own approximate_arcs() is broken (it calls the
    `segments` property and then uses undefined names), so every region failed to read once the board had any."""
    pts = []
    for (x1, y1), (x2, y2), (clockwise, (cx, cy)) in p.segments:
        if clockwise is None:
            pts.append((x1, y1))
        else:
            pts.extend(arc_points(cx, cy, x1, y1, x2, y2, clockwise)[:-1])
    return pts


def prim_shape(p):
    """A gerbonara graphic primitive (mm) -> (shapely geometry, kind hint, width)."""
    if isinstance(p, gp.Circle):
        return Point(p.x, p.y).buffer(p.r, quad_segs=16), "flash", None
    if isinstance(p, gp.Rectangle):
        g = box(-p.w / 2, -p.h / 2, p.w / 2, p.h / 2)
        g = rotate(g, p.rotation, origin=(0, 0), use_radians=True)
        return translate(g, p.x, p.y), "flash", None
    if isinstance(p, gp.Line):
        if math.dist((p.x1, p.y1), (p.x2, p.y2)) < 1e-9:
            return Point(p.x1, p.y1).buffer(p.width / 2, quad_segs=16), "track", p.width
        return LineString([(p.x1, p.y1), (p.x2, p.y2)]).buffer(p.width / 2, quad_segs=16), "track", p.width
    if isinstance(p, gp.Arc):
        pts = arc_points(p.cx, p.cy, p.x1, p.y1, p.x2, p.y2, p.clockwise)
        return LineString(pts).buffer(p.width / 2, quad_segs=16), "track", p.width
    if isinstance(p, gp.ArcPoly):
        pts = arcpoly_points(p)
        if len(pts) < 3:
            return None, None, None
        g = Polygon(pts)
        return (g if g.is_valid else g.buffer(0)), "region", None
    return None, None, None


def read_gerber(path: Path, role, side, order) -> Layer:
    g = GerberFile.open(path)
    lay = Layer(path.name, role, side, order, str(path))
    merged, batch, batch_dark = None, [], True

    def flush():
        nonlocal merged, batch
        if not batch:
            return
        u = unary_union(batch)
        merged = u if merged is None else (merged.union(u) if batch_dark else merged.difference(u))
        batch = []

    for obj in g.objects:
        kind_obj = type(obj).__name__
        for p in obj.to_primitives(unit=MM):
            shape, kind, width = prim_shape(p)
            if shape is None or shape.is_empty:
                continue
            dark = p.polarity_dark
            if dark != batch_dark:
                flush()
                batch_dark = dark
            batch.append(shape)
            if dark:
                k = "pad" if kind_obj == "Flash" else ("region" if kind_obj == "Region" else "track")
                lay.feats.append((shape, k, width))
    flush()
    lay.geom = merged if merged is not None else Polygon()
    lay.comps = list(lay.geom.geoms) if isinstance(lay.geom, MultiPolygon) else ([lay.geom] if not lay.geom.is_empty else [])
    return lay


def read_outline(path: Path):
    """Board polygon (outer outline less the cut-outs) from the outline layer's centre lines."""
    g = GerberFile.open(path)
    snap = lambda v: round(v, 3)
    lines = []
    for obj in g.objects:
        for p in obj.to_primitives(unit=MM):
            if isinstance(p, gp.Line):
                lines.append(LineString([(snap(p.x1), snap(p.y1)), (snap(p.x2), snap(p.y2))]))
            elif isinstance(p, gp.Arc):
                pts = arc_points(p.cx, p.cy, p.x1, p.y1, p.x2, p.y2, p.clockwise)
                pts[0], pts[-1] = (snap(p.x1), snap(p.y1)), (snap(p.x2), snap(p.y2))
                lines.append(LineString(pts))
            elif isinstance(p, gp.ArcPoly):
                pts = arcpoly_points(p)
                lines.append(LineString(pts + [pts[0]]))
    faces = sorted(polygonize(unary_union(lines)), key=lambda q: -Polygon(q.exterior).area)
    if not faces:
        return None, 0, lines
    outer = Polygon(faces[0].exterior)
    cuts = [Polygon(f.exterior) for f in faces[1:] if outer.contains(f.representative_point())]
    # a cut-out inside another cut-out would be an island: not expected, ignored
    top = [c for c in cuts if not any(o is not c and Polygon(o.exterior).contains(c) for o in cuts)]
    return outer.difference(unary_union(top)) if top else outer, len(top), lines


@dataclass
class Hole:
    x: float
    y: float
    d: float
    plated: bool
    slot: bool = False
    x2: float = 0.0
    y2: float = 0.0

    @property
    def via(self):
        return self.plated and not self.slot and self.d <= VIA_MAX_DRILL + 1e-6

    @property
    def kind(self):
        return "slot" if self.slot else ("via" if self.via else ("PTH" if self.plated else "NPTH"))

    def geom(self):
        if self.slot:
            return LineString([(self.x, self.y), (self.x2, self.y2)]).buffer(self.d / 2, quad_segs=16)
        return Point(self.x, self.y).buffer(self.d / 2, quad_segs=16)


def read_drill(path: Path) -> list[Hole]:
    text = path.read_text(errors="replace")
    file_plated = None
    if re.search(r"TYPE=NON_PLATED|NPTH|NonPlated", text + path.name, re.I):
        file_plated = False
    elif re.search(r"TYPE=PLATED|\bPTH\b|-Plated", text + path.name, re.I):
        file_plated = True
    e = ExcellonFile.open(path)
    out = []
    for o in e.objects:
        oc = o.converted(MM)
        tool = oc.tool if hasattr(oc, "tool") else oc.aperture
        d = MM.convert_from(tool.unit, tool.diameter)      # the tool keeps the file's own unit
        plated = getattr(oc, "plated", None)
        plated = plated if plated is not None else (file_plated if file_plated is not None else True)
        if type(oc).__name__ == "Line":
            out.append(Hole(oc.x1, oc.y1, d, plated, True, oc.x2, oc.y2))
        else:
            out.append(Hole(oc.x, oc.y, d, plated))
    return out


# --------------------------------------------------------------------------- names (optional Altium pad dump)

class Names:
    """Pad and via names from an Altium dump: P|comp|pad|net|x|y|layer|shape|xsize|ysize|rot|hole, V|net|x|y|dia|..."""

    def __init__(self, path):
        self.items = []                      # (geometry, name, net, layers)
        if not path:
            return
        for line in open(path, encoding="utf-8", errors="replace"):
            f = line.strip().split("|")
            if f[0] == "P" and len(f) >= 7:
                x, y, ly = float(f[4]), float(f[5]), int(f[6])
                if len(f) >= 11:
                    sx, sy, rot = float(f[8]), float(f[9]), float(f[10])
                    g = (Point(x, y).buffer(sx / 2) if f[7] == "1" and abs(sx - sy) < 1e-6 else
                         translate(rotate(box(-sx / 2, -sy / 2, sx / 2, sy / 2), rot), x, y))
                else:
                    g = Point(x, y)
                self.items.append((g, f"{f[1]}.{f[2]}", f[3], {1: (1,), 32: (32,)}.get(ly, (1, 32))))
            elif f[0] == "V" and len(f) >= 5:
                g = Point(float(f[2]), float(f[3])).buffer(float(f[4]) / 2)
                self.items.append((g, "via", f[1], (1, 32)))

    def at(self, x, y, side=""):
        want = {"top": 1, "bottom": 32}.get(side)
        q = Point(x, y)
        best = None
        for g, name, net, layers in self.items:
            if want and want not in layers:
                continue
            d = g.distance(q)
            if best is None or d < best[0]:
                best = (d, name, net)
        if best and best[0] < 0.3:
            return best[1], best[2]
        return "", ""


# --------------------------------------------------------------------------- checks

class Checker:
    def __init__(self, layers, board, n_cuts, holes, names, mask_colour, min_via_drill):
        self.layers, self.board, self.n_cuts, self.holes = layers, board, n_cuts, holes
        self.names, self.f = names, []
        self.bridge = MASK_BRIDGE.get(mask_colour, 0.10)
        self.mask_colour = mask_colour
        self.min_via_drill = min_via_drill
        self.copper = sorted([l for l in layers if l.role == "copper"], key=lambda l: (l.side != "top", l.side == "bottom", l.order))

    def add(self, rule, sev, layer, pt, value, limit, what):
        side = "top" if "top" in layer.lower() or layer.upper().endswith(("GTL", "GTS", "GTO")) else (
            "bottom" if "bottom" in layer.lower() or layer.upper().endswith(("GBL", "GBS", "GBO")) else "")
        ref, net = self.names.at(pt[0], pt[1], side)
        where = f"{ref} ({net})" if ref else ""
        self.f.append(Finding(rule, sev, layer, round(pt[0], 3), round(pt[1], 3),
                              None if value is None else round(value, 4), limit, what, where))

    def grade(self, rule, value):
        err, warn, _ = LIMITS[rule]
        if err is not None and value < err - TOL:
            return "error", err
        if warn is not None and value < warn - TOL:
            return "warning", warn
        return None, None

    @staticmethod
    def kind_at(layer, pt, tol=0.02):
        q = Point(pt)
        for g, k, _ in layer.feats:
            if g.distance(q) <= tol:
                return k
        return "copper"

    # -- board
    def board_size(self):
        if self.board is None:
            self.f.append(Finding("outline", "error", "outline", 0, 0, None, None,
                                  "no closed board outline found (outline layer missing or not closed)"))
            return
        x0, y0, x1, y1 = self.board.bounds
        w, h = x1 - x0, y1 - y0
        if min(w, h) < LIMITS["board_min"][0]:
            self.add("board_min", "error", "outline", (x0, y0), min(w, h), LIMITS["board_min"][0], "board below 3 x 3 mm")
        # sharp inside corners of routed edges (board material wraps more than 180 degrees round the corner): the round
        # router bit cannot reach them and leaves its radius. orient() puts the board on the left of every ring, so
        # such a corner is a right turn.
        b_or = orient(self.board, 1.0) if isinstance(self.board, Polygon) else None
        rings = [b_or.exterior] + list(b_or.interiors) if b_or is not None else []
        for ring in rings:
            c = list(ring.coords)[:-1]
            n = len(c)
            for i in range(n):
                a, b, d = c[i - 1], c[i], c[(i + 1) % n]
                if math.dist(a, b) < 0.3 or math.dist(b, d) < 0.3:
                    continue                      # part of an arc drawn as short segments: already round
                turn = math.degrees(math.atan2(d[1] - b[1], d[0] - b[0]) - math.atan2(b[1] - a[1], b[0] - a[0]))
                turn = (turn + 180) % 360 - 180
                if turn < -30:
                    self.f.append(Finding("inner_corner", "info", "outline", round(b[0], 3), round(b[1], 3), None, None,
                                          "sharp inside corner on a routed edge: the router leaves its radius "
                                          "(about 0.5 mm); fine unless a part needs the corner"))

    # -- copper
    def copper_checks(self):
        edge = self.board.boundary if self.board is not None else None
        for lay in self.copper:
            if not lay.comps:
                continue
            for g, k, w in lay.feats:
                if k == "track" and w is not None:
                    sev, lim = self.grade("track_width", w)
                    if sev:
                        c = g.centroid
                        self.add("track_width", sev, lay.name, (c.x, c.y), w, lim, f"track {w:.3f} mm wide")
            tree = STRtree(lay.comps)
            done = set()
            for i, a in enumerate(lay.comps):
                for j in tree.query(a.buffer(LIMITS["smd_pad_to_pad"][1])):
                    j = int(j)
                    if j <= i or (i, j) in done:
                        continue
                    done.add((i, j))
                    b = lay.comps[j]
                    d = a.distance(b)
                    pa, pb = nearest_points(a, b)
                    ka, kb = self.kind_at(lay, (pa.x, pa.y)), self.kind_at(lay, (pb.x, pb.y))
                    mid = ((pa.x + pb.x) / 2, (pa.y + pb.y) / 2)
                    sev, lim = self.grade("spacing", d)
                    rule = "spacing"
                    if not sev and "pad" in (ka, kb) and ka != kb:
                        sev, lim = self.grade("pad_to_track", d)
                        rule = "pad_to_track"
                    if not sev and ka == kb == "pad":
                        sev, lim = self.grade("smd_pad_to_pad", d)
                        rule = "smd_pad_to_pad"
                    if sev:
                        na = self.names.at(pa.x, pa.y, lay.side)
                        nb = self.names.at(pb.x, pb.y, lay.side)
                        same = na[1] and na[1] == nb[1] and na[1] != "-"
                        what = f"{ka} to {kb} gap {d:.3f} mm"
                        if na[0] or nb[0]:
                            what += f": {na[0] or '?'} ({na[1]}) / {nb[0] or '?'} ({nb[1]})"
                        if same:
                            sev, what = "info", what + " - same net: joins when routed"
                        self.add(rule, sev, lay.name, mid, d, lim, what)
            if edge is not None:
                for c in lay.comps:
                    d = c.distance(edge)
                    if not self.board.buffer(1e-6).contains(c):
                        d = -c.difference(self.board).area ** 0.5 if c.difference(self.board).area > 1e-6 else d
                    sev, lim = self.grade("edge_copper", d)
                    if sev:
                        pa, _ = nearest_points(c, edge)
                        kind = self.kind_at(lay, (pa.x, pa.y))
                        if any(h.via and math.dist((h.x, h.y), (pa.x, pa.y)) < h.d / 2 + 0.2 for h in self.holes):
                            kind = "via"
                        self.add("edge_copper", sev, lay.name, (pa.x, pa.y), d, lim,
                                 f"{kind} copper {d:.3f} mm from the board edge" if d >= 0 else f"{kind} copper outside the board")

    # -- drills
    def drill_checks(self):
        edge = self.board.boundary if self.board is not None else None
        for h in self.holes:
            g = h.geom()
            if h.d > LIMITS["drill_max"][0]:
                self.add("drill_max", "error", "drill", (h.x, h.y), h.d, LIMITS["drill_max"][0], f"{h.kind} {h.d:.3f} mm")
            if h.via:
                sev, lim = self.grade("via_drill", h.d)
                if h.d < self.min_via_drill - 1e-9:
                    sev, lim = "error", self.min_via_drill
                if sev:
                    self.add("via_drill", sev, "drill", (h.x, h.y), h.d, lim, f"via hole {h.d:.3f} mm")
            elif not h.plated and h.d < LIMITS["npth_drill"][0]:
                self.add("npth_drill", "error", "drill", (h.x, h.y), h.d, LIMITS["npth_drill"][0], f"NPTH {h.d:.3f} mm")
            if edge is not None:
                d = g.distance(edge) if self.board.contains(Point(h.x, h.y)) else -1.0
                sev, lim = self.grade("hole_edge", d)
                if sev:
                    pa, _ = nearest_points(g, edge)
                    self.add("hole_edge", sev, "drill", (pa.x, pa.y), d, lim,
                             f"{h.kind} hole edge {d:.3f} mm from the board edge" if d >= 0 else f"{h.kind} outside the board")
        # hole to hole
        geoms = [h.geom() for h in self.holes]
        tree = STRtree(geoms) if geoms else None
        for i, h in enumerate(self.holes):
            if tree is None:
                break
            for j in tree.query(geoms[i].buffer(0.5)):
                j = int(j)
                if j <= i:
                    continue
                o = self.holes[j]
                d = geoms[i].distance(geoms[j])
                rule = "via_hole_to_hole" if (h.via and o.via) else "pad_hole_to_hole"
                if math.dist((h.x, h.y), (o.x, o.y)) < 1e-3:
                    self.add(rule, "error", "drill", (h.x, h.y), 0.0, None, f"duplicate hole ({h.kind} / {o.kind})")
                    continue
                sev, lim = self.grade(rule, d)
                if sev:
                    self.add(rule, sev, "drill", ((h.x + o.x) / 2, (h.y + o.y) / 2), d, lim,
                             f"{h.kind} to {o.kind} hole gap {d:.3f} mm")
        # annular ring (outer layers) and hole to foreign copper (all layers)
        for lay in self.copper:
            if not lay.comps:
                continue
            tree = STRtree(lay.comps)
            outer = lay.side in ("top", "bottom")
            for h in self.holes:
                c = Point(h.x, h.y)
                g = h.geom()
                own = [int(i) for i in tree.query(c) if lay.comps[int(i)].contains(c)]
                if h.plated and outer:
                    if not own:
                        self.add("pth_ring", "error", lay.name, (h.x, h.y), 0.0, LIMITS["pth_ring"][0],
                                 f"plated {h.kind} with no pad on this layer")
                    else:
                        ring = lay.comps[own[0]].boundary.distance(c) - h.d / 2
                        rule = "via_ring" if h.via else "pth_ring"
                        sev, lim = self.grade(rule, ring)
                        if sev:
                            self.add(rule, sev, lay.name, (h.x, h.y), ring, lim, f"{h.kind} ring {ring:.3f} mm")
                rule = "via_hole_to_copper" if h.via else ("pth_to_copper" if h.plated else "npth_to_copper")
                err, warn, _ = LIMITS[rule]
                lim_err = 0.30 if (rule == "pth_to_copper" and not outer) else err
                reach = max(lim_err, warn or 0) + 0.01
                for i in tree.query(g.buffer(reach)):
                    i = int(i)
                    if i in own:
                        continue
                    d = lay.comps[i].distance(g)
                    if d < lim_err - TOL:
                        sev, lim = "error", lim_err
                    elif warn is not None and d < warn - TOL and outer:
                        sev, lim = "warning", warn
                    else:
                        continue
                    pa, _ = nearest_points(lay.comps[i], g)
                    what = f"{h.kind} hole {d:.3f} mm from other copper"
                    hn, cn = self.names.at(h.x, h.y, lay.side), self.names.at(pa.x, pa.y, lay.side)
                    if hn[1] and hn[1] == cn[1] and hn[1] != "-":
                        sev, what = "info", what + f" ({cn[0]}) - same net: joins when routed"
                    self.add(rule, sev, lay.name, (pa.x, pa.y), d, lim, what)

    # -- solder mask
    def mask_checks(self):
        for side in ("top", "bottom"):
            mask = next((l for l in self.layers if l.role == "mask" and l.side == side), None)
            cu = next((l for l in self.copper if l.side == side), None)
            if mask is None or not mask.comps:
                continue
            tree = STRtree(mask.comps)
            for i, a in enumerate(mask.comps):
                for j in tree.query(a.buffer(self.bridge)):
                    j = int(j)
                    if j <= i:
                        continue
                    d = a.distance(mask.comps[j])
                    if d < self.bridge - TOL:
                        pa, pb = nearest_points(a, mask.comps[j])
                        na, nb = self.names.at(pa.x, pa.y, side), self.names.at(pb.x, pb.y, side)
                        what = (f"mask dam {d:.3f} mm < {self.bridge} ({self.mask_colour}): JLC opens the pads together "
                                f"(no dam)")
                        sev = "warning"
                        if na[0] or nb[0]:
                            what += f": {na[0] or '?'} ({na[1]}) / {nb[0] or '?'} ({nb[1]})"
                        if "via" in (na[0], nb[0]):
                            what += " - an open via next to a pad: solder can wick into it (tent the via)"
                        elif na[1] and na[1] == nb[1] and na[1] != "-":
                            sev, what = "info", what + " - same net, harmless"
                        self.add("mask_bridge", sev, mask.name, ((pa.x + pb.x) / 2, (pa.y + pb.y) / 2), d,
                                 self.bridge, what)
            if cu is None or not cu.comps:
                continue
            ctree = STRtree(cu.comps)
            lim = LIMITS["mask_to_trace"][1]
            for a in mask.comps:
                for i in ctree.query(a.buffer(lim)):
                    c = cu.comps[int(i)]
                    if c.intersects(mask.geom):
                        continue              # copper with its own opening (a pad) is meant to be bare
                    if c.intersects(a):
                        continue
                    d = c.distance(a)
                    if d < lim - TOL:
                        pa, pb = nearest_points(c, a)
                        na, nb = self.names.at(pa.x, pa.y, side), self.names.at(pb.x, pb.y, side)
                        sev, what = "warning", f"copper {d:.3f} mm from a mask opening (may be exposed)"
                        if na[0] or nb[0]:
                            what += f": {na[0] or '?'} ({na[1]}) next to the opening of {nb[0] or '?'} ({nb[1]})"
                        if na[1] and na[1] == nb[1] and na[1] != "-":
                            sev, what = "info", what + " - same net, harmless"
                        self.add("mask_to_trace", sev, mask.name, (pa.x, pa.y), d, lim, what)
            # one opening over several copper pieces = no dam between them
            for a in mask.comps:
                hits = [int(i) for i in ctree.query(a) if cu.comps[int(i)].intersects(a)]
                if len(hits) > 1:
                    gaps = [cu.comps[p].distance(cu.comps[q]) for k, p in enumerate(hits) for q in hits[k + 1:]]
                    c = a.centroid
                    self.add("mask_shared_opening", "warning", mask.name, (c.x, c.y), min(gaps), None,
                             f"one mask opening over {len(hits)} separate copper pieces (min gap {min(gaps):.3f} mm)")

    # -- silkscreen
    def silk_checks(self):
        for side in ("top", "bottom"):
            silk = next((l for l in self.layers if l.role == "silk" and l.side == side), None)
            mask = next((l for l in self.layers if l.role == "mask" and l.side == side), None)
            if silk is None or not silk.feats:
                continue
            thin = defaultdict(list)
            for g, k, w in silk.feats:
                if k == "track" and w is not None and w < LIMITS["silk_width"][1] - 1e-6:
                    thin[round(w, 3)].append(g.centroid)
            for w, pts in thin.items():
                p = pts[0]
                self.add("silk_width", "warning", silk.name, (p.x, p.y), w, LIMITS["silk_width"][1],
                         f"{len(pts)} silkscreen strokes {w:.3f} mm wide")
            if mask is not None and mask.comps:
                keep = unary_union([m.buffer(LIMITS["silk_to_pad"][1]) for m in mask.comps])
                over = silk.geom.intersection(keep)
                for g in getattr(over, "geoms", [over]):
                    if g.area > 0.002:
                        c = g.representative_point()
                        self.add("silk_to_pad", "warning", silk.name, (c.x, c.y), None, LIMITS["silk_to_pad"][1],
                                 f"silkscreen within 0.15 mm of a mask opening ({g.area:.3f} mm2): JLC removes it")
            if self.board is not None:
                out = silk.geom.difference(self.board.buffer(0.05))
                for g in getattr(out, "geoms", [out]):
                    if g.area > 0.002:
                        c = g.representative_point()
                        self.add("silk_off_board", "warning", silk.name, (c.x, c.y), None, None,
                                 f"silkscreen off the board or in a cut-out ({g.area:.3f} mm2)")

    # -- via in pad (information for the order form)
    def via_in_pad(self):
        for lay in self.copper:
            if lay.side not in ("top", "bottom"):
                continue
            pads = [g for g, k, _ in lay.feats if k == "pad"]
            tree = STRtree(pads) if pads else None
            for h in self.holes:
                if not h.via or tree is None:
                    continue
                c = h.geom()
                for i in tree.query(c):
                    p = pads[int(i)]
                    # the via's own pad is a flash centred on the hole: not a via in a pad
                    if abs(p.centroid.x - h.x) < 1e-3 and abs(p.centroid.y - h.y) < 1e-3:
                        continue
                    if p.intersection(c).area > 1e-4:
                        self.add("via_in_pad", "info", lay.name, (h.x, h.y), None, None,
                                 "via hole in an SMD pad: order filled and capped vias (POFV), or move it")
                        break

    def run(self):
        self.board_size()
        self.copper_checks()
        self.drill_checks()
        self.mask_checks()
        self.silk_checks()
        self.via_in_pad()
        return self.f


# --------------------------------------------------------------------------- output

def load_set(src: Path):
    tmp = None
    if src.is_file() and src.suffix.lower() == ".zip":
        tmp = tempfile.TemporaryDirectory()
        with zipfile.ZipFile(src) as z:
            z.extractall(tmp.name)
        src = Path(tmp.name)
    files = [p for p in src.rglob("*") if p.is_file()]
    layers, holes, outline, notes = [], [], None, []
    for p in sorted(files):
        if p.suffix.lower() in DRILL_EXT and re.search(r"^M48|^;TYPE=|^%|^T\d+C", p.read_text(errors="replace")[:2000], re.M):
            try:
                holes += read_drill(p)
                notes.append(f"drill {p.name}")
            except Exception as e:  # noqa: BLE001  (report, do not stop)
                notes.append(f"drill {p.name}: not read ({e})")
            continue
        c = classify(p)
        if c is None:
            continue
        role, side, order = c
        if role == "outline":
            outline = p
            continue
        if role == "plane":
            notes.append(f"{p.name}: plane layer (Altium plots planes negative unless 'plot positive'): checked as "
                         "written, read the result with care")
            role = "copper"
        try:
            layers.append(read_gerber(p, role, side, order))
            notes.append(f"{role} {side} {p.name}")
        except Exception as e:  # noqa: BLE001
            notes.append(f"{p.name}: not read ({e})")
    board, n_cuts = None, 0
    if outline is not None:
        board, n_cuts, _ = read_outline(outline)
        notes.append(f"outline {outline.name}: " + ("not closed" if board is None else
                                                    f"{board.bounds[2] - board.bounds[0]:.2f} x "
                                                    f"{board.bounds[3] - board.bounds[1]:.2f} mm, {n_cuts} internal cut-out(s)"))
    else:
        notes.append("no outline layer found")
    return layers, holes, board, n_cuts, notes, tmp


def report_md(findings, notes, args, n_holes, layers):
    by = defaultdict(list)
    for f in findings:
        by[(f.severity, f.rule)].append(f)
    order = {"error": 0, "warning": 1, "info": 2}
    n = {s: sum(1 for f in findings if f.severity == s) for s in order}
    L = [f"# JLC DFM pre-check: {Path(args.src).name}", "",
         f"**{n['error']} errors, {n['warning']} warnings, {n['info']} notes.** Limits: JLCPCB Rigid PCB Capabilities "
         f"({CAP}, read 2026-11-23), multilayer 1 oz outer copper, {args.mask_colour} solder mask "
         f"(mask dam {MASK_BRIDGE.get(args.mask_colour, 0.10)} mm), via hole >= {args.min_via_drill} mm. JLC's own DFM "
         "decides; this is a pre-check.", "", "Files read:", ""]
    L += [f"- {x}" for x in notes] + [f"- {n_holes} drill hits", ""]
    L += ["| Severity | Rule | Count | Limit | Source |", "|---|---|---|---|---|"]
    for (sev, rule), items in sorted(by.items(), key=lambda kv: (order[kv[0][0]], kv[0][1])):
        lim = next((i.limit for i in items if i.limit is not None), "")
        src = LIMITS.get(rule, (None, None, ""))[2] if rule in LIMITS else {
            "mask_bridge": f"Solder mask: soldermask bridge 0.10 mm (green, red, yellow, blue, purple), 0.13 mm (black, "
                           f"white), 1 oz", "mask_shared_opening": "Solder mask bridge (see above)",
            "via_in_pad": "Via-in-pad process: epoxy filled and capped", "inner_corner": "Outline: rectangular holes "
            "without rounded corners are not supported", "outline": "", "silk_off_board": "",
            "file_not_read": "the tool could not parse this file: nothing on it was checked",
            "empty_layer": "a copper layer read as empty: nothing on it was checked"}.get(rule, "")
        L.append(f"| {sev} | {rule} | {len(items)} | {lim} | {src} |")
    for (sev, rule), items in sorted(by.items(), key=lambda kv: (order[kv[0][0]], kv[0][1])):
        L += ["", f"## {sev}: {rule} ({len(items)})", "", "| x | y | layer | value | where | what |", "|---|---|---|---|---|---|"]
        for f in sorted(items, key=lambda f: (f.value if f.value is not None else 0)):
            L.append(f"| {f.x:.2f} | {f.y:.2f} | {f.layer} | {'' if f.value is None else f'{f.value:.3f}'} | {f.where} | {f.what} |")
    return "\n".join(L) + "\n", n


def draw(findings, layers, holes, board, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, axes = plt.subplots(1, 2, figsize=(16, 10))
    col = {"error": "#d32f2f", "warning": "#f9a825", "info": "#1976d2"}
    for ax, side in zip(axes, ("top", "bottom")):
        if board is not None:
            ax.fill(*board.exterior.xy, fc="#2e5e3e", ec="k", lw=1)
            for r in board.interiors:
                ax.fill(*r.xy, fc="white", ec="k", lw=1)
        cu = next((l for l in layers if l.role == "copper" and l.side == side), None)
        if cu:
            for c in cu.comps:
                ax.fill(*c.exterior.xy, fc="#d4a017", ec="none", alpha=0.9)
        for h in holes:
            ax.add_patch(plt.Circle((h.x, h.y), h.d / 2, fc="white" if not h.plated else "#555", ec="none"))
        for f in findings:
            if side == "top" and any(s in f.layer.upper() for s in ("GBL", "GBS", "GBO", "B_")):
                continue
            if side == "bottom" and any(s in f.layer.upper() for s in ("GTL", "GTS", "GTO", "F_")):
                continue
            if f.severity == "info":
                ax.plot(f.x, f.y, ".", ms=3, color=col["info"], alpha=0.6)
            else:
                ax.plot(f.x, f.y, "o", ms=11, mfc="none", mec=col[f.severity], mew=2.0)
        ax.set_aspect("equal")
        ax.set_title(f"{side} (seen from the top: Gerber frame)")
        if side == "bottom":
            ax.invert_xaxis()
            ax.set_title("bottom (seen from the bottom)")
    fig.suptitle("JLC DFM pre-check: red circle error, yellow circle warning, blue dot note (same net, informational)")
    fig.savefig(path, dpi=130, bbox_inches="tight")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("src", help="Gerber folder or .zip (the upload)")
    ap.add_argument("--out", help="folder for jlc_dfm_report.md / .json / .png (default: next to the input)")
    ap.add_argument("--names", help="pad dump from `altium-pcb dump`: names parts and nets in the report")
    ap.add_argument("--mask-colour", default="green", choices=sorted(MASK_BRIDGE))
    ap.add_argument("--min-via-drill", type=float, default=0.15,
                    help="0.15 mm; 0.10 only for boards <= 1 mm thick with ENIG or OSP (JLC)")
    ap.add_argument("--png", action="store_true", help="also draw the findings")
    args = ap.parse_args(argv)
    src = Path(args.src)
    layers, holes, board, n_cuts, notes, tmp = load_set(src)
    findings = Checker(layers, board, n_cuts, holes, Names(args.names), args.mask_colour, args.min_via_drill).run()
    for note in notes:              # a layer that could not be read is not a clean layer (2026-11-25: every copper
        if "not read" in note:      # layer failed on a gerbonara bug and the report said 0 errors)
            findings.append(Finding("file_not_read", "error", note.split(":")[0], 0.0, 0.0, None, None, note, ""))
    for lay in layers:              # gerbonara reads some malformed files as an empty layer instead of failing
        if lay.role == "copper" and not lay.feats:
            findings.append(Finding("empty_layer", "warning", lay.name, 0.0, 0.0, None, None,
                                    "copper layer with nothing on it: check it is the right file and plotted", ""))
    out = Path(args.out) if args.out else (src.parent if src.is_file() else src)
    out.mkdir(parents=True, exist_ok=True)
    md, n = report_md(findings, notes, args, len(holes), layers)
    (out / "jlc_dfm_report.md").write_text(md, encoding="utf-8")
    (out / "jlc_dfm_report.json").write_text(json.dumps(dict(limits={k: v[:2] for k, v in LIMITS.items()},
                                                             mask_bridge=MASK_BRIDGE.get(args.mask_colour),
                                                             files=notes, findings=[asdict(f) for f in findings]),
                                                        indent=1), encoding="utf-8")
    if args.png:
        draw(findings, layers, holes, board, out / "jlc_dfm_report.png")
    for line in md.splitlines():
        if line.startswith("**") or line.startswith("| error") or line.startswith("| warning") or line.startswith("| info"):
            print(line)
    print(f"report: {out / 'jlc_dfm_report.md'}")
    if tmp:
        tmp.cleanup()
    return 2 if n["error"] else (1 if n["warning"] else 0)


if __name__ == "__main__":
    sys.exit(main())
