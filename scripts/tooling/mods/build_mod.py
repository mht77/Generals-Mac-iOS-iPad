#!/usr/bin/env python3
"""Pack a mod source folder into a BIG archive that the game loads with -mod.

Usage:
    build_mod.py --src assets/mods/naval [--game-dir ~/GeneralsX/GeneralsZH] [--out <BIG>]

Every file under <src>/Data keeps its relative path inside the archive (Data/INI/Object/X.ini becomes
Data\\INI\\Object\\X.ini). INI folders such as Data\\INI\\Object, PlayerTemplate, CommandSet, CommandButton and AIData
load every file in them, so a mod adds new files there instead of replacing retail ones.

Two generated inputs:
- <src>/derive.ini copies retail INI blocks from INIZH.big and edits them, so a mod object stays in step with the
  retail object it is based on. Each Derive block:

      Derive <NewName>
        From = <archive path> : <block header, e.g. Object AmericaWarFactory>
        From = @<earlier Derive name>  ; start from a block generated above instead
        From = <archive path>          ; the whole file, to replace a retail file the mod cannot extend
        Into = <archive path of the generated file>
        Wrap = <optional outer block, e.g. AIData>
        Set <Key> = <value>          ; replace the block's own field, or add it if missing
        Replace <old> => <new>       ; literal text replacement, must match at least once
        Sub <regex> => <new>         ; regular expression replacement, must match at least once
        RemoveModule <tag>           ; drop the Draw/Behavior block whose header names this module tag
        Append <line>                ; add a line before the block's End
      End

  <src>/elite.ini uses the same format and is read after derive.ini.

- <src>/skirmish_ai.txt Modify blocks are applied to the retail Data\\Scripts\\SkirmishScripts.scb, which the
  archive then carries; the engine prefers a -mod archive's copy over the loose retail file.

- <src>/models/<Name>.txt specs are composed from retail model pieces (compose_w3d.py) into Art\\W3D\\<Name>.W3D.

- <src>/reskins.txt copies retail models under a new name with some textures swapped:

      Reskin ABBtCmdHQA => ABBtCmdHQN               ; every Art\\W3D\\ABBtCmdHQA*.W3D
        Texture ABUAir.tga => ABUNav.tga From textures/NVAnchor.png
        Texture ZHCA_ABAir.tga => ZHCA_ABNav.tga From textures/NVAnchor.png InvertAlpha
      End

  Names are replaced in place, so each new name must be as long as the old one; chunk sizes then stay valid.
  From packs <src>/<png> as Art\\Textures\\<new>; InvertAlpha matches the ZHCA_ masks, whose alpha is inverted.

- <src>/icons.txt renders command-bar icons from models (render_icons.py) into Art\\Textures\\<Atlas>.tga, with their
  MappedImages in Data\\INI\\MappedImages\\TextureSize_512\\ZZ_<Atlas>.INI.

- <src>/strings.str holds new labels in STR format. They are appended to the retail Data\\Patch.str, which GeneralsX
  searches for labels that generals.csf lacks.

Launch the game with -mod <absolute path to the BIG>.
"""

import argparse
import re
import struct
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "maps"))
from bigfile import BigArchive, write_big  # noqa: E402
from compose_w3d import ARCHIVES, compose, parse_spec  # noqa: E402

DEFAULT_GAME_DIR = Path.home() / "GeneralsX" / "GeneralsZH"
DEFAULT_OUT = Path.home() / "Library" / "Application Support" / "GeneralsX" / "GeneralsZH" / "GeneralsXNaval.big"
PATCH_STR = "Data\\Patch.str"
SKIRMISH_SCB = "Data\\Scripts\\SkirmishScripts.scb"


class Derive:
    def __init__(self, name: str):
        self.name = name
        self.source = ""
        self.header = ""
        self.into = ""
        self.wrap: Optional[str] = None
        self.ops: List[tuple] = []


