#!/usr/bin/env python3
"""Terrain chunk (HeightMapData, BlendTileData) parsing and upscaling.

Layout facts the scaler relies on (see WorldHeightMap.cpp and HeightMap.cpp):
- The heightmap is a vertex grid. World x = (index - border) * 10, so the playable area starts at
  index `border` and its size is stored in the boundaries as width - 2 * border.
- Cell (x, y) spans vertices x..x+1, y..y+1. Its corners are 0=(x,y) 1=(x+1,y) 2=(x+1,y+1) 3=(x,y+1).
- Cells carry a tile index (tile << 2) | (2 * (y & 1)) | (x & 1) so four cells share one 64x64 tile.
- A blend entry overlays a second tile on a cell with an alpha of 0 or 255 at each corner, selected by
  the horiz/vert/rightDiagonal/leftDiagonal/inverted/longDiagonal flags.
"""

import math
import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from mapfile import Chunk, Reader, Writer

NUM_SOURCE_TILES = 1024
NUM_BLEND_TILES = 16192
NUM_CLIFF_INFO = 32384
FLAG_VAL = 0x7ADA0000
INVERTED_MASK = 0x1
FLIPPED_MASK = 0x2


@dataclass
class HeightMap:
    width: int
    height: int
    border: int
    boundaries: List[Tuple[int, int]]
    data: bytes


def parse_heightmap(chunk: Chunk) -> HeightMap:
    if chunk.version != 4:
        raise ValueError(f"HeightMapData version {chunk.version} is not supported (expected 4)")
    r = Reader(chunk.data)
    width, height, border = r.int(), r.int(), r.int()
    boundaries = [(r.int(), r.int()) for _ in range(r.int())]
    size = r.int()
    if size != width * height:
        raise ValueError("height data size does not match dimensions")
    data = r.bytes(size)
    if r.remaining():
        raise ValueError("unexpected data after height map")
    return HeightMap(width, height, border, boundaries, data)


def build_heightmap(hm: HeightMap) -> Chunk:
    w = Writer()
    w.int(hm.width)
    w.int(hm.height)
    w.int(hm.border)
    w.int(len(hm.boundaries))
    for x, y in hm.boundaries:
        w.int(x)
        w.int(y)
    w.int(len(hm.data))
    w.bytes(hm.data)
    return Chunk("HeightMapData", 4, w.result())


@dataclass
class TextureClass:
    first_tile: int
    num_tiles: int
    width: int
    legacy: int
    name: str


@dataclass
class BlendEntry:
    blend_ndx: int
    horiz: int
    vert: int
    right_diag: int
    left_diag: int
    inverted: int
    long_diag: int
    custom_edge: int


@dataclass
class CliffInfo:
    tile_index: int
    uv: Tuple[float, ...]
    flip: int
    mutant: int


@dataclass
class BlendData:
    width: int
    height: int
    tiles: List[int]
    blends: List[int]
    extra_blends: List[int]
    cliff_ndx: List[int]
    cliff_state: bytes
    num_bitmap_tiles: int
    classes: List[TextureClass]
    num_edge_tiles: int
    edge_classes: List[TextureClass]
    blend_table: List[BlendEntry]
    cliff_table: List[CliffInfo]
    declared_cliff_count: Optional[int] = None  # some retail maps store 0 instead of 1 for "no cliff info"


def _shorts(r: Reader, n: int) -> List[int]:
    return list(struct.unpack_from(f"<{n}h", r.bytes(n * 2)))


