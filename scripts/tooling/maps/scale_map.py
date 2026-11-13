#!/usr/bin/env python3
"""Create a larger copy of a Generals / Zero Hour map, scaled per side (2 = 4x area, 1.4 = about 2x area).

Usage:
    scale_map.py --big ~/GeneralsX/GeneralsZH/MapsZH.big --map "Twilight Flame" --name "Twilight Flame XL"
    scale_map.py --big ~/GeneralsX/GeneralsZH/MapsZH.big --map "Twilight Flame" --name "Twilight Flame L" --scale 1.4
    scale_map.py --map-file Foo.map --name "Foo XL" --out-dir /tmp/maps

The output is written as <out-dir>/<name>/<name>.map plus the preview <name>.tga when one is available.
By default out-dir is the GeneralsX user Maps directory, which the map cache scans at startup.

What is scaled: height map, terrain textures and blends, cliff flags, objects, polygon triggers
(water and rivers), build lists. What is not: the 3D size of objects, resource density, player count.
Cliff texture-stretch records are dropped (cliff cells fall back to normal tiling).

Trees, rocks and civilian buildings are then added back to their source density (see populate.py), which
needs INIZH.big for object sizes and kinds. Tech buildings and supply docks are not added.
"""

import argparse
import os
import struct
import sys
from pathlib import Path
from typing import List, Optional

from bigfile import BigArchive
from populate import populate
from mapfile import (Chunk, MapFile, Reader, Writer, parse_map, read_dict, serialize_map,
                     split_subchunks, write_dict)
from terrain import (NUM_BLEND_TILES, NUM_CLIFF_INFO, build_blend_tiles, build_heightmap,
                     parse_blend_tiles, parse_heightmap, resample_blend_tiles, resample_heightmap,
                     scale_blend_tiles, scale_heightmap)

SCRIPT_CHUNK_SIZE_LIMIT = 200
DEFAULT_SCALE = 2.0
MIN_SCALE = 1.0
MAX_SCALE = 4.0


def default_out_dir() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support" / "GeneralsX"
    elif sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming")) / "GeneralsX"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "GeneralsX"
    return base / "GeneralsZH" / "Maps"


def scale_objects(chunk: Chunk, names, fx: float, fy: float) -> int:
    """Scale x/y of every Object sub-chunk in place and return the object count."""
    if chunk.version < 2:
        raise ValueError("ObjectsList version below 2 is not supported")
    objects = split_subchunks(chunk.data, 0, names)
    out = bytearray()
    ids = {name: cid for cid, name in names.items()}
    for obj in objects:
        if obj.name != "Object":
            raise ValueError(f"unexpected chunk '{obj.name}' in ObjectsList")
        x, y = struct.unpack_from("<ff", obj.data, 0)
        data = struct.pack("<ff", x * fx, y * fy) + obj.data[8:]
        out += struct.pack("<IHi", ids["Object"], obj.version, len(data)) + data
    chunk.data = bytes(out)
    return len(objects)


def scale_polygon_triggers(chunk: Chunk, fx: float, fy: float) -> int:
    if chunk.version < 2 or chunk.version > 4:
        raise ValueError(f"PolygonTriggers version {chunk.version} is not supported")
    r, w = Reader(chunk.data), Writer()
    count = r.int()
    w.int(count)
    for _ in range(count):
        w.ascii(r.ascii())
        if chunk.version >= 4:
            w.ascii(r.ascii())
        w.int(r.int())
        w.byte(r.byte())
        if chunk.version >= 3:
            w.byte(r.byte())
            w.int(r.int())
        points = r.int()
        w.int(points)
        for _ in range(points):
            x, y, z = r.int(), r.int(), r.int()
            w.int(round(x * fx))
            w.int(round(y * fy))
            w.int(z)
    if r.remaining():
        raise ValueError("unexpected data after polygon triggers")
    chunk.data = w.result()
    return count


def scale_sides(mf: MapFile, fx: float, fy: float) -> int:
    """Scale build-list locations. Refuses maps whose embedded scripts are non-trivial."""
    chunk = mf.get("SidesList")
    names = mf.names()
    r, w = Reader(chunk.data), Writer()
    sides = r.int()
    w.int(sides)
    scaled = 0
    for _ in range(sides):
        write_dict(w, read_dict(r))
        builds = r.int()
        w.int(builds)
        for _ in range(builds):
            w.ascii(r.ascii())
            w.ascii(r.ascii())
            x, y, z = r.real(), r.real(), r.real()
            w.real(x * fx)
            w.real(y * fy)
            w.real(z)
            w.real(r.real())
            w.byte(r.byte())
            w.int(r.int())
            if chunk.version >= 3:
                w.ascii(r.ascii())
                w.int(r.int())
                w.byte(r.byte())
                w.byte(r.byte())
                w.byte(r.byte())
            scaled += 1
    if chunk.version >= 2:
        teams = r.int()
        w.int(teams)
        for _ in range(teams):
            write_dict(w, read_dict(r))
    for sub in split_subchunks(chunk.data, r.pos, names):
        if sub.name == "PlayerScriptsList" and len(sub.data) > SCRIPT_CHUNK_SIZE_LIMIT:
            raise ValueError("map has embedded scripts that may hold coordinates; not supported")
    w.bytes(r.rest())
    chunk.data = w.result()
    return scaled


def set_display_name(mf: MapFile) -> None:
    """Blank the mapName localization key so the cache derives the display name from the file name."""
    key = mf.ids().get("mapName")
    if key is None:
        return
    chunk = mf.get("WorldInfo")
    pairs = read_dict(Reader(chunk.data))
    pairs = [(k, kind, "" if k == key else v) for k, kind, v in pairs]
    w = Writer()
    write_dict(w, pairs)
    chunk.data = w.result()