def parse_derive(text: str) -> List[Derive]:
    out, current = [], None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split(";", 1)[0].strip() if not raw.strip().startswith(("Replace", "Sub", "Append")) else raw.strip()
        if not line:
            continue
        word, _, rest = line.partition(" ")
        if current is None:
            if word != "Derive" or not rest:
                raise ValueError(f"derive.ini:{number}: expected 'Derive <name>'")
            current = Derive(rest.strip())
        elif word == "End":
            if not (current.source and current.into):
                raise ValueError(f"derive.ini:{number}: Derive {current.name} needs From and Into")
            out.append(current)
            current = None
        elif word == "From":
            source = rest.lstrip("= ").strip()
            if source.startswith("@"):
                current.source, current.header = source, ""
            else:
                path, _, header = source.partition(" : ")
                current.source, current.header = path.strip(), header.strip()
        elif word == "Into":
            current.into = rest.lstrip("= ").strip()
        elif word == "Wrap":
            current.wrap = rest.lstrip("= ").strip()
        elif word == "Set":
            key, _, value = rest.partition("=")
            current.ops.append(("set", key.strip(), value.strip()))
        elif word == "Replace":
            old, sep, new = rest.partition("=>")
            if not sep:
                raise ValueError(f"derive.ini:{number}: Replace needs '<old> => <new>'")
            current.ops.append(("replace", old.strip(), new.strip()))
        elif word == "Sub":
            old, sep, new = rest.partition("=>")
            if not sep:
                raise ValueError(f"derive.ini:{number}: Sub needs '<regex> => <new>'")
            current.ops.append(("sub", old.strip(), new.strip()))
        elif word == "RemoveModule":
            current.ops.append(("remove", rest.strip(), None))
        elif word == "Append":
            current.ops.append(("append", rest.rstrip(), None))
        else:
            raise ValueError(f"derive.ini:{number}: unknown directive '{word}'")
    if current is not None:
        raise ValueError(f"derive.ini: Derive {current.name} has no End")
    return out


def extract_block(text: str, header: str) -> List[str]:
    """Lines of the block whose first line starts with header, up to the End at the same indentation."""
    lines = text.replace("\r", "").split("\n")
    pattern = re.compile(r"^(\s*)" + re.escape(header) + r"(\s|;|$)")
    for start, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        indent = match.group(1)
        for end in range(start + 1, len(lines)):
            stripped = lines[end].split(";", 1)[0].rstrip()
            if stripped.lower() == (indent + "end").lower():
                return lines[start:end + 1]
        raise ValueError(f"no End for '{header}'")
    raise ValueError(f"'{header}' not found")


def apply_ops(block: List[str], d: Derive, rename: bool = True) -> List[str]:
    if rename:
        kind = block[0].split()[0]
        block = [re.sub(r"^(\s*" + re.escape(kind) + r"\s+)\S+", lambda m: m.group(1) + d.name, block[0],
                        count=1)] + block[1:]
    field_lines = [i for i, line in enumerate(block[1:-1], 1) if re.match(r"^\s+\w+\s*=", line)]
    top_indent = min((len(block[i]) - len(block[i].lstrip()) for i in field_lines), default=2)
    for op, a, b in d.ops:
        if op == "set":
            hits = [i for i in field_lines if len(block[i]) - len(block[i].lstrip()) == top_indent
                    and re.match(r"^\s*" + re.escape(a) + r"\s*=", block[i])]
            if len(hits) > 1:
                raise ValueError(f"{d.name}: field {a} appears {len(hits)} times")
            line = " " * top_indent + f"{a} = {b}"
            if hits:
                block[hits[0]] = line
            else:
                block.insert(len(block) - 1, line)
        elif op == "replace":
            text = "\n".join(block)
            if a not in text:
                raise ValueError(f"{d.name}: '{a}' not found")
            block = text.replace(a, b).split("\n")
        elif op == "sub":
            text, count = re.subn(a, b, "\n".join(block))
            if not count:
                raise ValueError(f"{d.name}: pattern '{a}' not found")
            block = text.split("\n")
        elif op == "remove":
            starts = [i for i, line in enumerate(block) if re.match(r"^\s*(Draw|Behavior)\s*=\s*\w+\s+" + re.escape(a) + r"\b",
                                                                       line)]
            if len(starts) != 1:
                raise ValueError(f"{d.name}: module {a} found {len(starts)} times")
            start = starts[0]
            indent = len(block[start]) - len(block[start].lstrip())
            end = next(i for i in range(start + 1, len(block))
                       if block[i].split(";", 1)[0].strip().lower() == "end"
                       and len(block[i]) - len(block[i].lstrip()) == indent)
            del block[start:end + 1]
        else:
            block.insert(len(block) - 1, " " * top_indent + a)
        field_lines = [i for i, line in enumerate(block[1:-1], 1) if re.match(r"^\s+\w+\s*=", line)]
    return block


