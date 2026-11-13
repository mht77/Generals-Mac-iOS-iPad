#!/usr/bin/env python3
"""Render command-bar icons for mod units from their W3D models, and pack them into one mapped-image atlas.

Usage:
    render_icons.py --spec assets/mods/naval/icons.txt [--models-dir assets/mods/naval/models] --preview icons.png

Spec format (one icon per line; Yaw is the camera's bearing around the model in degrees, 0 = looking from +X):

    Atlas NVUserInterface512
    Icon NVPTBoat  AVPTBoat   Yaw 215 Pitch 30 Color 40,90,210

Each icon becomes two MappedImages like retail's: <Name> (60x48 button) and <Name>_L (120x96 portrait), stored
at HD times that size. Meshes
named HOUSECOLOR* are tinted with Color, as the game tints them with the player's colour. build_mod.py calls
render_atlas() for <src>/icons.txt; this script only writes a preview. Needs Pillow for DDS textures.
"""

import argparse
import io
import math
import random
import struct
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageFilter

from compose_w3d import ARCHIVES, GAME_DIR, Source, chunks, compose, cstr, load_source, parse_spec, q_rotate

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "maps"))
from bigfile import BigArchive  # noqa: E402

TEXTURE_ARCHIVES = [GAME_DIR / "TexturesZH.big", GAME_DIR / "ZH_Generals" / "Textures.big"]
VERTICES, NORMALS, TRIANGLES, MESH_HEADER3 = 0x2, 0x3, 0x20, 0x1F
PRELIT_UNLIT, PRELIT_VERTEX = 0x23, 0x24
SHADERS, VERTEX_MATERIALS, VERTEX_MATERIAL, VERTEX_MATERIAL_INFO = 0x29, 0x2A, 0x2B, 0x2D
TEXTURES, TEXTURE, TEXTURE_NAME = 0x30, 0x31, 0x32
MATERIAL_PASS, SHADER_IDS, TEXTURE_STAGE, TEXTURE_IDS, STAGE_TEXCOORDS = 0x38, 0x3A, 0x48, 0x49, 0x4A
MESH_HIDDEN = 0x1000

PORTRAIT, BUTTON = (120, 96), (60, 48)
SUPERSAMPLE = 2
ATLAS = 512
# The sheet holds HD texels per MappedImage texel. MappedImage UVs are Coords / TextureWidth, so the INI keeps
# describing a 512 atlas and the larger buttons the GeneralsX UI draws sample the extra detail.
HD = 4


class Textures:
    def __init__(self, archives: List[BigArchive]):
        self.index: Dict[str, Tuple[BigArchive, str]] = {}
        for archive in reversed(archives):
            for name in archive.names():
                low = name.lower()
                if low.startswith("art\\textures\\"):
                    self.index[low.rsplit("\\", 1)[-1].rsplit(".", 1)[0]] = (archive, name)
        self.cache: Dict[str, Optional[Image.Image]] = {}

    def get(self, name: str) -> Optional[Image.Image]:
        key = name.lower().rsplit(".", 1)[0]
        if key not in self.cache:
            hit = self.index.get(key)
            self.cache[key] = Image.open(io.BytesIO(hit[0].read(hit[1]))).convert("RGBA") if hit else None
        return self.cache[key]


