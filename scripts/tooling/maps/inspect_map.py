#!/usr/bin/env python3
"""Print size, tile-table and pathfinding estimates for a map, and optionally render it as a PNG.

Usage:
    inspect_map.py --big MapsZH.big --map "Twilight Flame" [--png out.png]
    inspect_map.py --map-file "Twilight Flame XL.map" --png out.png

The zone figure is an offline estimate: connected same-class regions (clear / water / cliff) inside
each 10x10 block of the pathfinding extent, i.e. the raw zone count before collapsing. The in-engine
number is logged by calculateZones in debug builds. Objects, bridges and obstacles are not modeled.
"""

import argparse
import struct
import sys
import zlib
from pathlib import Path
from typing import List, Tuple

from bigfile import BigArchive
from mapfile import Reader, parse_map, split_subchunks
from terrain import NUM_BLEND_TILES, NUM_CLIFF_INFO, parse_blend_tiles, parse_heightmap

BLOCK_SIZE = 10
MAP_HEIGHT_SCALE = 10.0 / 16.0
MAP_XY_FACTOR = 10.0


def water_polygons(chunk) -> List[Tuple[int, List[Tuple[int, int]]]]:
    r = Reader(chunk.data)
    polys = []
    for _ in range(r.int()):
        r.ascii()
        if chunk.version >= 4:
            r.ascii()
        r.int()
        is_water = r.byte()
        if chunk.version >= 3:
            r.byte()
            r.int()
        points = [(r.int(), r.int(), r.int()) for _ in range(r.int())]
        if is_water and len(points) >= 3:
            polys.append((points[0][2], [(x, y) for x, y, _ in points]))
    return polys


def point_in_polygon(px: float, py: float, poly: List[Tuple[int, int]]) -> bool:
    inside = False
    j = len(poly) - 1
    for i, (xi, yi) in enumerate(poly):
        xj, yj = poly[j]
        if (yi > py) != (yj > py) and px < (xj - xi) * (py - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def classify(hm, bd, polys) -> Tuple[List[bytearray], int, int, int]:
    """Class per pathfinding cell: 0 clear, 1 cliff, 2 water."""
    b = hm.border
    cols, rows = hm.width - 2 * b, hm.height - 2 * b
    stride = (hm.width + 7) // 8
    grid = []
    water_cells = cliff_cells = 0
    for cy in range(rows):
        row = bytearray(cols)
        iy = cy + b
        for cx in range(cols):
            ix = cx + b
            if bd.cliff_state[iy * stride + (ix >> 3)] & (1 << (ix & 7)):
                row[cx] = 1
                cliff_cells += 1
                continue
            if polys:
                z = hm.data[iy * hm.width + ix] * MAP_HEIGHT_SCALE
                wx, wy = (cx + 0.5) * MAP_XY_FACTOR, (cy + 0.5) * MAP_XY_FACTOR
                if any(z < level and point_in_polygon(wx, wy, poly) for level, poly in polys):
                    row[cx] = 2
                    water_cells += 1
        grid.append(row)
    return grid, cols, cliff_cells, water_cells


def count_block_zones(grid: List[bytearray], cols: int) -> Tuple[int, int]:
    rows = len(grid)
    zones = blocks = 0
    for by in range(0, rows, BLOCK_SIZE):
        for bx in range(0, cols, BLOCK_SIZE):
            blocks += 1
            y1, x1 = min(by + BLOCK_SIZE, rows), min(bx + BLOCK_SIZE, cols)
            seen = set()
            for sy in range(by, y1):
                for sx in range(bx, x1):
                    if (sx, sy) in seen:
                        continue
                    zones += 1
                    cls = grid[sy][sx]
                    stack = [(sx, sy)]
                    seen.add((sx, sy))
                    while stack:
                        x, y = stack.pop()
                        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                            if bx <= nx < x1 and by <= ny < y1 and (nx, ny) not in seen and grid[ny][nx] == cls:
                                seen.add((nx, ny))
                                stack.append((nx, ny))
    return zones, blocks


def write_png(path: Path, width: int, height: int, rgb: bytes) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    raw = b"".join(b"\x00" + rgb[y * width * 3:(y + 1) * width * 3] for y in range(height))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) +
                     chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def render(hm, bd, grid, path: Path) -> None:
    pixels = bytearray(hm.width * hm.height * 3)
    b = hm.border
    for y in range(hm.height):
        for x in range(hm.width):
            h = hm.data[y * hm.width + x]
            r = g = bl = h
            cx, cy = x - b, y - b
            if 0 <= cy < len(grid) and 0 <= cx < len(grid[0]):
                cls = grid[cy][cx]
                if cls == 1:
                    r, g, bl = min(255, h + 90), h // 2, h // 2
                elif cls == 2:
                    r, g, bl = h // 3, h // 2, min(255, h + 120)
            i = (y * hm.width + x) * 3
            pixels[i:i + 3] = bytes((r, g, bl))
    write_png(path, hm.width, hm.height, bytes(pixels))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--big")
    src.add_argument("--map-file")
    p.add_argument("--map")
    p.add_argument("--png", type=Path)
    p.add_argument("--no-zones", action="store_true")
    args = p.parse_args(argv)
    if args.big:
        if not args.map:
            p.error("--big requires --map")
        archive = BigArchive(Path(args.big).expanduser())
        raw = archive.read(archive.find(f"{args.map}\\{args.map}.map"))
    else:
        raw = Path(args.map_file).read_bytes()

    mf = parse_map(raw)
    hm = parse_heightmap(mf.get("HeightMapData"))
    bd = parse_blend_tiles(mf.get("BlendTileData"), hm.width, hm.height)
    names = mf.names()
    objects = len(split_subchunks(mf.get("ObjectsList").data, 0, names))
    polys = water_polygons(mf.get("PolygonTriggers"))
    cols, rows = hm.width - 2 * hm.border, hm.height - 2 * hm.border

    print(f"size: {hm.width}x{hm.height} border {hm.border} boundaries {hm.boundaries}")
    print(f"pathfind cells: {cols}x{rows} = {cols * rows}")
    print(f"blend entries: {len(bd.blend_table) + 1}/{NUM_BLEND_TILES}  cliff entries: {len(bd.cliff_table) + 1}/{NUM_CLIFF_INFO}"
          f"  texture classes: {len(bd.classes)}")
    print(f"cells with blend: {sum(1 for v in bd.blends if v)}  with extra blend: {sum(1 for v in bd.extra_blends if v)}"
          f"  with cliff info: {sum(1 for v in bd.cliff_ndx if v)}")
    print(f"objects: {objects}  water polygons: {len(polys)}")

    if not args.no_zones or args.png:
        grid, _, cliff_cells, water_cells = classify(hm, bd, polys)
        print(f"cliff cells: {cliff_cells}  water cells: {water_cells}")
        if not args.no_zones:
            zones, blocks = count_block_zones(grid, cols)
            print(f"estimated raw zones: {zones} in {blocks} blocks (limit before widening: 16383)")
        if args.png:
            render(hm, bd, grid, args.png)
            print(f"png: {args.png}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