def parse_blend_tiles(chunk: Chunk, width: int, height: int) -> BlendData:
    if chunk.version != 8:
        raise ValueError(f"BlendTileData version {chunk.version} is not supported (expected 8)")
    r = Reader(chunk.data)
    n = r.int()
    if n != width * height:
        raise ValueError("blend tile data size does not match the height map")
    tiles = _shorts(r, n)
    blends = _shorts(r, n)
    extra = _shorts(r, n)
    cliff_ndx = _shorts(r, n)
    stride = (width + 7) // 8
    cliff_state = r.bytes(height * stride)
    num_bitmap_tiles = r.int()
    num_blended = r.int()
    num_cliff = r.int()
    classes = []
    for _ in range(r.int()):
        first, num, w, legacy = r.int(), r.int(), r.int(), r.int()
        classes.append(TextureClass(first, num, w, legacy, r.ascii()))
    num_edge_tiles = r.int()
    edge_classes = []
    for _ in range(r.int()):
        first, num, w = r.int(), r.int(), r.int()
        edge_classes.append(TextureClass(first, num, w, 0, r.ascii()))
    blend_table = []
    for _ in range(1, num_blended):
        blend_ndx = r.int()
        horiz, vert, rd, ld, inv, long_diag = (r.byte() for _ in range(6))
        custom = r.int()
        if r.int() != FLAG_VAL:
            raise ValueError("blend tile record has a bad marker")
        blend_table.append(BlendEntry(blend_ndx, horiz, vert, rd, ld, inv, long_diag, custom))
    cliff_table = []
    for _ in range(1, num_cliff):
        tile_index = r.int()
        uv = tuple(r.real() for _ in range(8))
        cliff_table.append(CliffInfo(tile_index, uv, r.byte(), r.byte()))
    if r.remaining():
        raise ValueError("unexpected data after blend tile data")
    return BlendData(width, height, tiles, blends, extra, cliff_ndx, cliff_state,
                     num_bitmap_tiles, classes, num_edge_tiles, edge_classes, blend_table, cliff_table, num_cliff)


def build_blend_tiles(bd: BlendData) -> Chunk:
    w = Writer()
    n = bd.width * bd.height
    w.int(n)
    for arr in (bd.tiles, bd.blends, bd.extra_blends, bd.cliff_ndx):
        w.bytes(struct.pack(f"<{n}h", *arr))
    w.bytes(bd.cliff_state)
    w.int(bd.num_bitmap_tiles)
    w.int(1 + len(bd.blend_table))
    w.int(bd.declared_cliff_count if bd.declared_cliff_count is not None else 1 + len(bd.cliff_table))
    w.int(len(bd.classes))
    for c in bd.classes:
        w.int(c.first_tile)
        w.int(c.num_tiles)
        w.int(c.width)
        w.int(c.legacy)
        w.ascii(c.name)
    w.int(bd.num_edge_tiles)
    w.int(len(bd.edge_classes))
    for c in bd.edge_classes:
        w.int(c.first_tile)
        w.int(c.num_tiles)
        w.int(c.width)
        w.ascii(c.name)
    for e in bd.blend_table:
        w.int(e.blend_ndx)
        for v in (e.horiz, e.vert, e.right_diag, e.left_diag, e.inverted, e.long_diag):
            w.byte(v)
        w.int(e.custom_edge)
        w.int(FLAG_VAL)
    for c in bd.cliff_table:
        w.int(c.tile_index)
        for v in c.uv:
            w.real(v)
        w.byte(c.flip)
        w.byte(c.mutant)
    return Chunk("BlendTileData", 8, w.result())


def corner_alpha(e: BlendEntry) -> int:
    """Corner alpha bitmask (bit k set when corner k is fully overlaid), as decoded by the engine."""
    mask = 0
    inv = e.inverted & INVERTED_MASK
    if e.horiz:
        mask |= 0b1001 if inv else 0b0110
    if e.vert:
        mask |= 0b0011 if inv else 0b1100
    if e.right_diag:
        if inv:
            mask |= 0b0111 if e.long_diag else 0b0010
        else:
            mask |= 0b1110 if e.long_diag else 0b0100
    if e.left_diag:
        if inv:
            mask |= 0b1011 if e.long_diag else 0b0001
        else:
            mask |= 0b1101 if e.long_diag else 0b1000
    return mask