def build_derived(spec: str, ini: BigArchive) -> Dict[str, bytes]:
    outputs: Dict[str, List[str]] = {}
    wraps: Dict[str, Optional[str]] = {}
    made: Dict[str, List[str]] = {}
    whole = set()
    for d in parse_derive(spec):
        if d.source.startswith("@"):
            if d.source[1:] not in made:
                raise ValueError(f"{d.name}: {d.source} is not derived above")
            block = apply_ops(list(made[d.source[1:]]), d)
        else:
            text = ini.read(ini.find(d.source)).decode("latin-1")
            if not d.header:
                if d.into in outputs:
                    raise ValueError(f"{d.name}: {d.into} is a whole-file copy and cannot share its file")
                outputs[d.into] = apply_ops(text.replace("\r", "").split("\n"), d, rename=False)
                wraps[d.into] = None
                whole.add(d.into)
                continue
            block = apply_ops(extract_block(text, d.header), d)
        made[d.name] = block
        if d.into in whole:
            raise ValueError(f"{d.name}: {d.into} is a whole-file copy and cannot share its file")
        outputs.setdefault(d.into, []).extend(["; Generated by build_mod.py from " + d.source, *block, ""])
        if wraps.setdefault(d.into, d.wrap) != d.wrap:
            raise ValueError(f"{d.into}: mixed Wrap values")
    files = {}
    for into, lines in outputs.items():
        if wraps[into]:
            lines = [wraps[into], *lines, "End"]
        files[into] = ("\r\n".join(lines) + "\r\n").encode("latin-1")
    return files


def replace_same_length(data: bytes, old: str, new: str) -> Tuple[bytes, int]:
    """Case-insensitive replacement that keeps each matched character's case, so uppercased mesh names follow."""
    if len(old) != len(new):
        raise ValueError(f"reskin: '{new}' must be as long as '{old}'")
    count = 0

    def swap(match):
        nonlocal count
        count += 1
        return "".join(n.upper() if o.isupper() else n.lower() if o.islower() else n
                       for o, n in zip(match.group(0).decode("latin-1"), new)).encode("latin-1")

    return re.sub(re.escape(old.encode("latin-1")), swap, data, flags=re.I), count


def tga_from_png(path: Path, invert_alpha: bool) -> bytes:
    from PIL import Image, ImageChops
    image = Image.open(path).convert("RGBA")
    if invert_alpha:
        r, g, b, a = image.split()
        image = Image.merge("RGBA", (r, g, b, ImageChops.invert(a)))
    w, h = image.size
    header = struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, w, h, 32, 0)
    return header + image.transpose(Image.FLIP_TOP_BOTTOM).tobytes("raw", "BGRA")


def build_reskins(text: str, src: Path, archives: List[BigArchive]) -> Dict[str, bytes]:
    files: Dict[str, bytes] = {}
    current = None
    for number, raw in enumerate(text.splitlines(), 1):
        words = raw.split(";", 1)[0].split()
        if not words:
            continue
        if words[0] == "Reskin" and len(words) == 4 and words[2] == "=>" and current is None:
            current = (words[1], words[3], [])
        elif words[0] == "Texture" and current and len(words) >= 4 and words[2] == "=>":
            opts = words[4:]
            if opts[:1] == ["From"] and len(opts) >= 2:
                files[f"Art\\Textures\\{words[3]}"] = tga_from_png(src / opts[1], "InvertAlpha" in opts[2:])
            elif opts:
                raise ValueError(f"reskins:{number}: unexpected '{' '.join(opts)}'")
            current[2].append((words[1], words[3]))
        elif words[0] == "End" and current:
            old, new, textures = current
            sources: Dict[str, bytes] = {}
            for archive in archives:
                for name in archive.names():
                    base = name.rsplit("\\", 1)[-1]
                    if (name.lower().startswith("art\\w3d\\") and base.lower().startswith(old.lower())
                            and base.lower().endswith(".w3d") and base.lower() not in sources):
                        sources[base.lower()] = (base, archive.read(name))
            if not sources:
                raise ValueError(f"reskins:{number}: no models start with {old}")
            unused = {tex_old for tex_old, _ in textures}
            for base, data in sorted(sources.values()):
                data, _ = replace_same_length(data, old, new)
                for tex_old, tex_new in sorted(textures, key=lambda t: -len(t[0])):
                    data, hits = replace_same_length(data, tex_old, tex_new)
                    if hits:
                        unused.discard(tex_old)
                files[f"Art\\W3D\\{new}{base[len(old):-4]}.W3D"] = data
            if unused:
                raise ValueError(f"reskins:{number}: no {old} model uses {', '.join(sorted(unused))}")
            current = None
        else:
            raise ValueError(f"reskins:{number}: unexpected '{raw.strip()}'")
    if current:
        raise ValueError(f"reskins: Reskin {current[0]} has no End")
    return files


