# Larger 8-Player Maps

Date: 2026-10-31. Status: engine limits widened and XL maps generated; in-game load not verified.

## Goal

Allow maps bigger than the retail 8-player maps, and ship two 2x-per-side (4x area) test maps:
Twilight Flame XL and Death Valley XL.

## Limits found

| Limit | Retail value | Why it mattered |
|---|---|---|
| Pathfinding zone id (`zoneStorageType`, `PathfindCell::m_zone`) | 14 bits, 16383 zones | Large maps overflow it; zone ids corrupt silently |
| `calculateZones` scratch arrays | fixed 24000 entries on the stack | Overflow past 24000 raw zones |
| `PathfindCellInfo` pool | 30000 | Shared by path searches and, in retail allocation mode, every structure cell |
| `NUM_BLEND_TILES` | 16192 | Death Valley already uses 13268 (82%) |
| `NUM_CLIFF_INFO` | 32384 | Retail maximum seen is 30384 |
| `NUM_TEXTURE_CLASSES` | 256 | Retail maximum seen is 49 |

`Pathfinder::crc` and `xfer` do not include cells or zones, so widening storage is replay and CRC safe.
`PathfindCell` stays the same size: flags and a 24-bit zone share one `UnsignedInt`.

## Engine changes

- `Core/GameEngine/Include/GameLogic/AIPathfind.h`, `Core/GameEngine/Source/GameLogic/AI/AIPathfind.cpp`:
  24-bit zone ids, heap-allocated `calculateZones` scratch vectors, `RELEASE_CRASH` on zone overflow,
  cell-info pool scaled with map cell count (unchanged at 30000 for maps up to 500x500 cells, the largest
  retail map), and maps above that size start in fixed pathfinding allocation (see below).
- `Core/GameEngineDevice/Source/W3DDevice/GameClient/WorldHeightMap.cpp`: release-mode bounds checks on
  tile, blend, cliff and texture class counts so an oversize map fails to load instead of corrupting memory.
  Retail maps with a cliff info count of 0 (for example Fortress Avalanche) stay valid.
- Debug builds log raw zones, collapsed zones, the cell-info high-water mark and tile table usage.

## Offline measurement (retail 8-player maps)

`scripts/tooling/maps/inspect_map.py`. The zone count is an estimate: connected same-class regions per
10x10 block, without objects, bridges or obstacles. The in-engine figure needs a debug build.

| Map | Pathfind cells | Blend entries | Estimated raw zones |
|---|---|---|---|
| Twilight Flame | 490x490 | 6130 | 2986 |
| Death Valley | 400x550 | 13268 | 2691 |
| Iron Dragon | 550x280 | 8565 | 1857 |
| Fortress Avalanche | 425x425 | 10540 | 2095 |
| Whiteout | 420x420 | 7951 | 1930 |
| Destruction Station | 420x420 | 5671 | 2178 |

Retail maps sit far below the 16383 zone limit. The XL maps (about 10.6k and 9.7k estimated zones) fit even
the old limit before obstacles are counted, which is why the widening matters for anything larger.

## XL maps

Generated with `scripts/tooling/maps/scale_map.py` and installed to
`~/Library/Application Support/GeneralsX/GeneralsZH/Maps/<Name>/<Name>.map`.

| Map | Source | Result | Blend entries | Pathfind cells |
|---|---|---|---|---|
| Twilight Flame XL | 630x630 | 1120x1120 | 4408 | 980x980 |
| Death Valley XL | 460x610 | 860x1160 | 10403 | 800x1100 |

Scaling rules: heights are interpolated with cliff edges kept sharp; tile indices are recomputed per cell;
blend alpha ramps are kept at their absolute width by thresholding the interpolated corner alpha; objects,
water and river polygons and build lists are scaled by 2. The border keeps its width. The `mapName` key is
blanked so the display name comes from the file name ("Twilight Flame XL (8)").

Known gaps:
- Cliff texture-stretch records (`cliffInfo`) are dropped. Neither source map references any.
- Supply docks and tech buildings are not duplicated, so resources are sparser per area. Trees, rocks and civilian
  buildings are added back to source density (see Object density below).
- Maps with embedded scripts are refused (58 of 116 retail maps scale cleanly; the rest are campaign and
  scripted maps).
- XL maps exist only locally. Other clients lack the map, so multiplayer needs the same file everywhere.

## Verification

Done:
- Map reader/writer round-trips all 116 retail maps byte for byte.
- macOS `macos-vulkan` build is clean for the touched files.
- Headless replay of the one available replay (`-headless -replay`) finishes with exit 0 and no mismatch,
  before and after the change.
