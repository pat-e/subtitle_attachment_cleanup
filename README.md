# Subtitle Attachment Cleanup

A Python script to automatically clean up unnecessary font attachments from MKV video files.

When you remove unwanted subtitle streams (like foreign languages) from an MKV using tools like MKVToolNix, the font files attached to those removed subtitles are typically left behind, needlessly inflating the file size. This script reads your MKV files, inspects the remaining SSA/ASS subtitle tracks to discover which fonts are actually being used, and writes a new MKV without the unused font attachments.

## Features

- Parses `.ass` / `.ssa` tracks for font names on `Style` lines (`[V4 Styles]`, `[V4+ Styles]` and `[V4++ Styles]`) and for inline `\fn` overrides inside `{...}` blocks in `[Events]`. A leading `@` marks vertical text and is not part of the font name.
- Reads every face inside `.ttf`, `.otf`, and `.ttc` files with fontTools. The whole file is kept when any face is used.
- Matches family, subfamily, typographic family plus subfamily, full name, PostScript name, and variable-font named instances, using every language stored in the name table. `Bahnschrift Condensed` matches a later face in a collection, and a variable font whose named style is `Condensed`.
- Ignores case, spaces, hyphens, and underscores, so `Bahnschrift Condensed`, `BahnschriftCondensed`, and `Bahnschrift-Condensed` are the same name. Cryptic filenames such as `arialbd.ED3587CD.ttf` are matched from the name table, not from the file name alone.
- Drops a later attachment when its bytes are identical to one already kept (`CENTURY.TTF` and `Century.TTF`). Two files whose names differ only by case but whose contents differ, such as `Inkfree.ttf` and `InkFree.ttf`, are both kept and reported.
- Keeps a font, and prints a warning, when the file cannot be read.
- Leaves non-font attachments in place, such as cover images. Kept attachments are copied straight from the source, so their names, MIME types, descriptions, and UIDs do not change.
- Leaves tracks, default flags, chapters, the title, and track names unchanged, including an empty title and blank track names.
- Remuxes every file into `finished/` and moves the original to `original/`, even when no font is removed. `finished/` then holds the whole batch, and the remux also refreshes the track statistics tags (for example the element count MediaInfo shows).
- Moves a file that cannot be processed into `failed/` and continues with the next one.
- Writes one per-file processing log into `logs/` (`<filename stem>.log`) with timestamps, the font report, `mkvmerge` output, and final status/runtime.

## Prerequisites

Ensure the following tools and libraries are installed and accessible in your system's PATH:

1. **Python 3.8+**
2. **MKVToolNix** (specifically `mkvmerge` and `mkvextract`)
3. **fonttools** (Python library)

Install the required Python dependency:

For Windows or Ubuntu, you can use `pip`:

```bash
pip install fonttools
```

For Arch Linux (which enforces PEP 668), you should use `pacman` to install the system package:

```bash
sudo pacman -S python-fonttools
```

## Usage

Run the script from the directory that contains the `.mkv` files, or pass files and folders to it. You can also put the script on your `PATH`.

```bash
python subtitle_fonts_cleaner.py --help
python subtitle_fonts_cleaner.py --check
python subtitle_fonts_cleaner.py --dry-run
python subtitle_fonts_cleaner.py
python subtitle_fonts_cleaner.py "Episode 01.mkv" /path/to/season2/
python subtitle_fonts_cleaner.py --scan "Episode 01.mkv"
```

| Option | Description |
| --- | --- |
| `PATH ...` | MKV files or folders to process. Default: the current folder. Folders are not searched recursively. |
| `-n`, `--dry-run` | Print `KEEP` or `REMOVE` for every font attachment, with the reason, and list every requested font that matched nothing. Nothing is written or moved, and no folders are created. |
| `-v`, `--verbose` | Also list the internal names read from each embedded font. |
| `--scan` | Report only, with the internal names of each font (like `--dry-run --verbose`), and save a `.txt` report for each scanned file in `scan_results/` next to the MKV so you can look up missing fonts later without keeping the terminal open. Add a file name to scan just that file: `--scan movie.mkv`. |
| `--check` | Check that required tools (`mkvmerge`, `mkvextract`) and `fonttools` are installed, then exit without processing any files. |
| `-h`, `--help` | Print the usage text and exit. |