def collect(data_dir: Path) -> Dict[str, bytes]:
    files = {}
    for path in sorted(data_dir.rglob("*")):
        if path.is_file() and not path.name.startswith("."):
            files["\\".join(path.relative_to(data_dir.parent).parts)] = path.read_bytes()
    return files


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--src", type=Path, required=True, help="mod source folder (contains Data/...)")
    p.add_argument("--game-dir", type=Path, default=DEFAULT_GAME_DIR, help="folder with INIZH.big and PatchData.big")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help="BIG to write")
    args = p.parse_args(argv)
    game_dir = args.game_dir.expanduser()

    files = collect(args.src / "Data") if (args.src / "Data").is_dir() else {}
    specs = [path for path in (args.src / "derive.ini", args.src / "elite.ini") if path.exists()]
    if specs:
        spec = "\n".join(path.read_text() for path in specs)
        for name, data in build_derived(spec, BigArchive(game_dir / "INIZH.big")).items():
            if name in files:
                p.error(f"{name} is both generated and present in the source folder")
            files[name] = data
    for spec in sorted((args.src / "models").glob("*.txt")):
        name, pieces = parse_spec(spec.read_text())
        files[f"Art\\W3D\\{name}.W3D"], _ = compose(name, pieces, [BigArchive(a) for a in ARCHIVES if a.exists()])
    reskins = args.src / "reskins.txt"
    if reskins.exists():
        files.update(build_reskins(reskins.read_text(), args.src, [BigArchive(a) for a in ARCHIVES if a.exists()]))
    icons = args.src / "icons.txt"
    if icons.exists():
        from render_icons import render_atlas
        atlas, tga, ini, _ = render_atlas(icons.read_text(), args.src / "models")
        files[f"Art\\Textures\\{atlas}.tga"] = tga
        files[f"Data\\INI\\MappedImages\\TextureSize_512\\ZZ_{atlas}.INI"] = ini
    strings = args.src / "strings.str"
    if strings.exists():
        patch = BigArchive(game_dir / "PatchData.big")
        retail = patch.read(patch.find("Patch.str")).replace(b"\r", b"").rstrip(b"\n")
        files[PATCH_STR] = (retail + b"\n\n" + strings.read_bytes().replace(b"\r", b"")).replace(b"\n", b"\r\n")
    ai_spec = args.src / "skirmish_ai.txt"
    if ai_spec.exists():
        from skirmish_ai import modify_scb, parse_spec as parse_ai_spec
        _, _, modifies = parse_ai_spec(ai_spec.read_text())
        if modifies:
            scb = game_dir / "Data" / "Scripts" / "SkirmishScripts.scb"
            files[SKIRMISH_SCB] = modify_scb(scb.read_bytes(), modifies)
    if not files:
        p.error(f"nothing to pack under {args.src}")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    write_big(args.out, files)
    archive = BigArchive(args.out)
    for name, data in files.items():
        if archive.read(name) != data:
            raise SystemExit(f"read-back mismatch for {name}")
    for name in sorted(files):
        print(name)
    print(f"written: {args.out} ({len(files)} files, {args.out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
