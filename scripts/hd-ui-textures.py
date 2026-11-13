#!/usr/bin/env python3
"""Generate an HD UI texture override pack for GeneralsX Zero Hour.

The engine samples UI textures with UV coords normalized by the INI-declared
texture size (Image.cpp), so a texture file at 2x/4x resolution is transparently
compatible. The W3D texture loader prefers .dds over .tga, and loose files over
.big archives (TextureLoader.cpp, FileSystem.cpp), so upscaled .dds files written
under <gamedir>/Art/Textures/ override the shipped art without touching the .bigs.

UI art is packed into shared atlas pages; AI-upscaling a whole page smears
neighboring sprites into each other at region borders (visible as ghost/shadow
artifacts on small widgets like slider boxes). So sprites are upscaled
INDIVIDUALLY: each MappedImage region is cropped out, upscaled in isolation,
and pasted back into a Lanczos-upscaled copy of the page at scaled coords.

Pipeline:
  1. Parse MappedImages INIs out of INIZH.big/PatchINI.big: texture pages and
     their sprite regions.
  2. Extract each page (.dds preferred, .tga fallback) from the archives,
     Patch*.big taking precedence over base archives.
  3. Upscale (Real-ESRGAN when installed, else Lanczos) per sprite, reassemble,
     restore the original alpha (resized separately, never AI-upscaled), and
     write .dds overrides with mipmaps: DXT1 for formats without alpha, DXT5
     otherwise, so the engine's format-based blend decisions are unchanged.

Usage:
  python3 scripts/hd-ui-textures.py [--gamedir ~/GeneralsX/GeneralsZH] [--scale 4] [--clean] [--only STEM]

GeneralsX @feature Claude 05/07/2026 HD UI texture override pack generator
"""

import argparse
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

MAGICK = shutil.which("magick")

# Real-ESRGAN (AI upscaler, ncnn/Vulkan build) — used when present, else Lanczos.
# Install: download realesrgan-ncnn-vulkan macOS release into ~/GeneralsX/tools/
REALESRGAN = Path.home() / "GeneralsX/tools/realesrgan-ncnn-vulkan"
REALESRGAN_MODELS = Path.home() / "GeneralsX/tools/models"

# Lookup order of GameFileClass::Set_Name: localized dir before Art/Textures.
TEXTURE_DIRS = ("data/english/art/textures/", "art/textures/")


def parse_big(path):
    """Return {lowercased_internal_path: (offset, size)} for a BIG archive."""
    entries = {}
    with open(path, "rb") as f:
        data = f.read()
    magic = data[:4]
    if magic not in (b"BIGF", b"BIG4"):
        raise ValueError(f"{path}: not a BIG archive (magic {magic!r})")
    count = struct.unpack(">I", data[8:12])[0]
    pos = 16
    for _ in range(count):
        offset, size = struct.unpack(">II", data[pos:pos + 8])
        pos += 8
        end = data.index(b"\x00", pos)
        name = data[pos:end].decode("latin-1")
        pos = end + 1
        entries[name.replace("\\", "/").lower()] = (offset, size)
    return entries


def game_archives(gamedir):
    """[(path, entries)] in engine precedence order.

    ZH archives (Patch*.big first) win; the base Generals archives under
    ZH_Generals/ are the engine's fallback and hold some pages ZH still uses
    (e.g. SAControlBar512_001 with the faction logos).
    """
    def ordered(d):
        return sorted(d.glob("Patch*.big")) + sorted(
            p for p in d.glob("*.big") if not p.name.startswith("Patch"))
    big_paths = ordered(gamedir) + ordered(gamedir / "ZH_Generals")
    return [(p, parse_big(p)) for p in big_paths]


def read_entry(big_path, offset, size):
    with open(big_path, "rb") as f:
        f.seek(offset)
        return f.read(size)


def collect_mapped_images(archives):
    """Parse MappedImages INIs.

    Returns {texture_stem_lower: {"decl": (w, h) or None, "regions": set((l, t, r, b))}}.
    """
    pages = {}
    seen = set()
    coords_rx = re.compile(
        r"Left:\s*(\d+)\s+Top:\s*(\d+)\s+Right:\s*(\d+)\s+Bottom:\s*(\d+)", re.IGNORECASE)
    for big_path, entries in archives:
        for internal, (offset, size) in entries.items():
            if "data/ini/mappedimages" not in internal or not internal.endswith(".ini"):
                continue
            # Same path in a lower-precedence archive is shadowed by the engine.
            if internal in seen:
                continue
            seen.add(internal)
            blob = read_entry(big_path, offset, size).decode("latin-1")
            tex = decl_w = decl_h = region = None
            for raw in blob.splitlines():
                line = raw.strip()
                if not line or line.startswith(";"):
                    continue
                if line.lower().startswith("mappedimage"):
                    tex = decl_w = decl_h = region = None
                elif "=" in line:
                    key, _, val = line.partition("=")
                    key = key.strip().lower()
                    val = val.split(";")[0].strip()
                    if key == "texture":
                        stem = re.sub(r"\.(tga|dds)$", "", Path(val.replace("\\", "/")).name,
                                      flags=re.IGNORECASE)
                        tex = stem.lower() if stem and stem.lower() != "notexture" else None
                    elif key == "texturewidth":
                        decl_w = int(val)
                    elif key == "textureheight":
                        decl_h = int(val)
                    elif key == "coords":
                        m = coords_rx.search(val)
                        if m:
                            region = tuple(int(g) for g in m.groups())
                elif line.lower() == "end":
                    if tex:
                        page = pages.setdefault(tex, {"decl": None, "regions": set()})
                        if decl_w and decl_h:
                            page["decl"] = (decl_w, decl_h)
                        if region:
                            page["regions"].add(region)
                    tex = decl_w = decl_h = region = None
    return pages


