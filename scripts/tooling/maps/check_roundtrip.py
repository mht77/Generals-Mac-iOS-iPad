#!/usr/bin/env python3
"""Verify that the map reader/writer is lossless for every map in a BIG archive.

Usage: check_roundtrip.py ~/GeneralsX/GeneralsZH/MapsZH.big
"""

import sys

from bigfile import BigArchive
from mapfile import parse_map, serialize_map, unwrap
from terrain import (build_blend_tiles, build_heightmap, parse_blend_tiles, parse_heightmap)


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    archive = BigArchive(sys.argv[1])
    failures = checked = 0
    for name in archive.names():
        if not name.lower().endswith(".map"):
            continue
        checked += 1
        try:
            raw = unwrap(archive.read(name))
            mf = parse_map(raw)
            ok = serialize_map(mf) == raw
            hm = parse_heightmap(mf.get("HeightMapData"))
            ok &= build_heightmap(hm).data == mf.get("HeightMapData").data
            blend = mf.get("BlendTileData")
            ok &= build_blend_tiles(parse_blend_tiles(blend, hm.width, hm.height)).data == blend.data
        except (ValueError, KeyError) as exc:
            ok = False
            print(f"{name}: {exc}")
        if not ok:
            failures += 1
            print(f"FAIL {name}")
    print(f"{checked} maps checked, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
