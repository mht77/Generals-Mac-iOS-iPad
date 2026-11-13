#!/usr/bin/env python3
"""Generate an HD override pack for the WHOLE game's world textures (terrain,
units, buildings, effects) — the heavy sibling of hd-ui-textures.py.

Same override mechanism (loose .dds files beat .big archives, .dds beats .tga,
UVs are file-resolution-independent), but applied to every texture the 3D world
uses instead of just the UI atlas pages. World textures are standalone images
(W3D models and terrain reference whole files, not atlas regions), so
whole-file upscaling is correct here — no per-sprite work needed.

THIS IS A LONG JOB. Expect on the order of 1500+ textures; with Real-ESRGAN on
an Apple-Silicon GPU budget roughly 1-3 hours at --scale 2 and more at 4x, plus
several GB of disk. Run it overnight; it is RESUMABLE — already-generated files
are skipped, so you can interrupt and rerun freely.

What it deliberately skips:
  - UI pages handled by hd-ui-textures.py (MappedImages references)
  - water/caustic animation frames and lookup images (patterns below) whose
    exact pixel values the renderer treats as data, not art

Usage:
  python3 scripts/hd-game-textures.py --dry-run          # plan only: counts + size
  python3 scripts/hd-game-textures.py                    # 2x AI upscale (default)
  python3 scripts/hd-game-textures.py --scale 4          # maximum quality, huge
  python3 scripts/hd-game-textures.py --no-ai            # fast Lanczos-only pass
  python3 scripts/hd-game-textures.py --only sctank      # substring filter (test runs)
  python3 scripts/hd-game-textures.py --clean            # remove all world overrides
  python3 scripts/hd-game-textures.py --repair           # fix existing overrides in place (fast, no AI)

GeneralsX @feature Claude 06/07/2026 Full-game HD texture pipeline (prepared, not yet run)
"""

import argparse
import importlib.util
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Reuse the BIG parser / archive helpers from the UI script.
_spec = importlib.util.spec_from_file_location(
    "hd_ui", Path(__file__).with_name("hd-ui-textures.py"))
hd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hd)

# Textures whose pixels are data for the renderer (animation lookup tables,
# caustics, cloud shadow projections) — resampling them changes behavior, not
# just looks. Matched as lowercase substrings of the file stem.
SKIP_PATTERNS = ("caust", "watersurface", "cloud", "noise", "lookup")

# Terrain lives in its own archive directory alongside art/textures.
GAME_TEXTURE_DIRS = ("art/textures/", "art/terrain/", "data/english/art/textures/")


def collect_world_textures(archives, ui_stems, include_skipped=False):
    """Every .tga/.dds under the art dirs, minus UI pages and skip patterns.

    Returns {stem_lower: (big_path, internal, offset, size)}. The engine loads a
    .dds in preference to a .tga of the same name, so the .dds is the source of
    truth when both exist; within one extension the first archive wins, and
    Patch*.big archives are ordered first by the caller.
    """
    out = {}
    for ext in (".dds", ".tga"):
        for big_path, entries in archives:
            for internal, (offset, size) in entries.items():
                if not internal.endswith(ext):
                    continue
                if not any(internal.startswith(d) or f"/{d}" in internal for d in GAME_TEXTURE_DIRS):
                    continue
                stem = Path(internal).stem.lower()
                if stem in out or stem in ui_stems:
                    continue
                if not include_skipped and (
                        stem.startswith(hd.SKIP_PREFIXES) or any(p in stem for p in SKIP_PATTERNS)):
                    continue
                out[stem] = (big_path, internal, offset, size)
    return out