def find_texture(archives, stem):
    """Locate stem.dds or stem.tga in the archives. Returns (big_path, internal, off, size)."""
    for ext in (".dds", ".tga"):
        for prefix in TEXTURE_DIRS:
            want = f"{prefix}{stem}{ext}"
            for big_path, entries in archives:
                if want in entries:
                    off, size = entries[want]
                    return big_path, want, off, size
    return None


def run(cmd):
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True)


# The engine recolors ZHC* textures on the CPU and only supports uncompressed
# formats for it, so a DXT override silently breaks team colors.
SKIP_PREFIXES = ("zhc",)


def source_has_alpha(raw):
    """Whether the original file's pixel FORMAT carries alpha.

    The engine picks blend modes from the texture format (Has_Alpha), so the
    override must keep the same answer: DXT1/24-bit stay opaque, DXT3/5 and
    32-bit/alpha-bearing formats keep alpha.
    """
    if raw[:4] == b"DDS ":
        flags, fourcc = struct.unpack("<II", raw[80:88])
        if flags & 0x4:
            return fourcc != 0x31545844  # 'DXT1'
        return bool(flags & 0x1)
    if len(raw) > 18:
        bpp, desc = raw[16], raw[17]
        return bpp == 32 or (bpp == 16 and (desc & 0x0F) > 0)
    return False


def to_png(raw, png):
    return run([MAGICK, raw, "-strip", "-define", "png:exclude-chunks=gAMA,cHRM,sRGB,iCCP", png])


def alpha_is_binary(png):
    r = run([MAGICK, png, "-alpha", "extract", "-format", "%k", "info:"])
    return r.returncode == 0 and r.stdout.strip().isdigit() and int(r.stdout.strip()) <= 2


def apply_source_alpha(final_png, src_png, out_png):
    """Replace final_png's alpha with the source alpha resized on its own.

    Super-resolution models treat alpha as color and smear masks (alpha-tested
    cutouts, house-color and specular masks), so alpha never goes through them.
    """
    size = image_size(final_png)
    if size is None:
        return None
    w, h = size
    filt = "point" if alpha_is_binary(src_png) else "Lanczos"
    r = run([MAGICK, final_png, "(", src_png, "-alpha", "extract", "-filter", filt,
             "-resize", f"{w}x{h}!", ")", "-alpha", "off", "-compose", "CopyOpacity",
             "-composite", out_png])
    return out_png if r.returncode == 0 else None


def write_dds(final_png, dst, has_alpha):
    """Opaque sources -> DXT1 (no alpha), alpha-bearing sources -> DXT5."""
    cmd = [MAGICK, final_png, "-strip"]
    if has_alpha:
        cmd += ["-define", "dds:compression=dxt5"]
    else:
        cmd += ["-alpha", "off", "-define", "dds:compression=dxt1"]
    return run(cmd + [dst]).returncode == 0


def image_size(path):
    r = run([MAGICK, "identify", "-format", "%w %h", path])
    if r.returncode != 0:
        return None
    w, h = r.stdout.split()
    return int(w), int(h)


def ai_upscale_dir(in_dir, out_dir):
    """Real-ESRGAN 4x on every PNG in in_dir (one model load for the batch)."""
    out_dir.mkdir(exist_ok=True)
    return run([REALESRGAN, "-i", in_dir, "-o", out_dir,
                "-s", "4", "-n", "realesrgan-x4plus", "-m", REALESRGAN_MODELS])


