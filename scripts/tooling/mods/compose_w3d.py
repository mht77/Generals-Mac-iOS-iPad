#!/usr/bin/env python3
"""Build a new W3D model out of pieces of retail models, so a mod gets new-looking art without new meshes.

Usage:
    compose_w3d.py --spec assets/mods/naval/models/NVShipyard.txt --out NVShipyard.W3D [--preview top.png]

Spec format (one model per file, distances in world units, rotation in degrees about Z):

    Model NVShipyard
      Piece CBHangar1  X -20 Y 0  Z 0  Rot 90
      Piece PMDock02   X 108 Y 45 Z -12 Rot 90 Skip ALPHA
    End

Each piece copies every rigid mesh of the source model's first HLOD level verbatim, renamed into the new container.
The new hierarchy gets one pivot per copied mesh, placed at the piece transform times the mesh's original bone, and
the new HLOD binds each mesh to its pivot. Textures are referenced by name, so they resolve from the retail archives.
Source models are looked up in W3DZH.big, then in the base game's W3D.big.
"""

import argparse
import math
import struct
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "maps"))
from bigfile import BigArchive  # noqa: E402

GAME_DIR = Path.home() / "GeneralsX" / "GeneralsZH"
ARCHIVES = [GAME_DIR / "W3DZH.big", GAME_DIR / "ZH_Generals" / "W3D.big"]

MESH, VERTICES, TRIANGLES, VERTEX_INFLUENCES, MESH_HEADER3 = 0x0, 0x2, 0x20, 0xE, 0x1F
HIERARCHY, HIERARCHY_HEADER, PIVOTS = 0x100, 0x101, 0x102
HLOD, HLOD_HEADER, HLOD_LOD_ARRAY, HLOD_SUB_ARRAY_HEADER, HLOD_SUB_OBJECT = 0x700, 0x701, 0x702, 0x703, 0x704

Quat = Tuple[float, float, float, float]
Vec = Tuple[float, float, float]


def chunks(data: bytes, start: int = 0, end: Optional[int] = None):
    """(type, body start, body end) of each chunk at one nesting level."""
    pos, end = start, len(data) if end is None else end
    while pos + 8 <= end:
        kind, size = struct.unpack_from("<II", data, pos)
        size &= 0x7FFFFFFF
        yield kind, pos + 8, pos + 8 + size
        pos += 8 + size


def chunk(kind: int, body: bytes, container: bool = False) -> bytes:
    return struct.pack("<II", kind, len(body) | (0x80000000 if container else 0)) + body


def name16(text: str) -> bytes:
    raw = text.upper().encode("ascii")
    if len(raw) > 15:
        raise ValueError(f"name '{text}' is longer than 15 characters")
    return raw.ljust(16, b"\0")


def cstr(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("ascii")


def q_mul(a: Quat, b: Quat) -> Quat:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz)


def q_rotate(q: Quat, v: Vec) -> Vec:
    x, y, z, w = q
    vx, vy, vz = v
    tx, ty, tz = 2 * (y * vz - z * vy), 2 * (z * vx - x * vz), 2 * (x * vy - y * vx)
    return (vx + w * tx + y * tz - z * ty, vy + w * ty + z * tx - x * tz, vz + w * tz + x * ty - y * tx)