def repair(gamedir, archives, only):
    """Re-encode already-generated overrides against their original textures.

    Covers both world and UI overrides: anything under the texture dirs that
    has a loose .dds and a matching archive source.
    """
    if not hd.MAGICK:
        sys.exit("ImageMagick not found. Install with: brew install imagemagick")
    sources = collect_world_textures(archives, set(), include_skipped=True)
    removed = fixed = failed = untouched = 0
    for stem, (big_path, internal, off, size) in sorted(sources.items()):
        if only and only not in stem:
            continue
        dst = gamedir / Path(internal).parent / f"{Path(internal).stem}.dds"
        if not dst.is_file():
            continue
        if stem.startswith(hd.SKIP_PREFIXES):
            dst.unlink()
            removed += 1
            continue
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            raw_bytes = hd.read_entry(big_path, off, size)
            has_alpha = hd.source_has_alpha(raw_bytes)
            raw = workdir / Path(internal).name
            raw.write_bytes(raw_bytes)
            src_png = workdir / "src.png"
            cur_png = workdir / "cur.png"
            if hd.to_png(raw, src_png).returncode != 0 or hd.to_png(dst, cur_png).returncode != 0:
                failed += 1
                continue
            final = cur_png
            if has_alpha:
                final = hd.apply_source_alpha(cur_png, src_png, workdir / "final.png")
                if final is None:
                    failed += 1
                    continue
            if not hd.write_dds(final, dst, has_alpha):
                failed += 1
                continue
            fixed += 1
    print(f"Repair: {fixed} re-encoded, {removed} team-color overrides removed, {failed} failed")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gamedir", default=str(Path.home() / "GeneralsX/GeneralsZH"))
    ap.add_argument("--scale", type=int, default=2, choices=(2, 4),
                    help="output scale; 2x is the sane default for world textures (VRAM!)")
    ap.add_argument("--no-ai", action="store_true", help="force Lanczos even if Real-ESRGAN is installed")
    ap.add_argument("--only", default="", help="process only stems containing this substring")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    ap.add_argument("--clean", action="store_true", help="remove previously generated world overrides")
    ap.add_argument("--repair", action="store_true",
                    help="fix existing overrides in place (no re-upscaling): drop team-color "
                         "textures, restore original alpha, match the original DXT1/DXT5 format")
    args = ap.parse_args()

    gamedir = Path(args.gamedir).expanduser()
    if not gamedir.is_dir():
        sys.exit(f"Game dir not found: {gamedir}")

    archives = hd.game_archives(gamedir)

    # UI pages are managed (per-sprite!) by hd-ui-textures.py — never touch them here.
    ui_stems = set(hd.collect_mapped_images(archives).keys())
    world = collect_world_textures(archives, ui_stems)
    if args.only:
        world = {s: v for s, v in world.items() if args.only.lower() in s}

    if args.clean:
        removed = 0
        for stem, (big_path, internal, _, _) in world.items():
            dst = gamedir / Path(internal).parent / f"{Path(internal).stem}.dds"
            if dst.exists():
                dst.unlink()
                removed += 1
        # Overrides written by earlier versions that no longer qualify (team-color textures).
        for d in GAME_TEXTURE_DIRS:
            for f in (gamedir / d).glob("*.dds"):
                if f.stem.lower().startswith(hd.SKIP_PREFIXES):
                    f.unlink()
                    removed += 1
        print(f"Removed {removed} world override textures")
        return 0

    if args.repair:
        return repair(gamedir, archives, args.only.lower())

    use_ai = hd.REALESRGAN.is_file() and not args.no_ai
    total_bytes = sum(v[3] for v in world.values())
    est_out_gb = total_bytes * (args.scale ** 2) / 1e9  # DXT out ≈ source scale²
    print(f"Plan: {len(world)} world textures ({total_bytes / 1e6:.0f} MB source)")
    print(f"      upscaler: {'Real-ESRGAN (AI)' if use_ai else 'Lanczos'} -> {args.scale}x")
    print(f"      estimated output: ~{est_out_gb:.1f} GB; estimated time with AI: "
          f"~{len(world) * (4 if args.scale == 2 else 10) / 60:.0f}-{len(world) * (8 if args.scale == 2 else 20) / 60:.0f} min")
    print(f"      skipped as UI-managed: {len(ui_stems)}; resumable: yes (existing outputs kept)")
    if args.dry_run:
        return 0

    if not hd.MAGICK:
        sys.exit("ImageMagick not found. Install with: brew install imagemagick")

    done = skipped = failed = 0
    for stem in sorted(world):
        big_path, internal, off, size = world[stem]
        dst = gamedir / Path(internal).parent / f"{Path(internal).stem}.dds"
        if dst.exists():
            skipped += 1
            continue
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            raw = workdir / Path(internal).name
            raw_bytes = hd.read_entry(big_path, off, size)
            raw.write_bytes(raw_bytes)
            has_alpha = hd.source_has_alpha(raw_bytes)
            src_png = workdir / "in" / "src.png"
            src_png.parent.mkdir()
            if hd.to_png(raw, src_png).returncode != 0:
                failed += 1
                continue
            final = None
            if use_ai:
                up_dir = workdir / "up"
                rgb_png = workdir / "rgb" / "src.png"
                rgb_png.parent.mkdir()
                hd.run([hd.MAGICK, src_png, "-alpha", "off", rgb_png])
                if hd.ai_upscale_dir(rgb_png.parent, up_dir).returncode == 0 and (up_dir / "src.png").exists():
                    final = workdir / "final.png"
                    cmd = [hd.MAGICK, up_dir / "src.png"]
                    if args.scale != 4:
                        cmd += ["-filter", "Lanczos", "-resize", f"{args.scale * 25}%"]
                    if hd.run(cmd + [final]).returncode != 0:
                        final = None
            if final is None:
                final = workdir / "final.png"
                if hd.run([hd.MAGICK, src_png, "-filter", "Lanczos",
                           "-resize", f"{args.scale * 100}%", final]).returncode != 0:
                    failed += 1
                    continue
            if has_alpha:
                final = hd.apply_source_alpha(final, src_png, workdir / "final_alpha.png")
                if final is None:
                    failed += 1
                    continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not hd.write_dds(final, dst, has_alpha):
                failed += 1
                continue
            done += 1
            if done % 50 == 0:
                print(f"  ... {done} done ({skipped} already existed)")

    print(f"Done: {done} upscaled, {skipped} already existed, {failed} failed")
    print("Revert anytime with: python3 scripts/hd-game-textures.py --clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