def build_page(src_png, page_info, scale, use_ai, workdir):
    """Upscale one atlas page sprite-by-sprite. Returns path to the final PNG."""
    size = image_size(src_png)
    if size is None:
        return None
    w, h = size

    base = workdir / "base.png"
    r = run([MAGICK, src_png, "-filter", "Lanczos", "-resize", f"{scale * 100}%",
             "-unsharp", "0x0.75+0.6+0.008", base])
    if r.returncode != 0:
        return None
    if not use_ai:
        return base

    # Regions are declared against the INI texture size; skip pages whose real
    # file size differs (coords would land in the wrong place).
    decl = page_info["decl"] or (w, h)
    if decl != (w, h):
        regions = []
    else:
        regions = [(l, t, rr, b) for (l, t, rr, b) in page_info["regions"]
                   if 0 <= l < rr <= w and 0 <= t < b <= h]

    # A single region covering (nearly) the whole page == standalone image.
    if not regions or (len(regions) == 1 and regions[0][2] >= w - 1 and regions[0][3] >= h - 1
                       and regions[0][0] == 0 and regions[0][1] == 0):
        whole_in = workdir / "whole"
        whole_in.mkdir(exist_ok=True)
        run([MAGICK, src_png, "-alpha", "off", whole_in / "page.png"])
        whole_out = workdir / "whole_up"
        if ai_upscale_dir(whole_in, whole_out).returncode == 0 and (whole_out / "page.png").exists():
            out = workdir / "whole_final.png"
            cmd = [MAGICK, whole_out / "page.png"]
            if scale != 4:
                cmd += ["-filter", "Lanczos", "-resize", f"{scale * 25}%"]
            if run(cmd + [out]).returncode == 0:
                return out
        return base

    # Crop each sprite, batch-upscale, paste back onto the Lanczos base.
    crops = workdir / "crops"
    crops.mkdir(exist_ok=True)
    placed = []
    for (l, t, rr, b) in sorted(regions):
        cw, ch = rr - l, b - t
        name = f"s_{l}_{t}_{cw}_{ch}.png"
        if run([MAGICK, src_png, "-crop", f"{cw}x{ch}+{l}+{t}", "+repage", "-alpha", "off",
                crops / name]).returncode == 0:
            placed.append((l, t, cw, ch, name))
    ups = workdir / "crops_up"
    if ai_upscale_dir(crops, ups).returncode != 0:
        return base

    out = workdir / "final.png"
    cmd = [MAGICK, base]
    for (l, t, cw, ch, name) in placed:
        up = ups / name
        if not up.exists():
            continue
        cmd += ["(", up]
        if scale != 4:
            cmd += ["-filter", "Lanczos", "-resize", f"{cw * scale}x{ch * scale}!"]
        cmd += [")", "-geometry", f"+{l * scale}+{t * scale}", "-composite"]
    if run(cmd + [out]).returncode != 0:
        return base
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gamedir", default=str(Path.home() / "GeneralsX/GeneralsZH"))
    ap.add_argument("--scale", type=int, default=4, choices=(2, 3, 4))
    ap.add_argument("--no-ai", action="store_true", help="force Lanczos even if Real-ESRGAN is installed")
    ap.add_argument("--clean", action="store_true", help="remove previously generated overrides and exit")
    ap.add_argument("--only", default="", help="process only page stems containing this substring")
    args = ap.parse_args()

    gamedir = Path(args.gamedir).expanduser()

    if args.clean:
        removed = 0
        for prefix in TEXTURE_DIRS:
            d = gamedir / prefix
            if d.is_dir():
                for f in d.glob("*.dds"):
                    f.unlink()
                    removed += 1
        print(f"Removed {removed} override textures from {gamedir}")
        return 0

    if not MAGICK:
        sys.exit("ImageMagick not found. Install with: brew install imagemagick")
    if not gamedir.is_dir():
        sys.exit(f"Game dir not found: {gamedir}")

    archives = game_archives(gamedir)
    print(f"Indexed {len(archives)} archives")

    pages = collect_mapped_images(archives)
    n_sprites = sum(len(p["regions"]) for p in pages.values())
    print(f"Found {len(pages)} UI texture pages / {n_sprites} sprite regions in MappedImages")

    use_ai = REALESRGAN.is_file() and not args.no_ai
    print(f"Upscaler: {'Real-ESRGAN 4x (AI, per-sprite)' if use_ai else 'Lanczos'} -> output {args.scale}x")

    done = missing = failed = 0
    for stem in sorted(pages):
        if stem.startswith(SKIP_PREFIXES) or args.only.lower() not in stem:
            continue
        hit = find_texture(archives, stem)
        if hit is None:
            missing += 1
            continue
        big_path, internal, off, size = hit
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            raw = workdir / Path(internal).name
            raw_bytes = read_entry(big_path, off, size)
            raw.write_bytes(raw_bytes)
            has_alpha = source_has_alpha(raw_bytes)
            src_png = workdir / "src.png"
            if to_png(raw, src_png).returncode != 0:
                failed += 1
                continue
            final_png = build_page(src_png, pages[stem], args.scale, use_ai, workdir)
            if final_png is None:
                failed += 1
                continue
            if has_alpha:
                final_png = apply_source_alpha(final_png, src_png, workdir / "final_alpha.png")
                if final_png is None:
                    failed += 1
                    continue
            # Mirror the archive-internal directory so localized art
            # (data/english/art/textures/...) overrides at the right path.
            dst = gamedir / Path(internal).parent / f"{stem}.dds"
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not write_dds(final_png, dst, has_alpha):
                failed += 1
                continue
            done += 1
            if done % 20 == 0:
                print(f"  ... {done} pages done")

    print(f"Done: {done} pages upscaled")
    print(f"      {missing} referenced but not found in archives (normal for a few), {failed} failed")
    print("Revert anytime with: python3 scripts/hd-ui-textures.py --clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