# mask -> (horiz, vert, rightDiagonal, leftDiagonal, inverted, longDiagonal, forced_flip_allowed)
MASK_TO_FLAGS: Dict[int, Tuple[int, int, int, int, int, int, bool]] = {
    0b0110: (1, 0, 0, 0, 0, 0, True),
    0b1001: (1, 0, 0, 0, 1, 0, True),
    0b1100: (0, 1, 0, 0, 0, 0, True),
    0b0011: (0, 1, 0, 0, 1, 0, True),
    0b0010: (0, 0, 1, 0, 1, 0, False),
    0b0100: (0, 0, 1, 0, 0, 0, False),
    0b0001: (0, 0, 0, 1, 1, 0, False),
    0b1000: (0, 0, 0, 1, 0, 0, False),
    0b0111: (0, 0, 1, 0, 1, 1, False),
    0b1110: (0, 0, 1, 0, 0, 1, False),
    0b1011: (0, 0, 0, 1, 1, 1, False),
    0b1101: (0, 0, 0, 1, 0, 1, False),
}
FULL_MASK = 0b1111


def _build_subcell_masks() -> List[List[int]]:
    """SUB[mask][j * 2 + i]: corner mask of sub-cell (i, j) after splitting a cell in 2x2.

    Each source corner alpha is bilinearly interpolated at the lattice points and thresholded above 0.5,
    so the ramp keeps its absolute width and sits on the side that is fully overlaid.
    """
    table = []
    for mask in range(16):
        a = [(mask >> k) & 1 for k in range(4)]
        subs = []
        for j in range(2):
            for i in range(2):
                sub = 0
                for k, (dp, dq) in enumerate(((0, 0), (1, 0), (1, 1), (0, 1))):
                    p, q = i + dp, j + dq
                    num = ((2 - p) * (2 - q) * a[0] + p * (2 - q) * a[1] +
                           p * q * a[2] + (2 - p) * q * a[3])
                    if num > 2:
                        sub |= 1 << k
                subs.append(sub)
        table.append(subs)
    return table


SUBCELL_MASKS = _build_subcell_masks()


def scale_heightmap(hm: HeightMap, cliff_bits: bytes, factor: int, sharpen: bool) -> HeightMap:
    """Upscale the vertex grid by `factor` (2) around the playable area, keeping the border width."""
    if factor != 2:
        raise ValueError("only a scale factor of 2 is supported")
    b = hm.border
    new_w = hm.width + (hm.width - 2 * b)
    new_h = hm.height + (hm.height - 2 * b)
    stride = (hm.width + 7) // 8

    def cliff(x: int, y: int) -> bool:
        if x < 0 or y < 0 or x >= hm.width or y >= hm.height:
            return False
        return bool(cliff_bits[y * stride + (x >> 3)] & (1 << (x & 7)))

    src = hm.data
    w = hm.width
    h_max_x = hm.width - 1
    h_max_y = hm.height - 1

    def height_at(x: int, y: int) -> int:
        return src[min(y, h_max_y) * w + min(x, h_max_x)]

    out = bytearray(new_w * new_h)
    for q in range(new_h):
        sy = b + (q - b) // 2
        qe = (q - b) & 1
        sy = max(0, min(sy, h_max_y))
        row = q * new_w
        for p in range(new_w):
            sx = b + (p - b) // 2
            pe = (p - b) & 1
            sx = max(0, min(sx, h_max_x))
            if not pe and not qe:
                v = height_at(sx, sy)
            elif pe and not qe:
                a0, a1 = height_at(sx, sy), height_at(sx + 1, sy)
                if sharpen and (cliff(sx, sy) or cliff(sx, sy - 1)):
                    v = max(a0, a1)
                else:
                    v = (a0 + a1 + 1) >> 1
            elif qe and not pe:
                a0, a1 = height_at(sx, sy), height_at(sx, sy + 1)
                if sharpen and (cliff(sx, sy) or cliff(sx - 1, sy)):
                    v = max(a0, a1)
                else:
                    v = (a0 + a1 + 1) >> 1
            else:
                c = (height_at(sx, sy), height_at(sx + 1, sy), height_at(sx, sy + 1), height_at(sx + 1, sy + 1))
                if sharpen and cliff(sx, sy):
                    v = max(c)
                else:
                    v = (c[0] + c[1] + c[2] + c[3] + 2) >> 2
            out[row + p] = v
    return HeightMap(new_w, new_h, b, [(bx * 2, by * 2) for bx, by in hm.boundaries], bytes(out))