class Mesh:
    """What the icon needs from a W3D mesh: positions, normals, one UV set, a texture and a shader per triangle."""

    def __init__(self, data: bytes, start: int, end: int):
        self.verts, self.normals, self.tris, self.uvs = [], [], [], []
        self.textures: List[str] = []
        self.texture_ids: List[int] = [0]
        self.shaders: List[bytes] = []
        self.shader_ids: List[int] = [0]
        self.diffuse = (1.0, 1.0, 1.0)
        self.hidden = False
        self.layered = False
        self.passes = 0
        self._read(data, start, end)

    def _read(self, data: bytes, start: int, end: int) -> None:
        for kind, a, b in chunks(data, start, end):
            if kind == MESH_HEADER3:
                self.hidden = bool(struct.unpack_from("<I", data, a + 4)[0] & MESH_HIDDEN)
            elif kind == VERTICES:
                self.verts = [struct.unpack_from("<3f", data, p) for p in range(a, b, 12)]
            elif kind == NORMALS:
                self.normals = [struct.unpack_from("<3f", data, p) for p in range(a, b, 12)]
            elif kind == TRIANGLES:
                self.tris = [struct.unpack_from("<3I", data, p) for p in range(a, b, 32)]
            elif kind in (PRELIT_UNLIT, PRELIT_VERTEX) and not self.textures:
                self._read(data, a, b)
            elif kind == SHADERS and not self.shaders:
                self.shaders = [data[p:p + 16] for p in range(a, b, 16)]
            elif kind == VERTEX_MATERIALS:
                for _, ma, mb in chunks(data, a, b):
                    for sub, sa, _ in chunks(data, ma, mb):
                        if sub == VERTEX_MATERIAL_INFO and self.diffuse == (1.0, 1.0, 1.0):
                            self.diffuse = tuple(c / 255 for c in data[sa + 8:sa + 11])
            elif kind == TEXTURES and not self.textures:
                for _, ta, tb in chunks(data, a, b):
                    for sub, sa, sb in chunks(data, ta, tb):
                        if sub == TEXTURE_NAME:
                            self.textures.append(cstr(data[sa:sb]))
            elif kind == MATERIAL_PASS:
                # Buildings put an environment map in pass 0 and the real texture in a later pass that blends over
                # it; the last pass wins and is drawn as if it were opaque.
                self.layered = self.passes > 0
                self.passes += 1
                stages = 0
                for sub, sa, sb in chunks(data, a, b):
                    if sub == SHADER_IDS:
                        self.shader_ids = list(struct.unpack_from(f"<{(sb - sa) // 4}I", data, sa))
                    elif sub == TEXTURE_STAGE and not stages:
                        stages += 1
                        for stage, xa, xb in chunks(data, sa, sb):
                            if stage == TEXTURE_IDS:
                                self.texture_ids = list(struct.unpack_from(f"<{(xb - xa) // 4}I", data, xa))
                            elif stage == STAGE_TEXCOORDS:
                                self.uvs = [struct.unpack_from("<2f", data, p) for p in range(xa, xb, 8)]

    def per_tri(self, values: List[int], i: int) -> int:
        return values[i] if i < len(values) else values[0] if values else 0