def load_source(args) -> tuple:
    if args.map_file:
        path = Path(args.map_file)
        preview = path.with_suffix(".tga")
        return path.read_bytes(), preview.read_bytes() if preview.exists() else None
    archive = BigArchive(Path(args.big).expanduser())
    map_entry = archive.find(f"{args.map}\\{args.map}.map")
    try:
        preview = archive.read(archive.find(f"{args.map}\\{args.map}.tga"))
    except KeyError:
        preview = None
    return archive.read(map_entry), preview


def scale_map(raw: bytes, factor: float, blends: bool, sharpen: bool, rename: bool,
              ini_big: Optional[Path], seed: str):
    mf = parse_map(raw)
    old_hm = parse_heightmap(mf.get("HeightMapData"))
    old_bd = parse_blend_tiles(mf.get("BlendTileData"), old_hm.width, old_hm.height)

    if factor == 2:
        new_hm = scale_heightmap(old_hm, old_bd.cliff_state, 2, sharpen)
        new_bd, stats = scale_blend_tiles(old_bd, old_hm, new_hm, blends)
        fx = fy = 2.0
    else:
        new_hm, fx, fy = resample_heightmap(old_hm, old_bd.cliff_state, factor, sharpen)
        new_bd, stats = resample_blend_tiles(old_bd, old_hm, new_hm, blends)
        if len(new_bd.blend_table) + 1 > NUM_BLEND_TILES:
            new_bd, stats = resample_blend_tiles(old_bd, old_hm, new_hm, blends, retile_overlay=False)
    if len(new_bd.blend_table) + 1 > NUM_BLEND_TILES:
        raise ValueError(f"{len(new_bd.blend_table) + 1} blend entries exceed the engine limit {NUM_BLEND_TILES}")
    if len(new_bd.cliff_table) + 1 > NUM_CLIFF_INFO:
        raise ValueError("cliff table exceeds the engine limit")

    mf.replace(build_heightmap(new_hm))
    mf.replace(build_blend_tiles(new_bd))
    objects = scale_objects(mf.get("ObjectsList"), mf.names(), fx, fy)
    triggers = scale_polygon_triggers(mf.get("PolygonTriggers"), fx, fy)
    builds = scale_sides(mf, fx, fy)
    added = populate(mf, new_hm, new_bd, fx * fy, ini_big, seed) if ini_big else {}
    if rename:
        set_display_name(mf)
    summary = {
        "source_size": (old_hm.width, old_hm.height),
        "scaled_size": (new_hm.width, new_hm.height),
        "boundaries": new_hm.boundaries,
        "blend_entries": stats.blend_entries,
        "blend_limit": NUM_BLEND_TILES,
        "source_blend_entries": len(old_bd.blend_table),
        "source_cliff_entries": len(old_bd.cliff_table),
        "dropped_cliff_cells": stats.dropped_cliff_cells,
        "unrepresentable_masks": stats.unrepresentable_masks,
        "objects": objects,
        "triggers": triggers,
        "build_list_entries": builds,
        "objects_added": added,
    }
    return serialize_map(mf), summary


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--big", help="MapsZH.big (use with --map)")
    src.add_argument("--map-file", help="a loose .map file")
    p.add_argument("--map", help="map folder name inside the BIG, e.g. 'Twilight Flame'")
    p.add_argument("--name", required=True, help="name of the new map (folder and file name)")
    p.add_argument("--scale", type=float, default=DEFAULT_SCALE, help="per-side scale factor (1..4, default 2)")
    p.add_argument("--out-dir", type=Path, default=None, help="parent of the <name> folder")
    p.add_argument("--no-blends", action="store_true", help="drop terrain blends instead of rescaling them")
    p.add_argument("--no-cliff-sharpen", action="store_true", help="plain bilinear heights at cliffs")
    p.add_argument("--keep-map-name", action="store_true", help="keep the original mapName localization key")
    p.add_argument("--ini-big", type=Path, default=None,
                   help="INIZH.big for object definitions (default: next to --big, else ~/GeneralsX/GeneralsZH)")
    p.add_argument("--no-populate", action="store_true", help="do not add trees, rocks and buildings")
    args = p.parse_args(argv)

    if args.big and not args.map:
        p.error("--big requires --map")
    if not MIN_SCALE <= args.scale <= MAX_SCALE:
        p.error(f"--scale must be between {MIN_SCALE} and {MAX_SCALE}")

    ini_big = None
    if not args.no_populate:
        ini_big = args.ini_big
        if ini_big is None:
            sibling = Path(args.big).expanduser().parent / "INIZH.big" if args.big else None
            ini_big = sibling if sibling and sibling.exists() else Path.home() / "GeneralsX" / "GeneralsZH" / "INIZH.big"
        ini_big = ini_big.expanduser()
        if not ini_big.exists():
            p.error(f"{ini_big} not found; pass --ini-big or --no-populate")

    raw, preview = load_source(args)
    data, summary = scale_map(raw, args.scale, not args.no_blends, not args.no_cliff_sharpen,
                              not args.keep_map_name, ini_big, args.name)

    out_dir = (args.out_dir or default_out_dir()) / args.name
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{args.name}.map").write_bytes(data)
    if preview is not None:
        (out_dir / f"{args.name}.tga").write_bytes(preview)

    for key, value in summary.items():
        print(f"{key}: {value}")
    print(f"written: {out_dir / (args.name + '.map')} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
