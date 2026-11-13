#!/usr/bin/env python3
"""Add trees, rocks and civilian buildings to a scaled map so object density matches the source map.

Scaling spreads the original objects over a larger area. populate() adds copies until each category is back
to its original count per area:
- trees and rocks are placed between same-kind neighbours, so forests, rows and rock fields keep their shape;
- civilian buildings (including garrisonable ones, with their bibs) are placed near a source building.

Rocks and buildings block pathfinding, so they are only placed on flat open ground away from cliffs, water,
roads, bridges, waypoints, player start areas, supply docks and tech buildings. Optimized trees are client-side
only and get looser rules. Tech buildings, supply docks and scripted (named) objects are never copied.
"""

import math
import random
import re
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from bigfile import BigArchive
from inspect_map import MAP_HEIGHT_SCALE, MAP_XY_FACTOR, classify, water_polygons
from mapfile import Chunk, MapFile, Reader, Writer, read_dict, split_subchunks, write_dict

ROAD_FLAGS = 0x02 | 0x04 | 0x08 | 0x40 | 0x80
ROAD_POINT1, ROAD_POINT2 = 0x02, 0x04
BRIDGE_POINT1, BRIDGE_POINT2 = 0x10, 0x20

TREE, ROCK, BUILDING = "tree", "rock", "building"


@dataclass
class ObjectDef:
    kind_of: frozenset
    sorting: str
    radius: float
    fence: bool
    garrison: bool


@dataclass
class Rules:
    terrain_margin: float   # clear (non-cliff, non-water) ground required around the footprint
    max_slope: float        # height range allowed under the footprint, in world units
    road_gap: float
    object_gap: float
    start_radius: float
    resource_radius: float
    waypoint_gap: float


RULES = {
    TREE: Rules(terrain_margin=5, max_slope=1e9, road_gap=12, object_gap=4, start_radius=300,
                resource_radius=120, waypoint_gap=0),
    ROCK: Rules(terrain_margin=30, max_slope=15, road_gap=30, object_gap=30, start_radius=450,
                resource_radius=200, waypoint_gap=60),
    BUILDING: Rules(terrain_margin=40, max_slope=8, road_gap=35, object_gap=50, start_radius=500,
                    resource_radius=250, waypoint_gap=80),
}


@dataclass
class MapObj:
    name: str
    x: float
    y: float
    z: float
    angle: float
    flags: int
    version: int
    props: list
    radius: float = 0.0
    category: Optional[str] = None
    group: List["MapObj"] = field(default_factory=list)  # bibs and other parts sharing the position


def load_defs(ini_big: Path) -> Tuple[Dict[str, ObjectDef], Dict[str, float]]:
    """Object definitions from INIZH.big (ObjectReskin resolved) and road widths by road name."""
    archive = BigArchive(ini_big)
    raw: Dict[str, Tuple[Optional[str], str]] = {}
    roads: Dict[str, float] = {}
    for name in archive.names():
        low = name.lower()
        if low.endswith("roads.ini") and "\\default\\" not in low:
            text = archive.read(archive.find(name)).decode("latin-1")
            for block in re.split(r"(?m)^(?=Road\s)", text):
                head = re.match(r"Road\s+(\S+)", block)
                width = re.search(r"(?m)^\s*RoadWidth\s*=\s*([\d.]+)", block)
                if head and width:
                    roads[head.group(1).lower()] = float(width.group(1))
        if "\\object\\" not in low or not low.endswith(".ini"):
            continue
        text = archive.read(archive.find(name)).decode("latin-1")
        for block in re.split(r"(?m)^(?=Object\s|ObjectReskin\s)", text):
            m = re.match(r"(Object|ObjectReskin)\s+(\S+)(?:\s+(\S+))?", block)
            if not m:
                continue
            parent = m.group(3) if m.group(1) == "ObjectReskin" else None
            raw[m.group(2).lower()] = (parent.lower() if parent else None, block)

    def number(text: str) -> float:
        # Retail INIs contain values like "18.5.0"; the engine reads the leading number.
        m = re.match(r"[-+]?\d*\.?\d+", text)
        return float(m.group(0)) if m else 0.0

    def field_of(block: str, key: str) -> Optional[str]:
        f = re.search(rf"(?m)^\s*{key}\s*=\s*([^;\r\n]*)", block)
        return f.group(1).strip() if f else None

    defs: Dict[str, ObjectDef] = {}

    def resolve(key: str, depth: int = 0) -> Optional[ObjectDef]:
        if key in defs:
            return defs[key]
        if key not in raw or depth > 8:
            return None
        parent, block = raw[key]
        base = resolve(parent, depth + 1) if parent else None
        kind = field_of(block, "KindOf")
        sorting = field_of(block, "EditorSorting")
        geometry = (field_of(block, "Geometry") or "").upper()
        major = field_of(block, "GeometryMajorRadius")
        minor = field_of(block, "GeometryMinorRadius")
        if major is not None:
            maj = number(major)
            mnr = number(minor) if minor is not None else maj
            radius = math.hypot(maj, mnr) if geometry == "BOX" else maj
        else:
            radius = base.radius if base else 0.0
        d = ObjectDef(
            kind_of=frozenset(kind.upper().split()) if kind is not None else (base.kind_of if base else frozenset()),
            sorting=(sorting or (base.sorting if base else "")).upper(),
            radius=radius,
            fence=field_of(block, "FenceWidth") is not None or bool(base and base.fence),
            garrison=bool(re.search(r"=\s*GarrisonContain\b", block)) or bool(base and base.garrison),
        )
        defs[key] = d
        return d

    for key in list(raw):
        resolve(key)
    return defs, roads