def render(source: Source, textures: Textures, yaw: float, pitch: float, color: Tuple[int, int, int],
           size: Tuple[int, int]) -> Image.Image:
    """Orthographic 3/4 view with a z-buffer, textured and lit by one sun, on a transparent background."""
    w, h = size
    th, ph = math.radians(yaw), math.radians(pitch)
    view = (math.cos(ph) * math.cos(th), math.cos(ph) * math.sin(th), math.sin(ph))
    right = (-math.sin(th), math.cos(th), 0.0)
    up = (-math.sin(ph) * math.cos(th), -math.sin(ph) * math.sin(th), math.cos(ph))
    sun = [0.45 * view[i] + 0.75 * up[i] - 0.5 * right[i] for i in range(3)]
    sun_len = math.sqrt(sum(c * c for c in sun))
    sun = [c / sun_len for c in sun]

    def dot(a, b):
        return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]

    parts = []
    for mesh_name, t, q in source.parts:
        start, end = source.meshes[mesh_name]
        mesh = Mesh(source.data, start + 8, end)
        if mesh.hidden or not mesh.tris:
            continue
        world = [tuple(a + b for a, b in zip(t, q_rotate(q, v))) for v in mesh.verts]
        normals = [q_rotate(q, n) for n in mesh.normals] or [(0.0, 0.0, 1.0)] * len(world)
        parts.append((mesh_name.upper(), mesh, world, normals))
    pts = [(dot(p, right), dot(p, up)) for _, _, world, _ in parts for p in world]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    scale = min(w * 0.96 / (max(xs) - min(xs)), h * 0.9 / (max(ys) - min(ys)))
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2

    image = Image.new("RGBA", size, (0, 0, 0, 0))
    pixels = image.load()
    depth = [-1e30] * (w * h)
    tint = tuple(c / 255 for c in color)
    for name, mesh, world, normals in parts:
        screen = [(w / 2 + (dot(p, right) - cx) * scale, h / 2 - (dot(p, up) - cy) * scale, dot(p, view)) for p in world]
        for ti, (i, j, k) in enumerate(mesh.tris):
            shader = mesh.shaders[mesh.per_tri(mesh.shader_ids, ti)] if mesh.shaders else bytes(16)
            if shader[3] != 0 and not mesh.layered:
                continue
            alpha_test = shader[12] != 0
            tex_index = mesh.per_tri(mesh.texture_ids, ti)
            tex = textures.get(mesh.textures[tex_index]) if tex_index < len(mesh.textures) else None
            (ax, ay, ad), (bx, by, bd), (qx, qy, qd) = screen[i], screen[j], screen[k]
            area = (bx - ax) * (qy - ay) - (by - ay) * (qx - ax)
            if abs(area) < 1e-9:
                continue
            x0, x1 = max(0, int(min(ax, bx, qx))), min(w - 1, int(max(ax, bx, qx)) + 1)
            y0, y1 = max(0, int(min(ay, by, qy))), min(h - 1, int(max(ay, by, qy)) + 1)
            uv = [mesh.uvs[v] if v < len(mesh.uvs) else (0.0, 0.0) for v in (i, j, k)]
            light = [0.3 + 0.88 * max(0.0, dot(normals[v] if v < len(normals) else (0, 0, 1), sun)) for v in (i, j, k)]
            tw, tht = tex.size if tex else (1, 1)
            texels = tex.load() if tex else None
            for py in range(y0, y1 + 1):
                for px in range(x0, x1 + 1):
                    sx, sy = px + 0.5, py + 0.5
                    l1 = ((bx - sx) * (qy - sy) - (by - sy) * (qx - sx)) / area
                    l2 = ((qx - sx) * (ay - sy) - (qy - sy) * (ax - sx)) / area
                    l3 = 1.0 - l1 - l2
                    if l1 < 0 or l2 < 0 or l3 < 0:
                        continue
                    d = l1 * ad + l2 * bd + l3 * qd
                    o = py * w + px
                    if d <= depth[o]:
                        continue
                    if texels:
                        u = l1 * uv[0][0] + l2 * uv[1][0] + l3 * uv[2][0]
                        v = l1 * uv[0][1] + l2 * uv[1][1] + l3 * uv[2][1]
                        r, g, b, a = bilinear(texels, tw, tht, u * tw - 0.5, (1.0 - v) * tht - 0.5)
                        if alpha_test and a < 96:
                            continue
                    else:
                        r, g, b = (int(c * 255) for c in mesh.diffuse)
                    if name.startswith("HOUSECOLOR"):
                        r, g, b = r * tint[0] * 1.4, g * tint[1] * 1.4, b * tint[2] * 1.4
                    lit = l1 * light[0] + l2 * light[1] + l3 * light[2]
                    depth[o] = d
                    pixels[px, py] = (min(255, int(r * lit)), min(255, int(g * lit)), min(255, int(b * lit)), 255)
    return image


def bilinear(texels, w: int, h: int, x: float, y: float) -> Tuple[float, float, float, float]:
    x0, y0 = math.floor(x), math.floor(y)
    fx, fy = x - x0, y - y0
    out = [0.0, 0.0, 0.0, 0.0]
    for dx, dy, weight in ((0, 0, (1 - fx) * (1 - fy)), (1, 0, fx * (1 - fy)), (0, 1, (1 - fx) * fy), (1, 1, fx * fy)):
        texel = texels[(x0 + dx) % w, (y0 + dy) % h]
        for c in range(4):
            out[c] += texel[c] * weight
    return out[0], out[1], out[2], out[3]