@dataclass
class ScaleStats:
    blend_entries: int = 0
    dropped_cliff_cells: int = 0
    unrepresentable_masks: int = 0
    unknown_class_cells: int = 0


def scale_blend_tiles(bd: BlendData, old_hm: HeightMap, new_hm: HeightMap, blends_enabled: bool) -> Tuple[BlendData, ScaleStats]:
    """Upscale per-cell tile, blend and cliff data to match the scaled height map."""
    stats = ScaleStats()
    b = old_hm.border
    ow, oh = old_hm.width, old_hm.height
    nw, nh = new_hm.width, new_hm.height

    class_of_tile = [-1] * (NUM_SOURCE_TILES + 1)
    for ci, c in enumerate(bd.classes):
        if c.first_tile < 0:
            continue
        for t in range(c.first_tile, min(c.first_tile + c.num_tiles, NUM_SOURCE_TILES)):
            class_of_tile[t] = ci

    def tile_for(ci: int, x: int, y: int) -> int:
        c = bd.classes[ci]
        t = c.first_tile + ((x // 2) % c.width) + c.width * ((y // 2) % c.width)
        return (t << 2) + 2 * (y & 1) + (x & 1)

    def overlay_for(blend_ndx: int, x: int, y: int) -> int:
        tile = blend_ndx >> 2
        ci = class_of_tile[tile] if 0 <= tile <= NUM_SOURCE_TILES else -1
        if ci < 0:
            return blend_ndx
        return tile_for(ci, x, y)

    table: Dict[Tuple[int, ...], int] = {}
    entries: List[BlendEntry] = []

    def intern(entry: BlendEntry) -> int:
        key = (entry.blend_ndx, entry.horiz, entry.vert, entry.right_diag, entry.left_diag,
               entry.inverted, entry.long_diag, entry.custom_edge)
        idx = table.get(key)
        if idx is None:
            entries.append(entry)
            idx = len(entries)
            table[key] = idx
        return idx

    def layer(src_idx: int, sub_k: int, x: int, y: int):
        """Return (entry_index, promoted_overlay_tile) for one blend layer of the new cell."""
        if src_idx == 0 or not blends_enabled:
            return 0, None
        src = bd.blend_table[src_idx - 1]
        sub_mask = SUBCELL_MASKS[corner_alpha(src)][sub_k]
        if sub_mask == 0:
            return 0, None
        overlay = overlay_for(src.blend_ndx, x, y)
        if src.custom_edge < 0 and sub_mask == FULL_MASK:
            return 0, overlay
        flags = MASK_TO_FLAGS.get(sub_mask)
        if flags is None:
            stats.unrepresentable_masks += 1
            return 0, None
        horiz, vert, rd, ld, inv, long_diag, flip_ok = flags
        inverted = inv | ((src.inverted & FLIPPED_MASK) if flip_ok else 0)
        return intern(BlendEntry(overlay, horiz, vert, rd, ld, inverted, long_diag, src.custom_edge)), None

    new_n = nw * nh
    tiles = [0] * new_n
    blends = [0] * new_n
    extras = [0] * new_n
    cliff_ndx = [0] * new_n
    new_stride = (nw + 7) // 8
    cliff_state = bytearray(new_stride * nh)
    old_stride = (ow + 7) // 8

    sx_lo = max(0, b - (b + 1) // 2)
    sy_lo = sx_lo
    for sy in range(sy_lo, oh):
        base_y = 2 * sy - b
        if base_y > nh - 1:
            break
        for sx in range(sx_lo, ow):
            base_x = 2 * sx - b
            if base_x > nw - 1:
                break
            sidx = sy * ow + sx
            src_tile = bd.tiles[sidx]
            ci = class_of_tile[src_tile >> 2] if 0 <= (src_tile >> 2) <= NUM_SOURCE_TILES else -1
            b1, b2 = bd.blends[sidx], bd.extra_blends[sidx]
            has_cliff = bool(bd.cliff_state[sy * old_stride + (sx >> 3)] & (1 << (sx & 7)))
            if bd.cliff_ndx[sidx]:
                stats.dropped_cliff_cells += 1
            for j in range(2):
                y = base_y + j
                if y < 0 or y >= nh:
                    continue
                for i in range(2):
                    x = base_x + i
                    if x < 0 or x >= nw:
                        continue
                    nidx = y * nw + x
                    sub_k = j * 2 + i
                    if ci >= 0:
                        base_tile = tile_for(ci, x, y)
                    else:
                        base_tile = src_tile
                        stats.unknown_class_cells += 1
                    e1, promoted1 = layer(b1, sub_k, x, y)
                    e2, promoted2 = layer(b2, sub_k, x, y)
                    if promoted2 is not None:
                        base_tile, e1, e2 = promoted2, 0, 0
                    else:
                        if promoted1 is not None:
                            base_tile = promoted1
                        if e1 == 0 and e2 != 0:
                            e1, e2 = e2, 0
                    tiles[nidx] = base_tile
                    blends[nidx] = e1
                    extras[nidx] = e2
                    if has_cliff:
                        cliff_state[y * new_stride + (x >> 3)] |= 1 << (x & 7)

    stats.blend_entries = len(entries)
    result = BlendData(nw, nh, tiles, blends, extras, cliff_ndx, bytes(cliff_state),
                       bd.num_bitmap_tiles, bd.classes, bd.num_edge_tiles, bd.edge_classes, entries, [])
    return result, stats


def scaled_playable_size(size: int, scale: float) -> int:
    return max(1, round(size * scale))


def resample_heightmap(hm: HeightMap, cliff_bits: bytes, scale: float, sharpen: bool) -> Tuple[HeightMap, float, float]:
    """Resample the vertex grid by a fractional per-side `scale`, keeping the border width.

    Returns the new map and the exact per-axis world scale (new playable size / old playable size).
    """
    b = hm.border
    old_px, old_py = hm.width - 2 * b, hm.height - 2 * b
    new_px, new_py = scaled_playable_size(old_px, scale), scaled_playable_size(old_py, scale)
    fx, fy = new_px / old_px, new_py / old_py
    new_w, new_h = new_px + 2 * b, new_py + 2 * b
    stride = (hm.width + 7) // 8
    w, max_x, max_y = hm.width, hm.width - 1, hm.height - 1
    src = hm.data

    def cliff(cx: int, cy: int) -> bool:
        if cx < 0 or cy < 0 or cx >= hm.width or cy >= hm.height:
            return False
        return bool(cliff_bits[cy * stride + (cx >> 3)] & (1 << (cx & 7)))

    def height_at(x: int, y: int) -> int:
        return src[max(0, min(y, max_y)) * w + max(0, min(x, max_x))]

    out = bytearray(new_w * new_h)
    for q in range(new_h):
        v = b + (q - b) / fy
        iy = math.floor(v)
        ty = v - iy
        for p in range(new_w):
            u = b + (p - b) / fx
            ix = math.floor(u)
            tx = u - ix
            c00, c10 = height_at(ix, iy), height_at(ix + 1, iy)
            c01, c11 = height_at(ix, iy + 1), height_at(ix + 1, iy + 1)
            if sharpen and (tx or ty) and cliff(ix, iy):
                val = max(c00, c10, c01, c11)
            else:
                top = c00 + (c10 - c00) * tx
                bottom = c01 + (c11 - c01) * tx
                val = int(top + (bottom - top) * ty + 0.5)
            out[q * new_w + p] = val
    boundaries = [(round(bx * fx), round(by * fy)) for bx, by in hm.boundaries]
    return HeightMap(new_w, new_h, b, boundaries, bytes(out)), fx, fy


def resample_blend_tiles(bd: BlendData, old_hm: HeightMap, new_hm: HeightMap, blends_enabled: bool,
                         retile_overlay: bool = True) -> Tuple[BlendData, ScaleStats]:
    """Nearest-cell resample of tile, blend and cliff data for a fractional scale.

    Each new cell copies the blend shape of the old cell under its centre and re-tiles the base and overlay
    textures by its new coordinates so texture density per world unit is unchanged. With `retile_overlay`
    off the overlay tile of the source blend is kept, which needs far fewer distinct blend entries.
    """
    stats = ScaleStats()
    b = old_hm.border
    ow, oh = old_hm.width, old_hm.height
    nw, nh = new_hm.width, new_hm.height
    fx = (nw - 2 * b) / (ow - 2 * b)
    fy = (nh - 2 * b) / (oh - 2 * b)

    class_of_tile = [-1] * (NUM_SOURCE_TILES + 1)
    for ci, c in enumerate(bd.classes):
        if c.first_tile < 0:
            continue
        for t in range(c.first_tile, min(c.first_tile + c.num_tiles, NUM_SOURCE_TILES)):
            class_of_tile[t] = ci

    def class_index(tile_ndx: int) -> int:
        tile = tile_ndx >> 2
        return class_of_tile[tile] if 0 <= tile <= NUM_SOURCE_TILES else -1

    def tile_for(ci: int, x: int, y: int) -> int:
        c = bd.classes[ci]
        t = c.first_tile + ((x // 2) % c.width) + c.width * ((y // 2) % c.width)
        return (t << 2) + 2 * (y & 1) + (x & 1)

    table: Dict[Tuple[int, ...], int] = {}
    entries: List[BlendEntry] = []

    def layer(src_idx: int, x: int, y: int) -> int:
        if src_idx == 0 or not blends_enabled:
            return 0
        src = bd.blend_table[src_idx - 1]
        ci = class_index(src.blend_ndx)
        overlay = tile_for(ci, x, y) if ci >= 0 and retile_overlay else src.blend_ndx
        key = (overlay, src.horiz, src.vert, src.right_diag, src.left_diag,
               src.inverted, src.long_diag, src.custom_edge)
        idx = table.get(key)
        if idx is None:
            entries.append(BlendEntry(overlay, src.horiz, src.vert, src.right_diag, src.left_diag,
                                      src.inverted, src.long_diag, src.custom_edge))
            idx = table[key] = len(entries)
        return idx

    new_n = nw * nh
    tiles, blends, extras = [0] * new_n, [0] * new_n, [0] * new_n
    new_stride = (nw + 7) // 8
    old_stride = (ow + 7) // 8
    cliff_state = bytearray(new_stride * nh)

    def source_cell(i: int, scale: float, limit: int) -> int:
        return max(0, min(limit - 1, math.floor(b + (i + 0.5 - b) / scale)))

    for y in range(nh):
        sy = source_cell(y, fy, oh)
        for x in range(nw):
            sx = source_cell(x, fx, ow)
            sidx = sy * ow + sx
            src_tile = bd.tiles[sidx]
            ci = class_index(src_tile)
            if ci >= 0:
                tile = tile_for(ci, x, y)
            else:
                tile = src_tile
                stats.unknown_class_cells += 1
            if bd.cliff_ndx[sidx]:
                stats.dropped_cliff_cells += 1
            nidx = y * nw + x
            e1, e2 = layer(bd.blends[sidx], x, y), layer(bd.extra_blends[sidx], x, y)
            if e1 == 0 and e2 != 0:
                e1, e2 = e2, 0
            tiles[nidx], blends[nidx], extras[nidx] = tile, e1, e2
            if bd.cliff_state[sy * old_stride + (sx >> 3)] & (1 << (sx & 7)):
                cliff_state[y * new_stride + (x >> 3)] |= 1 << (x & 7)

    stats.blend_entries = len(entries)
    result = BlendData(nw, nh, tiles, blends, extras, [0] * new_n, bytes(cliff_state),
                       bd.num_bitmap_tiles, bd.classes, bd.num_edge_tiles, bd.edge_classes, entries, [])
    return result, stats