def parse_objects(chunk: Chunk, names: Dict[int, str]) -> List[MapObj]:
    out = []
    for sub in split_subchunks(chunk.data, 0, names):
        r = Reader(sub.data)
        x, y, z, angle = r.real(), r.real(), r.real(), r.real()
        flags = r.int()
        name = r.ascii()
        out.append(MapObj(name, x, y, z, angle, flags, sub.version, read_dict(r)))
    return out


def object_bytes(obj: MapObj, object_id: int) -> bytes:
    w = Writer()
    w.bytes(struct.pack("<ffff", obj.x, obj.y, obj.z, obj.angle))
    w.int(obj.flags)
    w.ascii(obj.name)
    write_dict(w, obj.props)
    data = w.result()
    return struct.pack("<IHi", object_id, obj.version, len(data)) + data


def prop(obj: MapObj, names: Dict[int, str], key: str):
    for k, _, v in obj.props:
        if names.get(k) == key:
            return v
    return None


def categorize(obj: MapObj, d: Optional[ObjectDef], names: Dict[int, str]) -> Optional[str]:
    if d is None or obj.flags or prop(obj, names, "objectName") or prop(obj, names, "waypointName"):
        return None
    if d.fence or {"TECH_BUILDING", "SUPPLY_SOURCE", "CAPTURABLE", "BRIDGE", "BRIDGE_TOWER"} & d.kind_of:
        return None
    if "OPTIMIZED_TREE" in d.kind_of or "SHRUBBERY" in d.kind_of:
        return TREE
    if d.sorting == "MISC_NATURAL" and "IMMOBILE" in d.kind_of:
        return ROCK
    if d.sorting == "STRUCTURE" and "STRUCTURE" in d.kind_of and d.radius > 0:
        return BUILDING
    return None


def segment_distance(px, py, ax, ay, bx, by) -> float:
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