def water(size: Tuple[int, int], seed: int) -> Image.Image:
    """Dark river water with light streaks, close to the retail boat portraits."""
    w, h = size
    rnd = random.Random(seed)
    image = Image.new("RGBA", size)
    pixels = image.load()
    for y in range(h):
        f = y / (h - 1)
        base = (int(62 - 30 * f), int(100 - 40 * f), int(128 - 38 * f))
        for x in range(w):
            pixels[x, y] = base + (255,)
    for _ in range(w * h // 3600):
        x, y, length = rnd.randrange(w), rnd.randrange(h), rnd.randrange(w // 12, w // 4)
        thickness = max(1, h // 384)
        lift = rnd.randrange(8, 26)
        for dx in range(length):
            for py in range(y, min(h, y + thickness)):
                px = x + dx
                if px < w:
                    r, g, b, a = pixels[px, py]
                    pixels[px, py] = (min(255, r + lift), min(255, g + lift), min(255, b + lift), a)
    return image


def parse_icons(text: str):
    atlas, icons = None, []
    for number, raw in enumerate(text.splitlines(), 1):
        words = raw.split(";", 1)[0].split()
        if not words:
            continue
        if words[0] == "Atlas" and len(words) == 2:
            atlas = words[1]
        elif words[0] == "Icon" and len(words) >= 3 and len(words) % 2 == 1:
            opts = dict(zip(words[3::2], words[4::2]))
            icons.append((words[1], words[2], float(opts.get("Yaw", 215)), float(opts.get("Pitch", 30)),
                          tuple(int(c) for c in opts.get("Color", "255,255,255").split(","))))
        else:
            raise ValueError(f"icons:{number}: unexpected '{raw.strip()}'")
    if atlas is None:
        raise ValueError("icons: no Atlas line")
    return atlas, icons


def render_atlas(text: str, models_dir: Optional[Path]) -> Tuple[str, bytes, bytes, Image.Image]:
    """Returns the atlas name, its TGA bytes, the MappedImage INI bytes and the atlas as an image."""
    atlas, icons = parse_icons(text)
    archives = [BigArchive(a) for a in ARCHIVES if a.exists()]
    textures = Textures([BigArchive(a) for a in TEXTURE_ARCHIVES if a.exists()])
    columns = ATLAS // (PORTRAIT[0] + 2)
    if len(icons) > columns * 3:
        raise ValueError(f"icons: at most {columns * 3} icons fit one atlas")
    sheet = Image.new("RGBA", (ATLAS * HD, ATLAS * HD), (0, 0, 0, 255))
    ini = []
    for n, (name, model, yaw, pitch, color) in enumerate(icons):
        spec = models_dir / f"{model}.txt" if models_dir else None
        if spec and spec.exists():
            source = Source(model, compose(*parse_spec(spec.read_text()), archives)[0])
        else:
            source = load_source(model, archives)
        big = (PORTRAIT[0] * HD * SUPERSAMPLE, PORTRAIT[1] * HD * SUPERSAMPLE)
        shot = water(big, n)
        shot.alpha_composite(render(source, textures, yaw, pitch, color, big))
        slots = [(name + "_L", PORTRAIT, (n % columns) * (PORTRAIT[0] + 2), (n // columns) * (PORTRAIT[1] + 2)),
                 (name, BUTTON, (n % (columns * 2)) * (BUTTON[0] + 2),
                  3 * (PORTRAIT[1] + 2) + (n // (columns * 2)) * (BUTTON[1] + 2))]
        for image_name, size, x, y in slots:
            hd = shot.resize((size[0] * HD, size[1] * HD), Image.LANCZOS)
            sheet.paste(hd.filter(ImageFilter.UnsharpMask(radius=1.2, percent=70, threshold=2)), (x * HD, y * HD))
            ini += [f"MappedImage {image_name}", f"  Texture = {atlas}.tga", f"  TextureWidth = {ATLAS}",
                    f"  TextureHeight = {ATLAS}",
                    f"  Coords = Left:{x} Top:{y} Right:{x + size[0]} Bottom:{y + size[1]}", "  Status = NONE", "End",
                    ""]
    header = struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, ATLAS * HD, ATLAS * HD, 32, 0)
    tga = header + sheet.transpose(Image.FLIP_TOP_BOTTOM).tobytes("raw", "BGRA")
    return atlas, tga, ("\r\n".join(ini)).encode("latin-1"), sheet


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--models-dir", type=Path)
    p.add_argument("--preview", type=Path, required=True, help="PNG of the packed atlas")
    args = p.parse_args(argv)
    atlas, _, _, sheet = render_atlas(args.spec.read_text(), args.models_dir)
    sheet.save(args.preview)
    print(f"written: {args.preview} ({atlas})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