- The map cache parses both XL maps (8 players, extents 8000x11000 for Death Valley XL).

Not done:
- Loading an XL map in a skirmish game, visual check, performance with 8 AI players. The release build has no
  `-map` option and the game could not be driven headlessly. Do this in a debug build or by hand.
- Smoke test (Docker, Linux) and multi-replay regression: only one replay was available.

## 1.4x variants (about 2x area)

`scale_map.py --scale 1.4` resamples instead of using the exact 2x path: heights are bilinear (max of the four
corners on cliff cells), tile/blend/cliff data is copied from the old cell under each new cell centre, and
base and overlay textures are re-tiled by new coordinates. Objects, triggers and build lists scale by the
exact per-axis ratio. Blend shapes are nearest-cell, so ramps can repeat slightly where a source cell is
duplicated; Death Valley L falls back to keeping source overlay tiles to stay under the 16192 blend-entry cap.

| Map | Source | Scaled | Pathfind cells | Blend entries | Est. raw zones |
|---|---|---|---|---|---|
| Twilight Flame L | 630x630 | 826x826 | 686x686 | 7427 | 5562 |
| Death Valley L | 460x610 | 620x830 | 560x770 | 13186 | 5020 |

Not verified in game, same as the XL maps.

## Units start and stop on the L maps (2026-11-03)

Reproduced with the 8-player Death Valley L skirmish replay (7 AI, 50000 cash) and temporary stderr tags in the
pathfinder. In retail allocation mode every structure footprint cell holds a `PathfindCellInfo` while it stands.
Census of held infos: 8.6k at game start (map objects), 26k structures + 4k unit position/goal cells by minute 12,
when the 30000 pool is full. Searches then run out of infos after a few hundred cells, A* fails and
`findClosestPath` returns the closest cell it reached; a unit moves a short way, stops, and re-paths. Every one of
the 205 long moves (40+ cells) that ended before a quarter of the distance had pool misses.

The pool scaling did not apply: its threshold was 720x720 cells, but the largest retail map is 500x500 (Generals
and Zero Hour, `MapsZH.big` and `maps.big`), so both L maps (560x770, 686x686) kept 30000.

Fix: threshold set to 500x500, and maps above it set `s_useFixedPathfinding` in `Pathfinder::newMap`, before map
objects load, so structures keep their obstacle data on the cell instead of in the pool. In that mode
`PathfindCell::releaseInfo` still refused to free an info on an obstacle cell, so every structure cell a search
touched leaked an info until the structure died (2.4k after two minutes). Beyond retail size it now frees them.
Retail-size maps are unchanged. Retail maps with long, building-heavy 8-player games can drain the pool the same way; changing that would
break retail replay compatibility.

A* costs (`m_costSoFar`, `m_totalCost`) were `UnsignedShort`. With the pool fixed, searches run deeper and wrapped
in 1419 of 3183 closest-path searches on the Death Valley L replay. They are now `UnsignedInt`; writes are masked to
16 bits on retail-size maps (`PathfindCellInfo::setWideCosts`). Check: the Death Valley L replay with the large-map
handling forced off (30000 pool, retail allocation, masked costs) plays all 44:23 without a CRC mismatch.

## Object density (2026-11-03)

`scale_map.py` now calls `populate.py`, which adds trees, rocks and civilian buildings back to their source count
per area, using object kinds and footprints from `INIZH.big`. Trees and rocks go between same-kind neighbours so
groves and rock fields keep their shape; buildings (with their bibs) go near a source building. Rocks and buildings
need flat open ground with margins from cliffs, water, roads, bridges, waypoints, start positions (500), supply
docks and tech buildings, and 50 units between buildings. Tech buildings, supply docks and named objects are never
copied. `--no-populate` turns it off.

| Map | Trees | Rocks | Buildings (garrisonable) |
|---|---|---|---|
| Death Valley L | +766 | +28 | +28 (28) |
| Death Valley XL | +2394 | +87 | +87 (86) |
| Twilight Flame L | +307 | +41 | +3 (3) |
| Twilight Flame XL | +960 | +129 | +9 (9) |

Connectivity check (scratch script): with every immobile footprint padded by 15 units, each map still has one
passable region; the added obstacles remove at most 1% of its cells. Not verified in game. The previous map files
and the 2026-11-02 replay are in the user data dir under `MapsBackup-2026-11-03/`.

## Follow-ups

- `PathfindZoneManager::resolveZones`/`applyZone` merge in O(zones) per merge; a union-find would remove
  the quadratic cost on very large maps.
- Profile 8-AI performance on the XL maps before treating them as playable.