class SpatialGrid:
    def __init__(self, cell: float = 100.0):
        self.cell = cell
        self.items: Dict[Tuple[int, int], list] = {}

    def add(self, x, y, payload):
        self.items.setdefault((int(x // self.cell), int(y // self.cell)), []).append((x, y, payload))

    def near(self, x, y, radius):
        c = self.cell
        for gx in range(int((x - radius) // c), int((x + radius) // c) + 1):
            for gy in range(int((y - radius) // c), int((y + radius) // c) + 1):
                for item in self.items.get((gx, gy), ()):
                    if math.hypot(item[0] - x, item[1] - y) <= radius:
                        yield item


class Placer:
    def __init__(self, hm, bd, mf: MapFile, objects: List[MapObj], defs, roads, names):
        self.hm = hm
        polys = water_polygons(mf.get("PolygonTriggers"))
        self.grid, self.cols, _, _ = classify(hm, bd, polys)
        self.rows = len(self.grid)
        bx, by = hm.boundaries[0] if hm.boundaries else (self.cols, self.rows)
        self.limit = (bx * MAP_XY_FACTOR, by * MAP_XY_FACTOR)
        self.blockers = SpatialGrid()
        self.trees = SpatialGrid(50.0)
        self.waypoints = SpatialGrid()
        self.starts: List[Tuple[float, float]] = []
        self.resources: List[Tuple[float, float]] = []
        self.segments: List[Tuple[float, float, float, float, float]] = []

        pending_road = pending_bridge = None
        for obj in objects:
            d = defs.get(obj.name.lower())
            if obj.flags & ROAD_POINT1:
                pending_road = obj
            elif obj.flags & ROAD_POINT2 and pending_road is not None:
                half = roads.get(pending_road.name.lower(), 40.0) / 2
                self.segments.append((pending_road.x, pending_road.y, obj.x, obj.y, half))
                pending_road = None
            if obj.flags & BRIDGE_POINT1:
                pending_bridge = obj
            elif obj.flags & BRIDGE_POINT2 and pending_bridge is not None:
                self.segments.append((pending_bridge.x, pending_bridge.y, obj.x, obj.y, 80.0))
                pending_bridge = None
            if obj.flags:
                continue
            wp = prop(obj, names, "waypointName")
            if wp is not None:
                if wp.startswith("Player_") and wp.endswith("_Start"):
                    self.starts.append((obj.x, obj.y))
                self.waypoints.add(obj.x, obj.y, None)
                continue
            if d is None:
                continue
            if {"TECH_BUILDING", "SUPPLY_SOURCE"} & d.kind_of:
                self.resources.append((obj.x, obj.y))
            if "OPTIMIZED_TREE" in d.kind_of or "SHRUBBERY" in d.kind_of:
                self.trees.add(obj.x, obj.y, d.radius)
            elif d.radius > 0 and "IMMOBILE" in d.kind_of:
                self.blockers.add(obj.x, obj.y, d.radius)

    def cell_class(self, x, y) -> int:
        cx, cy = int(x // MAP_XY_FACTOR), int(y // MAP_XY_FACTOR)
        if cx < 0 or cy < 0 or cx >= self.cols or cy >= self.rows:
            return 1
        return self.grid[cy][cx]

    def height(self, x, y) -> float:
        b = self.hm.border
        ix = min(max(int(x // MAP_XY_FACTOR) + b, 0), self.hm.width - 1)
        iy = min(max(int(y // MAP_XY_FACTOR) + b, 0), self.hm.height - 1)
        return self.hm.data[iy * self.hm.width + ix] * MAP_HEIGHT_SCALE

    def fits(self, x, y, radius, category) -> bool:
        rules = RULES[category]
        reach = radius + rules.terrain_margin
        margin = 2 * MAP_XY_FACTOR + reach
        if not (margin <= x <= self.limit[0] - margin and margin <= y <= self.limit[1] - margin):
            return False
        if any(math.hypot(x - sx, y - sy) < rules.start_radius for sx, sy in self.starts):
            return False
        if any(math.hypot(x - rx, y - ry) < rules.resource_radius + radius for rx, ry in self.resources):
            return False
        if any(segment_distance(x, y, *seg[:4]) < seg[4] + rules.road_gap + radius for seg in self.segments):
            return False
        if rules.waypoint_gap and any(True for _ in self.waypoints.near(x, y, rules.waypoint_gap + radius)):
            return False
        for ox, oy, other in self.blockers.near(x, y, radius + rules.object_gap + 60):
            if math.hypot(ox - x, oy - y) < radius + other + rules.object_gap:
                return False
        if category == TREE:
            for ox, oy, other in self.trees.near(x, y, radius + rules.object_gap + 10):
                if math.hypot(ox - x, oy - y) < radius + other + rules.object_gap:
                    return False
        lo, hi = 1e9, -1e9
        step = MAP_XY_FACTOR / 2
        n = int(reach // step) + 1
        for i in range(-n, n + 1):
            for j in range(-n, n + 1):
                px, py = x + i * step, y + j * step
                dist = math.hypot(i * step, j * step)
                if dist > reach:
                    continue
                if self.cell_class(px, py) != 0:
                    return False
                if dist <= radius + MAP_XY_FACTOR:
                    h = self.height(px, py)
                    lo, hi = min(lo, h), max(hi, h)
        return hi - lo <= rules.max_slope

    def occupy(self, x, y, radius, category):
        (self.trees if category == TREE else self.blockers).add(x, y, radius)


def median_neighbour_distance(points: List[MapObj]) -> float:
    if len(points) < 2:
        return 100.0
    grid = SpatialGrid()
    for p in points:
        grid.add(p.x, p.y, p)
    dists = []
    for p in points:
        radius = 50.0
        while radius < 3000:
            found = [math.hypot(q[0] - p.x, q[1] - p.y) for q in grid.near(p.x, p.y, radius) if q[2] is not p]
            if found:
                dists.append(min(found))
                break
            radius *= 2
    dists.sort()
    return dists[len(dists) // 2] if dists else 100.0


def populate(mf: MapFile, hm, bd, area_ratio: float, ini_big: Path, seed_text: str) -> Dict[str, int]:
    """Append objects to the (already scaled) ObjectsList. Returns how many were added per category."""
    names = mf.names()
    ids = mf.ids()
    defs, roads = load_defs(ini_big)
    chunk = mf.get("ObjectsList")
    objects = parse_objects(chunk, names)
    placer = Placer(hm, bd, mf, objects, defs, roads, names)
    rng = random.Random(zlib.crc32(seed_text.encode()))

    sources: Dict[str, List[MapObj]] = {TREE: [], ROCK: [], BUILDING: []}
    by_position: Dict[Tuple[int, int], List[MapObj]] = {}
    for obj in objects:
        d = defs.get(obj.name.lower())
        obj.category = categorize(obj, d, names)
        obj.radius = d.radius if d else 0.0
        if obj.category is None and d is not None and not obj.flags and d.sorting == "STRUCTURE" and d.radius == 0:
            by_position.setdefault((round(obj.x), round(obj.y)), []).append(obj)
        if obj.category:
            sources[obj.category].append(obj)
    for building in sources[BUILDING]:
        building.group = by_position.get((round(building.x), round(building.y)), [])

    next_suffix = 1 + max((int(m.group(1)) for o in objects
                           for m in [re.search(r"(\d+)$", str(prop(o, names, "uniqueID") or ""))] if m), default=0)
    uid_key = ids["uniqueID"]
    added_bytes = bytearray()
    added = {TREE: 0, ROCK: 0, BUILDING: 0, "garrisonable": 0}

    def emit(template: MapObj, x: float, y: float, angle: float) -> None:
        nonlocal next_suffix
        props = [(k, kind, f"{template.name} {next_suffix}" if k == uid_key else v)
                 for k, kind, v in template.props]
        next_suffix += 1
        clone = MapObj(template.name, x, y, template.z, angle, 0, template.version, props)
        added_bytes.extend(object_bytes(clone, ids["Object"]))

    for category, pool in sources.items():
        target = int(round(len(pool) * (area_ratio - 1)))
        if not pool or target <= 0:
            continue
        spacing = median_neighbour_distance(pool)
        neighbours = SpatialGrid()
        for p in pool:
            neighbours.add(p.x, p.y, p)
        attempts = 0
        while added[category] < target and attempts < target * 60:
            attempts += 1
            src = rng.choice(pool)
            if category == BUILDING:
                direction = rng.uniform(-math.pi, math.pi)
                dist = rng.uniform(2 * src.radius + RULES[BUILDING].object_gap, max(2.5 * spacing, 4 * src.radius + 60))
                x, y = src.x + dist * math.cos(direction), src.y + dist * math.sin(direction)
                template, angle = src, src.angle
            else:
                near = [q[2] for q in neighbours.near(src.x, src.y, 2.5 * spacing) if q[2] is not src]
                if near:
                    other = rng.choice(near)
                    t = rng.uniform(0.3, 0.7)
                    gap = math.hypot(other.x - src.x, other.y - src.y)
                    x = src.x + t * (other.x - src.x) + rng.gauss(0, 0.15 * gap)
                    y = src.y + t * (other.y - src.y) + rng.gauss(0, 0.15 * gap)
                    template = rng.choice((src, other))
                else:
                    direction = rng.uniform(-math.pi, math.pi)
                    dist = rng.uniform(spacing, 2 * spacing)
                    x, y = src.x + dist * math.cos(direction), src.y + dist * math.sin(direction)
                    template = src
                angle = rng.uniform(-math.pi, math.pi)
            radius = max(template.radius, 3.0)
            if not placer.fits(x, y, radius, category):
                continue
            placer.occupy(x, y, radius, category)
            emit(template, x, y, angle)
            for part in template.group:
                emit(part, x, y, part.angle)
            added[category] += 1
            if category == BUILDING and defs[template.name.lower()].garrison:
                added["garrisonable"] += 1

    chunk.data = bytes(chunk.data) + bytes(added_bytes)
    return added