class Source:
    """A retail model: its meshes by name and each mesh's bone transform in model space."""

    def __init__(self, name: str, data: bytes):
        self.name = name
        self.data = data
        self.meshes: Dict[str, Tuple[int, int]] = {}
        pivots: List[Tuple[int, Vec, Quat]] = []
        bindings: List[Tuple[int, str]] = []
        for kind, a, b in chunks(data):
            if kind == MESH:
                for sub, sa, _ in chunks(data, a, b):
                    if sub == MESH_HEADER3:
                        self.meshes[cstr(data[sa + 8:sa + 24])] = (a - 8, b)
            elif kind == HIERARCHY:
                for sub, sa, sb in chunks(data, a, b):
                    if sub == PIVOTS:
                        for p in range(sa, sb, 60):
                            parent, = struct.unpack_from("<i", data, p + 16)
                            pivots.append((parent, struct.unpack_from("<3f", data, p + 20),
                                           struct.unpack_from("<4f", data, p + 44)))
            elif kind == HLOD:
                bindings = self._first_lod(a, b)
        world: List[Tuple[Vec, Quat]] = []
        for parent, t, q in pivots:
            if parent < 0:
                world.append((t, q))
            else:
                pt, pq = world[parent]
                rt = q_rotate(pq, t)
                world.append(((pt[0] + rt[0], pt[1] + rt[1], pt[2] + rt[2]), q_mul(pq, q)))
        self.parts: List[Tuple[str, Vec, Quat]] = []
        for bone, full in bindings:
            mesh = full.split(".", 1)[-1]
            if mesh not in self.meshes:
                continue
            t, q = world[bone] if bone < len(world) else ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))
            self.parts.append((mesh, t, q))
        if not bindings:
            self.parts = [(mesh, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)) for mesh in self.meshes]

    def _first_lod(self, a: int, b: int) -> List[Tuple[int, str]]:
        """Sub-objects of the most detailed level (the last LOD array)."""
        levels = []
        for kind, sa, sb in chunks(self.data, a, b):
            if kind == HLOD_LOD_ARRAY:
                level = []
                for sub, xa, _ in chunks(self.data, sa, sb):
                    if sub == HLOD_SUB_OBJECT:
                        bone, = struct.unpack_from("<I", self.data, xa)
                        level.append((bone, cstr(self.data[xa + 4:xa + 36])))
                levels.append(level)
        return levels[-1] if levels else []

    def mesh_chunk(self, mesh: str, container: str, new_name: str) -> bytes:
        start, end = self.meshes[mesh]
        out = bytearray(self.data[start:end])
        for kind, a, _ in chunks(out, 8, len(out)):
            if kind == VERTEX_INFLUENCES:
                raise ValueError(f"{self.name}.{mesh} is skinned; only rigid meshes can be copied")
            if kind == MESH_HEADER3:
                out[a + 8:a + 24] = name16(new_name)
                out[a + 24:a + 40] = name16(container)
        return bytes(out)

    def triangles(self, mesh: str) -> List[Tuple[Vec, Vec, Vec]]:
        start, end = self.meshes[mesh]
        verts, tris = [], []
        for kind, a, b in chunks(self.data, start + 8, end):
            if kind == VERTICES:
                verts = [struct.unpack_from("<3f", self.data, p) for p in range(a, b, 12)]
            elif kind == TRIANGLES:
                tris = [struct.unpack_from("<3I", self.data, p) for p in range(a, b, 32)]
        return [(verts[i], verts[j], verts[k]) for i, j, k in tris]


def load_source(name: str, archives: List[BigArchive]) -> Source:
    for archive in archives:
        for ext in (".W3D", ".w3d"):
            try:
                entry = archive.find(f"Art\\W3D\\{name}{ext}")
            except KeyError:
                continue
            return Source(name, archive.read(entry))
    raise KeyError(f"model {name} not found in {', '.join(a.path.name for a in archives)}")


def parse_spec(text: str):
    name, pieces = None, []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        words = line.split()
        if words[0] == "Model":
            name = words[1]
        elif words[0] == "Piece":
            fields = {"X": 0.0, "Y": 0.0, "Z": 0.0, "Rot": 0.0}
            skip = set()
            it = iter(words[2:])
            for key in it:
                value = next(it)
                if key == "Skip":
                    skip.add(value.upper())
                elif key in fields:
                    fields[key] = float(value)
                else:
                    raise ValueError(f"spec:{number}: unknown piece field '{key}'")
            pieces.append((words[1], fields, skip))
        elif words[0] != "End":
            raise ValueError(f"spec:{number}: expected Model, Piece or End")
    if not name or not pieces:
        raise ValueError("spec needs a Model line and at least one Piece")
    return name, pieces


