#!/usr/bin/env python3
"""Turn a channel on a map into a river: water polygon, carving where the channel is too shallow, and bridges.

Usage:
    add_river.py --map-file "Twilight Flame L.map" --name "Twilight Flame L River" \
        --course "0,0.52 0.2,0.46 0.4,0.42 0.6,0.47 1,0.5" [--course ...] \
        --bridge 0.17,0.47 [--bridge ...]

Course and bridge points are fractions of the playable area (0,0 is the south-west corner), so one set of points
fits every scale of a map. A course that starts or ends on the map edge is extended off the map. A course may also
carry its own settings as extra tokens: half=<carved half width>, ramp=<bank blend width>, max=<widest bank scan>,
taper=<distance over which a free tip at the course's first point narrows>.

--harbor cuts a ramp and a flat pad from high ground down to the nearest course, so a base on a plateau gets shore
for a shipyard. Bridge ends are raised to --bridge-clearance above the water so boats pass under the deck.

Each course becomes one river polygon (isRiver, the two-bank layout WorldBuilder writes: one bank from the head,
the other bank back to it, riverStart at the head pair). The water surface is flat at --water-level, the height the
engine reads from the polygon's first point. Banks are found by scanning outwards to the first ground above the
water. Where the course runs over ground that is too high, a channel is carved down to --water-level - --depth;
heights are only ever lowered. Cliff flags of touched cells are recomputed with the engine's rule.

Each bridge is the shortest perpendicular crossing near its point whose ends, at least --bridge-margin past the
shore, sit on clear ground; --bridge-search limits how far along the course that crossing may move.
Trees, rocks, buildings and road segments that end up in the water or on a new bridge are removed.
"""

import argparse
import math
import shutil
import sys
from collections import deque
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from inspect_map import MAP_HEIGHT_SCALE, MAP_XY_FACTOR, classify, point_in_polygon, water_polygons
from mapfile import Reader, Writer, parse_map, serialize_map
from populate import BRIDGE_POINT1, BRIDGE_POINT2, ROAD_POINT1, ROAD_POINT2, MapObj, load_defs, object_bytes, parse_objects, prop
from scale_map import default_out_dir, set_display_name
from terrain import build_blend_tiles, build_heightmap, parse_blend_tiles, parse_heightmap

CLIFF_SLOPE_LIMIT = 9.8  # PATHFIND_CLIFF_SLOPE_LIMIT_F in WorldHeightMap.cpp
SAMPLE_STEP = 30.0
OFF_MAP = 300.0
SHORE_OVERLAP = 30.0
BRIDGE_CLEARANCE = 50.0
BRIDGE_SEARCH = 8
BRIDGE_SPACING = 250.0
TIP_SCALE = 0.4
MOVE_PICK_RADIUS = 30.0

Point = Tuple[float, float]


