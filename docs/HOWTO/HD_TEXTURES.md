# HD Textures

Two scripts upscale the game's textures and write them as loose `.dds` files into your game folder. The engine
prefers a loose `.dds` over anything inside a `.big` archive, so the originals stay untouched. You can delete the
overrides at any time.

| Script | What it upscales | Default scale | Time |
|---|---|---|---|
| `scripts/hd-ui-textures.py` | Menus, control bar, icons (the MappedImages atlas pages) | 4x | minutes |
| `scripts/hd-game-textures.py` | Everything in the 3D world: terrain, units, buildings, effects | 2x | 1–3 hours |

The generated files come from EA's retail art. Never commit them or share them. Anyone with the game can generate
their own.

## Requirements

- The game files, installed in `~/GeneralsX/GeneralsZH` (see [Getting the Game Files](GETTING_THE_GAME_FILES.md)).
  If your copy is somewhere else, add `--gamedir <path>` to every command below.
- Python 3.
- ImageMagick:

  ```bash
  brew install imagemagick
  ```

- Real-ESRGAN (optional, but much better results). Without it the scripts fall back to plain Lanczos resizing.
  Download the `realesrgan-ncnn-vulkan-*-macos.zip` (or `-ubuntu.zip`) from the
  [Real-ESRGAN releases](https://github.com/xinntao/Real-ESRGAN/releases), and put the executable and its `models`
  folder in `~/GeneralsX/tools/`:

  ```text
  ~/GeneralsX/tools/realesrgan-ncnn-vulkan
  ~/GeneralsX/tools/models/realesrgan-x4plus.bin
  ~/GeneralsX/tools/models/realesrgan-x4plus.param
  ```

  On macOS, clear the download quarantine so the executable can run:

  ```bash
  xattr -dr com.apple.quarantine ~/GeneralsX/tools
  ```

## Steps

Run the commands from the repository root. Close the game first.

1. Upscale the UI:

   ```bash
   python3 scripts/hd-ui-textures.py
   ```

   Each sprite is upscaled on its own and then put back into its atlas page, so neighbouring icons don't bleed into
   each other.

2. Check the plan for the world textures (count, estimated disk space and time):

   ```bash
   python3 scripts/hd-game-textures.py --dry-run
   ```

3. Upscale the world textures. This is the long run, so start it overnight:

   ```bash
   python3 scripts/hd-game-textures.py
   ```

   You can stop it and start it again: textures that are already done are skipped. Expect roughly 1.5 GB of output
   at 2x. `--scale 4` looks sharper, but it is about four times the size and uses a lot more VRAM.

4. Start the game. The overrides load automatically.

## Options

| Option | Scripts | Effect |
|---|---|---|
| `--gamedir <path>` | both | Game folder (default `~/GeneralsX/GeneralsZH`) |
| `--scale N` | both | Output scale: UI 2, 3 or 4; world 2 or 4 |
| `--no-ai` | both | Use Lanczos even if Real-ESRGAN is installed (fast) |
| `--only <text>` | both | Only textures whose name contains `<text>`, e.g. `--only sctank` for a test run |
| `--dry-run` | world | Print the plan and exit |
| `--repair` | world | Fix existing overrides in place, without upscaling again: restore the original alpha and DXT1/DXT5 format, and drop team-colour textures |
| `--clean` | both | Remove the generated overrides |

## Removing the overrides

Remove only the world textures:

```bash
python3 scripts/hd-game-textures.py --clean
```

Remove everything:

```bash
python3 scripts/hd-ui-textures.py --clean
```

The UI script's `--clean` deletes every `.dds` in `Art/Textures` and `Data/English/Art/Textures`, so it removes the
world overrides as well. If you only want to undo the UI, run it and then run step 3 again.

## Troubleshooting

- **`ImageMagick not found`**: install it with `brew install imagemagick`, then open a new terminal.
- **The output says Lanczos when you expected Real-ESRGAN**: the executable is not at
  `~/GeneralsX/tools/realesrgan-ncnn-vulkan`, or the quarantine flag is still set.
- **Black or see-through units or props**: these are overrides written by an older version of the script. Run
  `python3 scripts/hd-game-textures.py --repair`. If one is still wrong, delete its `.dds` and run step 3 again;
  only the missing file is regenerated.
- **Team colours are missing**: team-colour textures (`ZHC*`) are deliberately never upscaled. If an older run left
  some, `--repair` or `--clean` removes them.
- **Stutter or out-of-memory errors on a GPU with little memory**: use the default 2x for world textures, not 4x.