def compose(name: str, pieces, archives: List[BigArchive]):
    container = name.upper()
    meshes, pivots, bindings, preview = [], [], [], []
    pivots.append(name16("ROOTTRANSFORM") + struct.pack("<i3f3f4f", -1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1))
    used = set()
    for index, (model, f, skip) in enumerate(pieces):
        src = load_source(model, archives)
        half = math.radians(f["Rot"]) / 2
        place_q = (0.0, 0.0, math.sin(half), math.cos(half))
        place_t = (f["X"], f["Y"], f["Z"])
        for mesh, t, q in src.parts:
            if mesh.upper() in skip:
                continue
            new_name = f"P{index}{mesh}"[:15]
            if new_name in used:
                raise ValueError(f"mesh name {new_name} repeats; shorten the source mesh names")
            used.add(new_name)
            rt = q_rotate(place_q, t)
            world_t = (place_t[0] + rt[0], place_t[1] + rt[1], place_t[2] + rt[2])
            world_q = q_mul(place_q, q)
            bone = len(pivots)
            pivots.append(name16(new_name) + struct.pack("<i3f3f4f", 0, *world_t, 0, 0, 0, *world_q))
            meshes.append(src.mesh_chunk(mesh, container, new_name))
            bindings.append((bone, f"{container}.{new_name}"))
            for tri in src.triangles(mesh):
                preview.append(tuple(tuple(a + b for a, b in zip(world_t, q_rotate(world_q, v))) for v in tri))
    hierarchy = chunk(HIERARCHY, chunk(HIERARCHY_HEADER, struct.pack("<I", 0x40001) + name16(name)
                                       + struct.pack("<I3f", len(pivots), 0, 0, 0))
                      + chunk(PIVOTS, b"".join(pivots)), True)
    subs = b"".join(chunk(HLOD_SUB_OBJECT, struct.pack("<I", bone) + full.encode("ascii").ljust(32, b"\0"))
                    for bone, full in bindings)
    lod = chunk(HLOD_LOD_ARRAY, chunk(HLOD_SUB_ARRAY_HEADER, struct.pack("<If", len(bindings), 3.4028234663852886e+38)) + subs, True)
    hlod = chunk(HLOD, chunk(HLOD_HEADER, struct.pack("<II", 0x10000, 1) + name16(name) + name16(name)) + lod, True)
    return b"".join(meshes) + hierarchy + hlod, preview


def write_preview(path: Path, tris, size: int = 512) -> None:
    """Top view (left) and side view from -Y (right), flat shaded, for a quick look at the layout."""
    from inspect_map import write_png
    xs = [v[0] for t in tris for v in t]
    ys = [v[1] for t in tris for v in t]
    zs = [v[2] for t in tris for v in t]
    span = max(max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)) * 1.05
    cx, cy, cz = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2, (max(zs) + min(zs)) / 2
    img = bytearray([30, 60, 110] * (2 * size * size))
    for view in (0, 1):
        depth = [-1e9] * (size * size)
        for tri in tris:
            n = [(tri[1][(i + 1) % 3] - tri[0][(i + 1) % 3]) * (tri[2][(i + 2) % 3] - tri[0][(i + 2) % 3])
                 - (tri[1][(i + 2) % 3] - tri[0][(i + 2) % 3]) * (tri[2][(i + 1) % 3] - tri[0][(i + 1) % 3])
                 for i in range(3)]
            length = math.sqrt(sum(c * c for c in n)) or 1.0
            shade = int(70 + 170 * abs(n[2] if view == 0 else n[1]) / length)
            if view == 0:
                pts = [((v[0] - cx) / span + 0.5, 0.5 - (v[1] - cy) / span, v[2]) for v in tri]
            else:
                pts = [((v[0] - cx) / span + 0.5, 0.5 - (v[2] - cz) / span, -v[1]) for v in tri]
            pts = [(u * size, w * size, d) for u, w, d in pts]
            u0, u1 = int(max(0, min(p[0] for p in pts))), int(min(size - 1, max(p[0] for p in pts)))
            w0, w1 = int(max(0, min(p[1] for p in pts))), int(min(size - 1, max(p[1] for p in pts)))
            (ax, ay, ad), (bx, by, bd), (qx, qy, qd) = pts
            area = (bx - ax) * (qy - ay) - (by - ay) * (qx - ax)
            if abs(area) < 1e-6:
                continue
            for py in range(w0, w1 + 1):
                for px in range(u0, u1 + 1):
                    l1 = ((bx - px) * (qy - py) - (by - py) * (qx - px)) / area
                    l2 = ((qx - px) * (ay - py) - (qy - py) * (ax - px)) / area
                    l3 = 1 - l1 - l2
                    if min(l1, l2, l3) < 0:
                        continue
                    d = l1 * ad + l2 * bd + l3 * qd
                    if d > depth[py * size + px]:
                        depth[py * size + px] = d
                        o = (py * 2 * size + view * size + px) * 3
                        img[o:o + 3] = bytes([shade, shade, shade])
    write_png(path, 2 * size, size, bytes(img))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--preview", type=Path, help="write a top/side view PNG")
    args = p.parse_args(argv)
    name, pieces = parse_spec(args.spec.read_text())
    data, tris = compose(name, pieces, [BigArchive(a) for a in ARCHIVES if a.exists()])
    args.out.write_bytes(data)
    if args.preview:
        write_preview(args.preview, tris)
    print(f"written: {args.out} ({len(data)} bytes, {len(tris)} triangles)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