def catmull_rom(points: List[Point], step: float) -> List[Point]:
    pts = [points[0]] + points + [points[-1]]
    out = []
    for i in range(1, len(pts) - 2):
        p0, p1, p2, p3 = pts[i - 1], pts[i], pts[i + 1], pts[i + 2]
        n = max(1, int(math.dist(p1, p2) // step))
        for k in range(n):
            t = k / n
            t2, t3 = t * t, t * t * t
            out.append(tuple(0.5 * (2 * p1[j] + (-p0[j] + p2[j]) * t + (2 * p0[j] - 5 * p1[j] + 4 * p2[j] - p3[j]) * t2
                                    + (-p0[j] + 3 * p1[j] - 3 * p2[j] + p3[j]) * t3) for j in range(2)))
    out.append(points[-1])
    return out


def segment_distance(px, py, ax, ay, bx, by) -> float:
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


class Terrain:
    def __init__(self, hm, bd):
        self.hm = hm
        self.bd = bd
        self.heights = bytearray(hm.data)
        self.cliff = bytearray(bd.cliff_state)
        self.stride = (hm.width + 7) // 8
        self.touched = set()

    def index(self, x: float, y: float) -> Tuple[int, int]:
        b = self.hm.border
        ix = min(max(int(round(x / MAP_XY_FACTOR)) + b, 0), self.hm.width - 1)
        iy = min(max(int(round(y / MAP_XY_FACTOR)) + b, 0), self.hm.height - 1)
        return ix, iy

    def height(self, x: float, y: float) -> float:
        b = self.hm.border
        fx = min(max(x / MAP_XY_FACTOR + b, 0.0), self.hm.width - 1.001)
        fy = min(max(y / MAP_XY_FACTOR + b, 0.0), self.hm.height - 1.001)
        ix, iy = int(fx), int(fy)
        tx, ty = fx - ix, fy - iy
        w = self.hm.width
        h00, h10 = self.heights[iy * w + ix], self.heights[iy * w + ix + 1]
        h01, h11 = self.heights[(iy + 1) * w + ix], self.heights[(iy + 1) * w + ix + 1]
        top = h00 + (h10 - h00) * tx
        bottom = h01 + (h11 - h01) * tx
        return (top + (bottom - top) * ty) * MAP_HEIGHT_SCALE

    def lower(self, ix: int, iy: int, z: float) -> bool:
        value = max(0, int(z / MAP_HEIGHT_SCALE))
        i = iy * self.hm.width + ix
        if value >= self.heights[i]:
            return False
        self.heights[i] = value
        self.touched.add((ix, iy))
        return True

    def raise_to(self, ix: int, iy: int, z: float) -> bool:
        value = min(255, int(math.ceil(z / MAP_HEIGHT_SCALE)))
        i = iy * self.hm.width + ix
        if value <= self.heights[i]:
            return False
        self.heights[i] = value
        self.touched.add((ix, iy))
        return True

    def cells_near(self, ax: float, ay: float, bx: float, by: float, reach: float):
        """Grid vertices (ix, iy, x, y) within reach of the box spanned by a and b."""
        b = self.hm.border
        ix0, iy0 = self.index(min(ax, bx) - reach, min(ay, by) - reach)
        ix1, iy1 = self.index(max(ax, bx) + reach, max(ay, by) + reach)
        for iy in range(iy0, iy1 + 1):
            for ix in range(ix0, ix1 + 1):
                yield ix, iy, (ix - b) * MAP_XY_FACTOR, (iy - b) * MAP_XY_FACTOR

    def update_cliffs(self) -> int:
        w = self.hm.width
        cells = {(x + dx, y + dy) for x, y in self.touched for dx in (-1, 0) for dy in (-1, 0)}
        changed = 0
        for cx, cy in cells:
            if not (0 <= cx < w - 1 and 0 <= cy < self.hm.height - 1):
                continue
            corners = [self.heights[(cy + j) * w + cx + i] * MAP_HEIGHT_SCALE for i in (0, 1) for j in (0, 1)]
            is_cliff = max(corners) - min(corners) > CLIFF_SLOPE_LIMIT
            byte, bit = cy * self.stride + (cx >> 3), 1 << (cx & 7)
            if bool(self.cliff[byte] & bit) != is_cliff:
                self.cliff[byte] ^= bit
                changed += 1
        return changed


class River:
    def __init__(self, samples: List[Point]):
        self.samples = samples
        n = len(samples)
        self.normals = []
        for i in range(n):
            ax, ay = samples[max(i - 1, 0)]
            bx, by = samples[min(i + 1, n - 1)]
            length = math.hypot(bx - ax, by - ay) or 1.0
            self.normals.append((-(by - ay) / length, (bx - ax) / length))
        self.left: List[float] = []
        self.right: List[float] = []
        self.core = range(n)

    def nearest(self, x: float, y: float) -> int:
        return min(range(len(self.samples)), key=lambda i: math.dist(self.samples[i], (x, y)))

    def bank_points(self) -> Tuple[List[Point], List[Point]]:
        left, right = [], []
        for (x, y), (nx, ny), wl, wr in zip(self.samples, self.normals, self.left, self.right):
            left.append((x + nx * wl, y + ny * wl))
            right.append((x - nx * wr, y - ny * wr))
        return left, right


def shore_distance(terrain: Terrain, x, y, nx, ny, level: float, limit: float) -> Optional[float]:
    t = 0.0
    while t <= limit:
        if terrain.height(x + nx * t, y + ny * t) >= level:
            return t
        t += 5.0
    return None


def build_course(fractions: List[Point], size: Point) -> List[Point]:
    pts = [(fx * size[0], fy * size[1]) for fx, fy in fractions]

    def extend(edge: Point, inner: Point, frac: Point) -> Point:
        if not any(f <= 0.0 or f >= 1.0 for f in frac):
            return edge
        dx, dy = edge[0] - inner[0], edge[1] - inner[1]
        length = math.hypot(dx, dy) or 1.0
        return edge[0] + dx / length * OFF_MAP, edge[1] + dy / length * OFF_MAP

    pts[0] = extend(pts[0], pts[1], fractions[0])
    pts[-1] = extend(pts[-1], pts[-2], fractions[-1])
    return catmull_rom(pts, SAMPLE_STEP)


def extend_inner_ends(samples: List[Point], fractions: List[Point], reach: float) -> "River":
    """Continue a course past ends that stop inside the map, so the water polygon covers the carved, rounded end."""
    def tail(end: Point, inner: Point) -> List[Point]:
        dx, dy = end[0] - inner[0], end[1] - inner[1]
        length = math.hypot(dx, dy) or 1.0
        steps = int(reach // SAMPLE_STEP) + 1
        return [(end[0] + dx / length * SAMPLE_STEP * k, end[1] + dy / length * SAMPLE_STEP * k)
                for k in range(1, steps + 1)]

    def inside(frac: Point) -> bool:
        return all(0.0 < f < 1.0 for f in frac)

    head = list(reversed(tail(samples[0], samples[1]))) if inside(fractions[0]) else []
    end = tail(samples[-1], samples[-2]) if inside(fractions[-1]) else []
    river = River(head + samples + end)
    river.core = range(len(head), len(head) + len(samples))
    return river


def fit_banks(river: River, terrain: Terrain, level: float, min_half: float, max_half: float) -> None:
    """Half width per side: to the first ground above the water, smoothed, and narrowed on inner bends."""
    raw = {"left": [], "right": []}
    for (x, y), (nx, ny) in zip(river.samples, river.normals):
        for side, sign in (("left", 1), ("right", -1)):
            d = shore_distance(terrain, x, y, sign * nx, sign * ny, level + 0.5, max_half)
            raw[side].append(max(min_half, (d if d is not None else max_half)) + SHORE_OVERLAP)
    n = len(river.samples)
    for side in ("left", "right"):
        values = raw[side]
        smooth = [sum(values[max(0, i - 2):i + 3]) / len(values[max(0, i - 2):i + 3]) for i in range(n)]
        setattr(river, side, [max(s, v) for s, v in zip(smooth, values)])
    for i in range(1, n - 1):
        (ax, ay), (bx, by), (cx, cy) = river.samples[i - 1], river.samples[i], river.samples[i + 1]
        turn = (bx - ax) * (cy - by) - (by - ay) * (cx - bx)
        a1, a2 = math.atan2(by - ay, bx - ax), math.atan2(cy - by, cx - bx)
        bend = abs((a2 - a1 + math.pi) % (2 * math.pi) - math.pi)
        if bend < 1e-3:
            continue
        radius = SAMPLE_STEP / bend
        inner = "left" if turn > 0 else "right"
        values = getattr(river, inner)
        values[i] = min(values[i], 0.9 * radius)


def carve(river: River, terrain: Terrain, level: float, depth: float, min_half: float, ramp: float,
          taper: float = 0.0) -> float:
    """Lower ground along the course so the channel is at least min_half wide, blending back to the original ground
    over ramp. Over the first taper units both narrow towards TIP_SCALE, so a free tip can end close to slopes it must
    not cut. Returns the deepest cut."""
    bed = max(0.0, level - depth)
    deepest = 0.0
    best = {}
    pts = river.samples
    along = 0.0
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        scale = 1.0 if taper <= 0 else TIP_SCALE + (1.0 - TIP_SCALE) * min(1.0, along / taper)
        along += math.dist((ax, ay), (bx, by))
        half, blend = min_half * scale, ramp * scale
        for ix, iy, x, y in terrain.cells_near(ax, ay, bx, by, half + blend):
            d = segment_distance(x, y, ax, ay, bx, by)
            s = 0.0 if d <= half else (d - half) / blend
            if s < best.get((ix, iy), 1.0):
                best[(ix, iy)] = s
    for (ix, iy), s in best.items():
        before = terrain.heights[iy * terrain.hm.width + ix] * MAP_HEIGHT_SCALE
        target = bed + (before - bed) * s * s * (3 - 2 * s)
        if terrain.lower(ix, iy, target):
            deepest = max(deepest, before - target)
    return deepest


def smoothstep(s: float) -> float:
    s = min(max(s, 0.0), 1.0)
    return s * s * (3 - 2 * s)


def carve_harbor(top: Point, rivers: List[River], terrain: Terrain, level: float, half: float, pad: float,
                 wall: float) -> Tuple[Point, float]:
    """Cut a corridor from top (on high ground) straight down to the nearest course point: a ramp, then a flat pad
    at level that meets the water, so a shipyard has shore close to a base. Returns the shore point and the ramp
    slope per cell."""
    shore = min((p for rv in rivers for p in rv.samples), key=lambda p: math.dist(p, top))
    length = math.dist(shore, top)
    if length <= pad + 50:
        raise ValueError(f"harbor top {top} is only {length:.0f} from the water; it needs more than {pad + 50:.0f}")
    ux, uy = (top[0] - shore[0]) / length, (top[1] - shore[1]) / length
    top_height = terrain.height(*top)
    ramp = length - pad
    for ix, iy, x, y in terrain.cells_near(*shore, *top, half + wall):
        t = (x - shore[0]) * ux + (y - shore[1]) * uy
        d = abs((x - shore[0]) * uy - (y - shore[1]) * ux)
        if t < -half or t > length or d > half + wall:
            continue
        profile = level + (top_height - level) * min(1.0, max(0.0, t - pad) / ramp)
        before = terrain.heights[iy * terrain.hm.width + ix] * MAP_HEIGHT_SCALE
        s = max(smoothstep((d - half) / wall), smoothstep((t - length + wall) / wall) if t > length - wall else 0.0)
        terrain.lower(ix, iy, profile + (before - profile) * s)
    return shore, (top_height - level) / ramp * MAP_XY_FACTOR


def raise_bridge_ends(span: Tuple[Point, Point], terrain: Terrain, height: float, half: float) -> float:
    """Raise the ground at and behind each bridge end to height, so the deck clears boats. The river side is left
    alone (an abutment), so the channel keeps its width. Returns the largest rise."""
    flat, run, wall = 30.0, 100.0, 40.0
    rise = 0.0
    for end, other in (span, span[::-1]):
        length = math.dist(end, other) or 1.0
        ux, uy = (end[0] - other[0]) / length, (end[1] - other[1]) / length
        far = (end[0] + ux * (flat + run), end[1] + uy * (flat + run))
        for ix, iy, x, y in terrain.cells_near(*end, *far, half + wall):
            t = (x - end[0]) * ux + (y - end[1]) * uy
            d = abs((x - end[0]) * uy - (y - end[1]) * ux)
            if t < -15.0 or t > flat + run or d > half + wall:
                continue
            before = terrain.heights[iy * terrain.hm.width + ix] * MAP_HEIGHT_SCALE
            s = max(smoothstep((t - flat) / run), smoothstep((d - half) / wall))
            if terrain.raise_to(ix, iy, height + (before - height) * s):
                rise = max(rise, height - before)
    return rise


def polygon_bytes(name: str, trigger_id: int, river: River, level: int, version: int) -> bytes:
    left, right = river.bank_points()
    n = len(left) - 1
    points = list(reversed(left)) + right
    w = Writer()
    w.ascii(name)
    if version >= 4:
        w.ascii("")
    w.int(trigger_id)
    w.byte(1)
    w.byte(1)
    w.int(n)
    w.int(len(points))
    for x, y in points:
        w.int(round(x))
        w.int(round(y))
        w.int(level)
    return w.result()


def add_polygons(chunk, polygons: List[Tuple[str, River]], level: int) -> None:
    r = Reader(chunk.data)
    count = r.int()
    max_id = 0
    for _ in range(count):
        r.ascii()
        if chunk.version >= 4:
            r.ascii()
        max_id = max(max_id, r.int())
        r.byte()
        if chunk.version >= 3:
            r.byte()
            r.int()
        for _ in range(r.int()):
            r.int(), r.int(), r.int()
    if chunk.version < 3:
        raise ValueError("PolygonTriggers version without river support")
    body = bytes(chunk.data[4:])
    extra = b"".join(polygon_bytes(name, max_id + 1 + i, river, level, chunk.version)
                     for i, (name, river) in enumerate(polygons))
    w = Writer()
    w.int(count + len(polygons))
    chunk.data = w.result() + body + extra


def place_bridge(at: Point, rivers: List[River], terrain: Terrain, grid, level: float, margin: float,
                 placed: List[Tuple[Point, Point]], search: int = BRIDGE_SEARCH):
    """Shortest crossing within search samples of the nearest course point whose ends sit on clear ground."""
    river = min(rivers, key=lambda rv: math.dist(rv.samples[rv.nearest(*at)], at))
    centre = river.nearest(*at)
    rows, cols = len(grid), len(grid[0])

    def clear(x: float, y: float) -> bool:
        cx, cy = int(x // MAP_XY_FACTOR), int(y // MAP_XY_FACTOR)
        return all(0 <= cx + dx < cols and 0 <= cy + dy < rows and grid[cy + dy][cx + dx] == 0
                   for dx in (-2, 0, 2) for dy in (-2, 0, 2))

    best = None
    for i in range(max(river.core.start, centre - search), min(river.core.stop, centre + search + 1)):
        (x, y), (nx, ny) = river.samples[i], river.normals[i]
        if any(segment_distance(x, y, *a, *b) < BRIDGE_SPACING for a, b in placed):
            continue
        shores = [shore_distance(terrain, x, y, sign * nx, sign * ny, level + 0.5, 800.0) for sign in (1, -1)]
        if None in shores:
            continue
        ends = []
        for sign, shore in zip((1, -1), shores):
            t = shore + margin
            while t <= shore + 3 * margin and not clear(x + sign * nx * t, y + sign * ny * t):
                t += 10.0
            ends.append((x + sign * nx * t, y + sign * ny * t))
        if all(clear(*e) for e in ends) and (best is None or math.dist(*ends) < math.dist(*best)):
            best = ends
    if best is None:
        raise ValueError(f"no bridge site with clear ground at both ends near {at}")
    return best[1], best[0]


def connectivity(grid, cols, rows, starts: List[Point], spans) -> Tuple[int, int, List[bool]]:
    """Ground reachability from the first start, with bridge spans passable. Returns (reached, clear, per start)."""
    passable = [bytearray(1 if v == 0 else 0 for v in row) for row in grid]
    for (ax, ay), (bx, by) in spans:
        steps = int(math.dist((ax, ay), (bx, by)) / 5) + 1
        for k in range(steps + 1):
            px, py = ax + (bx - ax) * k / steps, ay + (by - ay) * k / steps
            cx, cy = int(px // MAP_XY_FACTOR), int(py // MAP_XY_FACTOR)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    if 0 <= cx + dx < cols and 0 <= cy + dy < rows:
                        passable[cy + dy][cx + dx] = 1
    sx, sy = int(starts[0][0] // MAP_XY_FACTOR), int(starts[0][1] // MAP_XY_FACTOR)
    seen = [bytearray(cols) for _ in range(rows)]
    queue = deque([(sx, sy)])
    seen[sy][sx] = 1
    reached = 0
    while queue:
        x, y = queue.popleft()
        reached += 1
        for nx_, ny_ in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if 0 <= nx_ < cols and 0 <= ny_ < rows and not seen[ny_][nx_] and passable[ny_][nx_]:
                seen[ny_][nx_] = 1
                queue.append((nx_, ny_))
    clear = sum(sum(row) for row in passable)
    return reached, clear, [bool(seen[int(y // MAP_XY_FACTOR)][int(x // MAP_XY_FACTOR)]) for x, y in starts]


def water_regions(grid, cols, rows) -> List[List[Tuple[int, int]]]:
    seen = [bytearray(cols) for _ in range(rows)]
    regions = []
    for y0 in range(rows):
        for x0 in range(cols):
            if grid[y0][x0] != 2 or seen[y0][x0]:
                continue
            cells = []
            stack = [(x0, y0)]
            seen[y0][x0] = 1
            while stack:
                x, y = stack.pop()
                cells.append((x, y))
                for nx_, ny_ in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                    if 0 <= nx_ < cols and 0 <= ny_ < rows and not seen[ny_][nx_] and grid[ny_][nx_] == 2:
                        seen[ny_][nx_] = 1
                        stack.append((nx_, ny_))
            regions.append(cells)
    return regions


def fill_pockets(terrain: Terrain, regions: List[List[Tuple[int, int]]], level: float, largest: int = 40) -> int:
    """Raise small water pockets left on carved banks just above the water; they block ground units and no boat can
    reach them."""
    b = terrain.hm.border
    filled = 0
    for cells in regions:
        if len(cells) > largest:
            continue
        for cx, cy in cells:
            for dx in (0, 1):
                for dy in (0, 1):
                    terrain.raise_to(cx + b + dx, cy + b + dy, level + 1.0)
        filled += len(cells)
    return filled


def parse_points(text: str) -> List[Point]:
    return [tuple(float(v) for v in pair.split(",")) for pair in text.split() if "=" not in pair]


def parse_course(text: str, defaults: Dict[str, float]) -> Tuple[List[Point], Dict[str, float]]:
    options = dict(defaults)
    for token in text.split():
        if "=" in token:
            key, value = token.split("=", 1)
            if key not in options:
                raise ValueError(f"unknown course setting '{key}'")
            options[key] = float(value)
    return parse_points(text), options


def add_river(raw: bytes, courses: List[Tuple[List[Point], Dict[str, float]]], bridges: List[Point], level: float,
              depth: float, bridge_template: str, bridge_margin: float, ini_big: Path, harbors: List[Point] = (),
              harbor_half: float = 90.0, harbor_pad: float = 200.0, bridge_end_height: Optional[float] = None,
              moves: List[Tuple[str, Point]] = (), bridge_search: int = BRIDGE_SEARCH):
    mf = parse_map(raw)
    names, ids = mf.names(), mf.ids()
    hm = parse_heightmap(mf.get("HeightMapData"))
    bd = parse_blend_tiles(mf.get("BlendTileData"), hm.width, hm.height)
    if water_polygons(mf.get("PolygonTriggers")):
        raise ValueError("map already has water areas")
    terrain = Terrain(hm, bd)
    cols, rows = hm.width - 2 * hm.border, hm.height - 2 * hm.border
    size = (cols * MAP_XY_FACTOR, rows * MAP_XY_FACTOR)

    rivers = [River(build_course(points, size)) for points, _ in courses]
    harbor_info = [carve_harbor((hx * size[0], hy * size[1]), rivers, terrain, level + 3.0, harbor_half, harbor_pad,
                                40.0) for hx, hy in harbors]
    deepest = max(carve(rv, terrain, level, depth, opts["half"], opts["ramp"], opts["taper"])
                  for rv, (_, opts) in zip(rivers, courses))
    rivers = [extend_inner_ends(rv.samples, points, (opts["half"] + opts["ramp"]) * (TIP_SCALE if opts["taper"] else 1.0)
                                + SHORE_OVERLAP)
              for rv, (points, opts) in zip(rivers, courses)]
    for rv, (_, opts) in zip(rivers, courses):
        fit_banks(rv, terrain, level, opts["half"], opts["max"])
    cliff_changes = terrain.update_cliffs()

    hm.data = bytes(terrain.heights)
    bd.cliff_state = bytes(terrain.cliff)
    mf.replace(build_heightmap(hm))
    mf.replace(build_blend_tiles(bd))
    add_polygons(mf.get("PolygonTriggers"), [(f"River {i + 1}", rv) for i, rv in enumerate(rivers)], round(level))

    polygons = water_polygons(mf.get("PolygonTriggers"))
    grid, _, _, water_cells = classify(hm, bd, polygons)
    pockets = fill_pockets(terrain, water_regions(grid, cols, rows), level)
    if pockets:
        cliff_changes += terrain.update_cliffs()
        hm.data = bytes(terrain.heights)
        bd.cliff_state = bytes(terrain.cliff)
        mf.replace(build_heightmap(hm))
        mf.replace(build_blend_tiles(bd))
        grid, _, _, water_cells = classify(hm, bd, polygons)
    uncovered = 0
    for cy in range(rows):
        for cx in range(cols):
            px, py = (cx + 0.5) * MAP_XY_FACTOR, (cy + 0.5) * MAP_XY_FACTOR
            if grid[cy][cx] == 0 and terrain.height(px, py) < level:
                uncovered += not any(point_in_polygon(px, py, poly) for _, poly in polygons)

    objects = parse_objects(mf.get("ObjectsList"), names)
    for key, (fx, fy) in moves:
        template, _, at = key.partition("@")
        if at:
            ax, ay = parse_points(at)[0]
            hits = [o for o in objects if o.name == template and not o.flags
                    and math.hypot(o.x - ax * size[0], o.y - ay * size[1]) < MOVE_PICK_RADIUS]
        else:
            hits = [o for o in objects if key in (prop(o, names, "waypointName"), prop(o, names, "objectName"))]
        if len(hits) != 1:
            raise ValueError(f"--move {key}: {len(hits)} objects match")
        hits[0].x, hits[0].y = fx * size[0], fy * size[1]
    spans = []
    pending = None
    for obj in objects:
        if obj.flags & BRIDGE_POINT1:
            pending = obj
        elif obj.flags & BRIDGE_POINT2 and pending is not None:
            spans.append(((pending.x, pending.y), (obj.x, obj.y)))
            pending = None
    template = next((o for o in objects if o.name == bridge_template and o.flags & BRIDGE_POINT1), None)
    template = template or next(o for o in objects if not o.flags and prop(o, names, "originalOwner") is not None)
    new_spans: List[Tuple[Point, Point]] = []
    for bx, by in bridges:
        new_spans.append(place_bridge((bx * size[0], by * size[1]), rivers, terrain, grid, level, bridge_margin,
                                      spans + new_spans, bridge_search))

    end_rise = 0.0
    if bridge_end_height is not None:
        for span in new_spans:
            end_rise = max(end_rise, raise_bridge_ends(span, terrain, bridge_end_height, 70.0))
        terrain.update_cliffs()
        hm.data = bytes(terrain.heights)
        bd.cliff_state = bytes(terrain.cliff)
        mf.replace(build_heightmap(hm))
        mf.replace(build_blend_tiles(bd))
        grid, _, _, water_cells = classify(hm, bd, polygons)

    def flooded(obj: MapObj) -> bool:
        cx, cy = int(obj.x // MAP_XY_FACTOR), int(obj.y // MAP_XY_FACTOR)
        wet = 0 <= cx < cols and 0 <= cy < rows and grid[cy][cx] == 2
        return wet or any(segment_distance(obj.x, obj.y, *a, *b) < BRIDGE_CLEARANCE for a, b in new_spans)

    # A road segment is a ROAD_POINT1 object followed by its ROAD_POINT2; drop both if either end is under water.
    dropped_roads = set()
    for i in range(len(objects) - 1):
        a, b = objects[i], objects[i + 1]
        if a.flags & ROAD_POINT1 and b.flags & ROAD_POINT2 and (flooded(a) or flooded(b)):
            dropped_roads.update((i, i + 1))

    defs, _ = load_defs(ini_big)
    kept, removed = [], {}
    for i, obj in enumerate(objects):
        d = defs.get(obj.name.lower())
        movable = not obj.flags and prop(obj, names, "waypointName") is None
        if i in dropped_roads or (movable and flooded(obj)):
            if prop(obj, names, "objectName") or (d and {"TECH_BUILDING", "SUPPLY_SOURCE"} & d.kind_of):
                raise ValueError(f"{obj.name} at ({obj.x:.0f}, {obj.y:.0f}) would be flooded or bridged over")
            removed[obj.name] = removed.get(obj.name, 0) + 1
            continue
        kept.append(obj)

    uid = ids["uniqueID"]
    next_suffix = len(objects) + 10000
    out = bytearray()
    for obj in kept:
        out += object_bytes(obj, ids["Object"])
    for start, end in new_spans:
        for (x, y), flag in ((start, BRIDGE_POINT1), (end, BRIDGE_POINT2)):
            props = [(k, kind, f"{bridge_template} {next_suffix}" if k == uid else v) for k, kind, v in template.props]
            next_suffix += 1
            out += object_bytes(MapObj(bridge_template, x, y, 0.0, 0.0, flag, template.version, props), ids["Object"])
    mf.get("ObjectsList").data = bytes(out)
    set_display_name(mf)

    starts = [(o.x, o.y) for o in objects if (prop(o, names, "waypointName") or "").startswith("Player_")
              and (prop(o, names, "waypointName") or "").endswith("_Start")]
    reached, clear, start_ok = connectivity(grid, cols, rows, starts, spans + new_spans)
    _, _, start_ok_old = connectivity(grid, cols, rows, starts, spans)
    summary = {
        "rivers": [len(rv.samples) for rv in rivers],
        "water_cells": water_cells,
        "water_regions": len(water_regions(grid, cols, rows)),
        "pocket_cells_filled": pockets,
        "low_ground_outside_water": uncovered,
        "deepest_cut": round(deepest, 1),
        "carved_vertices": len(terrain.touched),
        "cliff_cells_changed": cliff_changes,
        "harbors": [((round(p[0]), round(p[1])), f"ramp {slope:.1f}/cell") for p, slope in harbor_info],
        "bridge_end_rise": round(end_rise, 1),
        "bridges": [((round(a[0]), round(a[1])), (round(b[0]), round(b[1])), round(math.dist(a, b)),
                     round(terrain.height(*a), 1), round(terrain.height(*b), 1)) for a, b in new_spans],
        "objects_removed": dict(sorted(removed.items(), key=lambda kv: -kv[1])[:12]),
        "objects_removed_total": sum(removed.values()),
        "ground_reachable": f"{reached}/{clear} clear cells",
        "starts_reachable": f"{sum(start_ok)}/{len(start_ok)}",
        "starts_reachable_without_new_bridges": f"{sum(start_ok_old)}/{len(start_ok_old)}",
    }
    return serialize_map(mf), summary


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--map-file", required=True, type=Path, help="source .map (a .tga next to it is copied)")
    p.add_argument("--name", required=True, help="name of the new map (folder and file name)")
    p.add_argument("--course", action="append", required=True, help="'x,y x,y ...' fractions; repeat per river")
    p.add_argument("--bridge", action="append", default=[], help="'x,y' fraction near a course; repeatable")
    p.add_argument("--bridge-template", default="KandaharBridge", help="bridge object (default KandaharBridge)")
    p.add_argument("--bridge-margin", type=float, default=50.0, help="bridge length past each shore")
    p.add_argument("--bridge-search", type=int, default=BRIDGE_SEARCH,
                   help="course samples either side of each --bridge point to search for the shortest crossing")
    p.add_argument("--bridge-clearance", type=float, default=28.0,
                   help="raise bridge ends to at least this far above the water so boats pass under; 0 keeps the ground")
    p.add_argument("--harbor", action="append", default=[],
                   help="'x,y' fraction on high ground; cuts a ramp and a flat shore pad from there to the nearest course")
    p.add_argument("--move", action="append", default=[],
                   help="'<waypoint or object name>=x,y' or '<template>@x,y=x,y' fractions; moves an object out of a course's way")
    p.add_argument("--harbor-half-width", type=float, default=90.0, help="harbor corridor half width")
    p.add_argument("--harbor-pad", type=float, default=200.0, help="flat pad length measured from the course line")
    p.add_argument("--water-level", type=float, default=7.0, help="water height (retail rivers use 7-8)")
    p.add_argument("--depth", type=float, default=7.0, help="carved bed depth below the water")
    p.add_argument("--min-half-width", type=float, default=30.0, help="carved channel half width (course: half=)")
    p.add_argument("--ramp", type=float, default=40.0, help="bank blend width past the carved channel (course: ramp=)")
    p.add_argument("--max-half-width", type=float, default=400.0, help="widest bank scan (course: max=)")
    p.add_argument("--out-dir", type=Path, default=None, help="parent of the <name> folder")
    p.add_argument("--ini-big", type=Path, default=Path.home() / "GeneralsX" / "GeneralsZH" / "INIZH.big")
    args = p.parse_args(argv)

    defaults = {"half": args.min_half_width, "ramp": args.ramp, "max": args.max_half_width, "taper": 0.0}
    try:
        courses = [parse_course(c, defaults) for c in args.course]
    except ValueError as e:
        p.error(str(e))
    if any(len(points) < 2 for points, _ in courses):
        p.error("each --course needs at least two points")
    bridges = [parse_points(b)[0] for b in args.bridge]
    raw = args.map_file.read_bytes()
    harbors = [parse_points(h)[0] for h in args.harbor]
    moves = [(key, parse_points(at)[0]) for key, _, at in (m.rpartition("=") for m in args.move)]
    end_height = args.water_level + args.bridge_clearance if args.bridge_clearance > 0 else None
    data, summary = add_river(raw, courses, bridges, args.water_level, args.depth, args.bridge_template,
                              args.bridge_margin, args.ini_big.expanduser(), harbors, args.harbor_half_width,
                              args.harbor_pad, end_height, moves, args.bridge_search)

    out_dir = (args.out_dir or default_out_dir()) / args.name
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{args.name}.map").write_bytes(data)
    preview = args.map_file.with_suffix(".tga")
    if preview.exists():
        shutil.copyfile(preview, out_dir / f"{args.name}.tga")
    for key, value in summary.items():
        print(f"{key}: {value}")
    print(f"written: {out_dir / (args.name + '.map')} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