The script exits with code `1` if any file failed, so it can be used from other scripts.

### Folder structure

A real run creates these folders next to the processed `.mkv` files:

- `original/` — the unmodified `.mkv` files, moved here after a successful clean.
- `finished/` — the cleaned `.mkv` files: the original tracks, chapters, and non-font attachments, plus only the fonts the subtitles use.
- `logs/` — one `.log` file per processed `.mkv` (`<filename stem>.log`), containing timestamps, the font keep/remove report, `mkvmerge` output (warnings, errors, and summary), and final status/runtime. Not created during `--dry-run` or `--scan`.
- `failed/` — only created when a file could not be processed. The file is moved here unmodified; the error is printed for that file (and recorded in its log under `logs/`) and the summary at the end lists every failed file.
- `scan_results/` — only created by `--scan`. Holds one `<filename stem>.txt` report per scanned MKV (with internal font names and any missing fonts) without modifying or moving the MKVs. `--dry-run` still creates no folders or files at all.

Scratch files (extracted subtitles and fonts) go to the system temp folder and are removed automatically.

A backup in `original/` is never overwritten: if `original/` already holds a file with the same name, that file moves to `failed/` instead.

### Stopping and resuming a batch

Press `Ctrl+C` to stop a run. The file being remuxed stays where it was and its half-written output is deleted. Run the script again to continue: processed files are already in `original/`, failed ones in `failed/`, so only the remaining files are processed.

### Sample dry-run

```text
Scanning: Example Episode 01.mkv
  ASS/SSA tracks: 2
    Track 2 – Signs [eng]: 2 font(s) referenced
    Track 3 [ger]: 1 font(s) referenced
  Font attachments: 5
  Requested fonts (3): Bahnschrift Condensed, Century, Not Embedded
  KEEP   1 BahnschriftCondensed.ttc - matches requested font "Bahnschrift Condensed"
  KEEP   2 BahnschriftCondensed-VariableCollection.ttc - matches requested font "Bahnschrift Condensed"
  KEEP   3 CENTURY.TTF - matches requested font "Century"
  REMOVE 4 Century.TTF - duplicate of "CENTURY.TTF" (identical content)
  REMOVE 5 Comic.ttf - not used by any subtitle
  Requested fonts with no matching attachment:
    - Not Embedded
  Fonts: keep 3, remove 2
  Dry run: no files were written or moved.
```

With `--verbose` or `--scan`, each font line is followed by the internal names read from that file:

```text
  REMOVE 5 Comic.ttf - not used by any subtitle
           internal name: Comic Sans MS
```

### Typical workflow

1. Run `subtitle_fonts_cleaner.py --dry-run` in the episode folder to preview changes without writing anything, or use `--scan` (optionally with a file name) to also save `.txt` font reports in `scan_results/`.
2. Run `subtitle_fonts_cleaner.py` to process every MKV in the folder.
3. Check `logs/` for per-file details and `failed/`, if it was created, along with the summary at the end of the run.
4. Optionally run `--dry-run` on a file in `finished/` to verify the result.

## Legacy version

[`legacy/subtitle_fonts_cleaner_old.py`](legacy/subtitle_fonts_cleaner_old.py) is kept in this repository as a legacy fallback (the version before `1c52d77`). It is no longer actively maintained; use `subtitle_fonts_cleaner.py` for normal runs.

Notable differences in the legacy script:

- Processes only `.mkv` files in the current directory and supports only `--dry-run` (no path arguments, `--verbose`, or `--scan`).
- Copies a file unchanged instead of remuxing when no font is removed, and re-attaches kept files via `--attach-file` instead of preserving them by attachment ID.
- Uses a local `temp_subs_fonts/` scratch folder instead of the system temp folder, does not write per-file logs to `logs/`, and does not move failed files into `failed/`.

## License

MIT License. See the [LICENSE](LICENSE) file for more details.
