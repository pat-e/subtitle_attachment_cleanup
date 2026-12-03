#!/usr/bin/env python3
"""Remove unused font attachments from MKV files.

The script reads each ASS/SSA subtitle track, works out which fonts it asks
for, and writes a new MKV that keeps only those fonts. Matching covers every
face in a .ttf, .otf, or .ttc, including variable-font named instances.

Every file is remuxed into finished/, even when no font is removed, and the
original moves into original/. A file that cannot be processed moves into
failed/, so a re-run after an interrupted batch continues with the rest.
One log per file is written to logs/. --dry-run only prints the report;
--scan also saves a per-file .txt report in scan_results/.
"""

from __future__ import annotations

import argparse
import codecs
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TextIO

try:
    from fontTools.ttLib import TTCollection, TTFont
except ImportError:  # Help must still work if fontTools is missing.
    TTCollection = None
    TTFont = None


_NAME_IDS = (1, 2, 4, 6, 16, 17)
_FONT_MIME_TOKENS = ("font", "truetype", "opentype", "sfnt")
_FONT_EXTENSIONS = {".ttf", ".otf", ".ttc", ".otc", ".tte", ".dfont", ".woff", ".woff2"}
_FN_TAG = re.compile(r"\\fn([^\\}]+)")
_OVERRIDE_BLOCK = re.compile(r"\{([^}]*)\}")
_STYLE_SECTIONS = {"[v4+ styles]", "[v4 styles]", "[v4++ styles]"}
_DISPLAY_NAME_IDS = (1, 4, 16)
_PROGRESS_LINE = re.compile(r"^[\w\s]+:\s*\d+%$")

ORIGINAL_DIR = "original"
FINISHED_DIR = "finished"
FAILED_DIR = "failed"
LOGS_DIR = "logs"
SCAN_RESULTS_DIR = "scan_results"
REQUIRED_TOOLS = ("mkvmerge", "mkvextract")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="subtitle_fonts_cleaner.py",
        description=(
            "Remove font attachments that no ASS/SSA subtitle uses.\n"
            "\n"
            "For each MKV it reads every ASS/SSA track, keeps the attached\n"
            "fonts those tracks request, and drops the rest. Non-font\n"
            "attachments stay. Tracks, default flags, chapters, the title,\n"
            "and track names are left as they are.\n"
            "\n"
            "Every file is remuxed into finished/, even when no font is\n"
            "removed, and the original moves into original/. A file that\n"
            "cannot be processed moves into failed/. One log per file is\n"
            "written to logs/. These folders are created next to each MKV.\n"
            "When a font cannot be identified it is kept."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        default=[Path.cwd()],
        metavar="PATH",
        help=(
            "MKV files or folders to process (default: the current folder). "
            "Folders are not searched recursively."
        ),
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help=(
            "Print keep or remove for each font, list requested fonts that "
            "matched nothing, and do not write or move any files."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Also list the internal names read from each embedded font.",
    )
    parser.add_argument(
        "--scan",
        action="store_true",
        help=(
            "Report only, with the internal names of each font (like "
            "--dry-run --verbose), and save one .txt report per file in "
            "scan_results/. Add a file name to scan just that file, "
            "e.g. --scan movie.mkv."
        ),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check required tools (mkvmerge, mkvextract) and fonttools, then exit. Does not process any files.",
    )
    args = parser.parse_args(argv)
    if args.scan:
        args.dry_run = True
        args.verbose = True
    return args


def normalize_font_key(name: str) -> str:
    """Compare font names ignoring case, spaces, hyphens, and underscores.

    A leading @ is the ASS marker for vertical text and is not part of the
    family name. Only one leading marker is removed.
    """
    text = name.strip().replace("\ufeff", "").replace("\x00", "")
    if text.startswith("@") or text.startswith("\uff20"):
        text = text[1:].strip()
    return "".join(
        ch for ch in text.casefold() if not ch.isspace() and ch not in "-_"
    )


def read_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="ignore")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="ignore")
    return raw.decode("utf-8", errors="ignore")


def read_ass_font_names(ass_path: Path) -> set[str]:
    """Fonts requested by Style lines and inline \\fn tags, in original spelling.

    Names are taken from every [V4 Styles] / [V4+ Styles] line and from every
    \\fn override in [Events]. The caller strips a leading @ when matching.
    """
    fonts: set[str] = set()
    in_styles = False
    in_events = False
    fontname_idx = -1

    for raw_line in read_text(ass_path).splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("["):
            header = line.lower()
            in_styles = header in _STYLE_SECTIONS
            in_events = header == "[events]"
            fontname_idx = -1
            continue

        if in_styles:
            lowered = line.lower()
            if lowered.startswith("format:"):
                columns = [part.strip().lower() for part in line.split(":", 1)[1].split(",")]
                fontname_idx = columns.index("fontname") if "fontname" in columns else -1
            elif lowered.startswith("style:") and fontname_idx != -1:
                columns = [part.strip() for part in line.split(":", 1)[1].split(",")]
                if len(columns) > fontname_idx and columns[fontname_idx]:
                    fonts.add(columns[fontname_idx])
        elif in_events:
            # Override tags only work inside {...}; a \fn in the plain text
            # is shown literally and requests no font.
            for block in _OVERRIDE_BLOCK.findall(line):
                for match in _FN_TAG.findall(block):
                    name = match.strip()
                    if name:
                        fonts.add(name)
    return fonts


def _clean_name(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = text.replace("\x00", "").replace("\ufeff", "").strip()
    if not cleaned or len(cleaned) > 512:
        return None
    if "\n" in cleaned or "\r" in cleaned:
        return None
    return cleaned


def _name_strings(font, name_id: int) -> list[str]:
    if not isinstance(name_id, int) or name_id <= 0 or name_id == 0xFFFF:
        return []
    if "name" not in font:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for record in font["name"].names:
        if record.nameID != name_id:
            continue
        try:
            text = _clean_name(record.toUnicode())
        except Exception:
            continue
        if text and text not in seen:
            seen.add(text)
            found.append(text)
    return found


def _combine(names: set[str], families: list[str], subfamilies: list[str]) -> None:
    for family in families:
        for subfamily in subfamilies:
            if family.casefold() == subfamily.casefold():
                continue
            names.add(f"{family} {subfamily}")


def face_match_names(font) -> set[str]:
    """Names one face can be requested by.

    That is the family, typographic family, subfamily, full name, and
    PostScript name in every language, plus family + subfamily and each
    variable-font named instance (on its own and after its family).
    """
    by_id = {name_id: _name_strings(font, name_id) for name_id in _NAME_IDS}
    names: set[str] = set()
    for values in by_id.values():
        names.update(values)

    legacy_family = by_id[1]
    legacy_sub = by_id[2]
    typo_family = by_id[16]
    typo_sub = by_id[17]
    _combine(names, legacy_family, legacy_sub)
    _combine(names, typo_family, typo_sub)
    _combine(names, legacy_family, typo_sub)
    _combine(names, typo_family, legacy_sub)

    families: list[str] = []
    for family in legacy_family + typo_family:
        if family not in families:
            families.append(family)

    if "fvar" in font:
        for instance in font["fvar"].instances:
            styles = _name_strings(font, instance.subfamilyNameID)
            for style in styles:
                names.add(style)
                for family in families:
                    names.add(f"{family} {style}")
            ps_id = getattr(instance, "postscriptNameID", 0xFFFF)
            for ps_name in _name_strings(font, ps_id):
                names.add(ps_name)
    return {name for name in names if name.strip()}


def _remember(names: list[str], seen: set[str], text: str) -> None:
    if text not in seen:
        seen.add(text)
        names.append(text)


def face_display_names(font) -> list[str]:
    """Family, full, and typographic names, plus variable-font instance styles."""
    found: list[str] = []
    seen: set[str] = set()
    for name_id in _DISPLAY_NAME_IDS:
        for text in _name_strings(font, name_id):
            _remember(found, seen, text)
    if "fvar" in font:
        for instance in font["fvar"].instances:
            for style in _name_strings(font, instance.subfamilyNameID):
                _remember(found, seen, style)
    return found


@dataclass
class FontRead:
    names: set[str]
    display_names: list[str] = field(default_factory=list)
    partial_error: str | None = None


def _open_faces(path: Path):
    """Return (closable, faces) for a single font or a collection.

    .ttc/.otc files start with 'ttcf' and hold more than one face. Reading
    only face 0 drops later faces that the subtitles actually use.
    """
    with path.open("rb") as handle:
        header = handle.read(4)
    if header == b"ttcf":
        collection = TTCollection(str(path), lazy=True)
        return collection, list(collection.fonts)
    font = TTFont(str(path), lazy=True)
    return font, [font]


def collect_font_names(path: Path) -> FontRead:
    """Read every face. Raise if the file yields no names at all."""
    if TTFont is None or TTCollection is None:
        raise RuntimeError("fontTools is not installed")
    opener, faces = _open_faces(path)
    try:
        if not faces:
            raise RuntimeError("no faces in font file")
        names: set[str] = set()
        display: list[str] = []
        seen_display: set[str] = set()
        failures: list[str] = []
        for index, face in enumerate(faces):
            try:
                names.update(face_match_names(face))
                for text in face_display_names(face):
                    _remember(display, seen_display, text)
            except Exception as exc:
                failures.append(f"face {index}: {short_error(exc)}")
        if not names:
            detail = "; ".join(failures) if failures else "no readable font names"
            raise RuntimeError(detail)
        partial = "; ".join(failures) if failures else None
        return FontRead(names=names, display_names=display, partial_error=partial)
    finally:
        close = getattr(opener, "close", None)
        if close is not None:
            close()


def short_error(exc: BaseException) -> str:
    text = str(exc).strip().splitlines()
    message = text[0] if text else exc.__class__.__name__
    if len(message) > 200:
        return message[:197] + "..."
    return message


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_ass_track(track: dict) -> bool:
    if track.get("type") != "subtitles":
        return False
    props = track.get("properties") or {}
    blob = f"{props.get('codec_id') or ''} {track.get('codec') or ''}"
    return "S_TEXT/ASS" in blob or "S_TEXT/SSA" in blob or "SubStationAlpha" in blob


def is_font_attachment(attachment: dict) -> bool:
    mime = str(attachment.get("content_type") or "").lower()
    if any(token in mime for token in _FONT_MIME_TOKENS):
        return True
    suffix = Path(str(attachment.get("file_name") or "")).suffix.lower()
    return suffix in _FONT_EXTENSIONS


def mkv_option_value(value: str) -> str:
    """A value that starts with @ would be read as an mkvmerge options file."""
    if value.startswith("@"):
        return "@" + value
    return value


@dataclass
class FontInfo:
    file_name: str
    attachment_id: int
    order: int
    names: set[str] = field(default_factory=set)
    display_names: list[str] = field(default_factory=list)
    content_hash: str | None = None
    problem: str | None = None
    partial_error: str | None = None


@dataclass
class FontDecision:
    file_name: str
    attachment_id: int
    order: int
    action: str
    reason: str


@dataclass
class FontPlan:
    decisions: list[FontDecision]
    warnings: list[str]
    unmatched: list[str]

    @property
    def keep_count(self) -> int:
        return sum(1 for decision in self.decisions if decision.action == "keep")

    @property
    def remove_count(self) -> int:
        return sum(1 for decision in self.decisions if decision.action == "remove")


def _unique_requested(requested: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in requested:
        text = raw.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        ordered.append(text)
    ordered.sort(key=lambda item: (normalize_font_key(item), item.casefold(), item))
    return ordered


def _match_labels(keys: set[str], requested_by_key: dict[str, list[str]]) -> list[str]:
    labels: list[str] = []
    seen: set[str] = set()
    for key in sorted(keys & requested_by_key.keys()):
        for label in requested_by_key[key]:
            if label not in seen:
                seen.add(label)
                labels.append(label)
    return labels


def _display_font_name(name: str) -> str:
    """Drop one leading ASS vertical-text marker for display."""
    text = name.strip()
    if text.startswith("@") or text.startswith("\uff20"):
        return text[1:].strip()
    return text


def _format_match_reason(labels: list[str]) -> str:
    shown_labels: list[str] = []
    seen: set[str] = set()
    for label in labels:
        display = _display_font_name(label)
        if display and display not in seen:
            seen.add(display)
            shown_labels.append(display)
    shown = ", ".join(f'"{label}"' for label in shown_labels[:4])
    extra = len(shown_labels) - 4
    if extra > 0:
        shown += f" and {extra} more"
    noun = "font" if len(shown_labels) == 1 else "fonts"
    return f"matches requested {noun} {shown}"


def decide_fonts(
    fonts: list[FontInfo],
    requested: list[str],
    keep_unused: bool = False,
    unused_reason: str = "not used by any subtitle",
) -> FontPlan:
    """Choose keep or remove for each font.

    A font is kept when any face matches a requested name, when its file name
    matches, or when its contents could not be read. Byte-identical fonts are
    collapsed to the earliest attachment. Files whose names differ only by
    case but whose bytes differ are both kept and reported.
    """
    unique_requested = _unique_requested(requested)
    requested_by_key: dict[str, list[str]] = {}
    for label in unique_requested:
        key = normalize_font_key(label)
        if not key:
            continue
        requested_by_key.setdefault(key, [])
        if label not in requested_by_key[key]:
            requested_by_key[key].append(label)

    font_keys: dict[int, set[str]] = {}
    for font in fonts:
        keys: set[str] = set()
        candidates = set(font.names)
        # The file name is only a hint after the font itself was readable.
        if not font.problem:
            stem = Path(font.file_name).stem
            if stem:
                candidates.add(stem)
        for name in candidates:
            key = normalize_font_key(name)
            if key:
                keys.add(key)
        font_keys[font.order] = keys

    actions: dict[int, tuple[str, str]] = {}
    warnings: list[str] = []
    for font in fonts:
        labels = _match_labels(font_keys[font.order], requested_by_key)
        # An unreadable file is kept even when its name looks like a match.
        # The bytes stay in the MKV and the warning says why.
        if font.problem:
            actions[font.order] = (
                "keep",
                f"WARNING: could not read font ({font.problem}); keeping it",
            )
        elif labels:
            actions[font.order] = ("keep", _format_match_reason(labels))
            if font.partial_error:
                warnings.append(
                    f'"{font.file_name}" matched a subtitle font, but face '
                    f"reading was incomplete ({font.partial_error})"
                )
        elif font.partial_error:
            actions[font.order] = (
                "keep",
                "WARNING: could not read every face "
                f"({font.partial_error}); keeping it",
            )
        elif keep_unused:
            actions[font.order] = ("keep", unused_reason)
        else:
            actions[font.order] = ("remove", unused_reason)

    by_filename: dict[str, list[FontInfo]] = {}
    for font in fonts:
        by_filename.setdefault(font.file_name.casefold(), []).append(font)
    for group in by_filename.values():
        if len(group) < 2:
            continue
        hashes = {font.content_hash for font in group if font.content_hash}
        if len(hashes) > 1:
            quoted = " and ".join(f'"{font.file_name}"' for font in group)
            warnings.append(
                f"{quoted} differ only by case but their contents differ; "
                "not treating them as duplicates"
            )

    by_hash: dict[str, list[FontInfo]] = {}
    for font in fonts:
        action, _reason = actions[font.order]
        if action == "keep" and font.content_hash:
            by_hash.setdefault(font.content_hash, []).append(font)
    for group in by_hash.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda font: font.order)
        primary = group[0]
        for duplicate in group[1:]:
            actions[duplicate.order] = (
                "remove",
                f'duplicate of "{primary.file_name}" (identical content)',
            )

    covered: set[str] = set()
    for font in fonts:
        covered.update(font_keys[font.order] & requested_by_key.keys())
    unmatched = [
        label
        for label in unique_requested
        if normalize_font_key(label) and normalize_font_key(label) not in covered
    ]

    decisions = [
        FontDecision(
            file_name=font.file_name,
            attachment_id=font.attachment_id,
            order=font.order,
            action=actions[font.order][0],
            reason=actions[font.order][1],
        )
        for font in fonts
    ]
    return FontPlan(decisions=decisions, warnings=warnings, unmatched=unmatched)


def run_tool(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def tool_failed(result: subprocess.CompletedProcess) -> bool:
    """MKVToolNix exits 0 on success and 1 on warnings (output is fine).

    Anything else failed: 2 is an error, and a negative code means the tool
    was killed by a signal (out of memory, a closed output pipe, ...).
    """
    return result.returncode not in (0, 1)


def tool_error(result: subprocess.CompletedProcess[str], default: str) -> str:
    """The last message line of an MKVToolNix run.

    MKVToolNix prints its errors to stdout, not stderr, so both are read.
    """
    lines = [
        line.strip()
        for line in re.split(r"[\r\n]+", f"{result.stdout or ''}\n{result.stderr or ''}")
        if line.strip()
    ]
    return lines[-1] if lines else default


def load_mkv_info(mkv_path: Path) -> dict:
    result = run_tool(["mkvmerge", "-J", str(mkv_path)])
    if tool_failed(result) or not result.stdout.strip():
        raise RuntimeError(tool_error(result, "mkvmerge -J failed"))
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"could not parse mkvmerge JSON ({exc})") from exc
    # mkvmerge -J exits 0 for a file it does not recognize at all.
    errors = [str(item) for item in info.get("errors") or []]
    container = info.get("container") or {}
    if errors:
        raise RuntimeError("; ".join(errors))
    if not container.get("recognized", True) or not container.get("supported", True):
        raise RuntimeError("mkvmerge does not recognize this file as a supported container")
    return info


def container_title(info: dict) -> str:
    props = (info.get("container") or {}).get("properties") or {}
    title = props.get("title")
    return title if isinstance(title, str) else ""


def track_name(track: dict) -> str:
    name = (track.get("properties") or {}).get("track_name")
    return name if isinstance(name, str) else ""


def track_label(track: dict) -> str:
    props = track.get("properties") or {}
    label = f"Track {track.get('id')}"
    name = props.get("track_name") or ""
    if name:
        label += f" – {name}"
    return label + f" [{props.get('language') or 'und'}]"


def extract_attachment(mkv_path: Path, attachment_id: int, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    result = run_tool(
        ["mkvextract", "attachments", str(mkv_path), f"{attachment_id}:{dest}"]
    )
    if tool_failed(result) or not dest.is_file():
        raise RuntimeError(tool_error(result, "mkvextract failed"))


def extract_fonts(mkv_path: Path, attachments: list[dict], work: Path) -> dict[int, Path | str]:
    """Extract font attachments. Returns attachment ID -> file, or -> error text.

    One mkvextract call handles all of them. If that call fails (including an
    OS command-line length error with many fonts), each attachment is retried
    on its own, so one bad attachment only affects itself.
    """
    dests = {int(item["id"]): work / f"att_{item['id']}" for item in attachments}
    if not dests:
        return {}
    work.mkdir(parents=True, exist_ok=True)
    try:
        result: subprocess.CompletedProcess[str] | None = run_tool(
            ["mkvextract", "attachments", str(mkv_path)]
            + [f"{attachment_id}:{dest}" for attachment_id, dest in dests.items()]
        )
    except OSError:
        result = None
    if result is not None and not tool_failed(result) and all(dest.is_file() for dest in dests.values()):
        return dict(dests)
    extracted: dict[int, Path | str] = {}
    for attachment_id, dest in dests.items():
        try:
            extract_attachment(mkv_path, attachment_id, dest)
            extracted[attachment_id] = dest
        except RuntimeError as exc:
            extracted[attachment_id] = short_error(exc)
    return extracted


def inspect_font(attachment: dict, order: int, dest: Path) -> FontInfo:
    info = FontInfo(
        file_name=str(attachment.get("file_name") or dest.name),
        attachment_id=int(attachment["id"]),
        order=order,
    )
    try:
        info.content_hash = file_sha256(dest)
    except OSError as exc:
        info.problem = short_error(exc)
        return info
    try:
        read = collect_font_names(dest)
    except Exception as exc:
        info.problem = short_error(exc)
        return info
    info.names = read.names
    info.display_names = read.display_names
    info.partial_error = read.partial_error
    return info


def print_plan(
    track_report: list[tuple[str, int | None]],
    requested: list[str],
    other_count: int,
    plan: FontPlan,
    note: str | None = None,
    internal_names: dict[int, list[str]] | None = None,
) -> None:
    """Print the report. internal_names (attachment ID -> names) is for --verbose."""
    print(f"  ASS/SSA tracks: {len(track_report)}")
    for label, count in track_report:
        print(f"    {label}" + ("" if count is None else f": {count} font(s) referenced"))
    print(f"  Font attachments: {len(plan.decisions)}")
    if other_count:
        print(f"  Preserving {other_count} non-font attachment(s).")
    labels = _unique_requested(requested)
    if labels:
        print(f"  Requested fonts ({len(labels)}): {', '.join(labels)}")
    else:
        print("  Requested fonts: none")
    if note:
        print(f"  WARNING: {note}")
    for decision in plan.decisions:
        label = "KEEP  " if decision.action == "keep" else "REMOVE"
        print(f"  {label} {decision.attachment_id} {decision.file_name} - {decision.reason}")
        if internal_names is not None:
            for name in sorted(internal_names.get(decision.attachment_id, []), key=str.casefold):
                print(f"           internal name: {name}")
    for warning in plan.warnings:
        print(f"  WARNING: {warning}")
    if plan.unmatched:
        print("  Requested fonts with no matching attachment:")
        for name in plan.unmatched:
            print(f"    - {name}")
    else:
        print("  Requested fonts with no matching attachment: none")
    print(f"  Fonts: keep {plan.keep_count}, remove {plan.remove_count}")


class _Tee:
    """Mirror writes to the console and a per-file log at the same time."""

    def __init__(self, console: TextIO, log: TextIO) -> None:
        self.console = console
        self.log = log
        self.console_broken = False

    @property
    def encoding(self) -> str:
        return getattr(self.console, "encoding", "utf-8")

    @property
    def errors(self) -> str | None:
        return getattr(self.console, "errors", "replace")

    def write(self, data: str) -> int:
        self.write_log(data)
        self.write_console(data)
        return len(data)

    def write_log(self, data: str) -> None:
        try:
            self.log.write(data)
        except OSError:
            pass

    def write_console(self, data: str) -> None:
        if self.console_broken:
            return
        try:
            self.console.write(data)
        except BrokenPipeError:
            self.console_broken = True
            raise

    def flush_console(self) -> None:
        if self.console_broken:
            return
        try:
            self.console.flush()
        except BrokenPipeError:
            self.console_broken = True
            raise

    def flush(self) -> None:
        try:
            self.log.flush()
        except OSError:
            pass
        self.flush_console()

    def isatty(self) -> bool:
        return self.console.isatty()


def _clean_mkvmerge_line(raw_line: str) -> str | None:
    """Drop overwritten carriage-return progress ticks from an mkvmerge line."""
    text = raw_line.rstrip("\r")
    if "\r" in text:
        parts = [part.strip() for part in text.split("\r") if part.strip()]
        if not parts:
            return None
        text = parts[-1]
    else:
        text = text.strip()
    if not text or _PROGRESS_LINE.match(text):
        return None
    return text


def _extract_mkvmerge_log_lines(pending: str, final: bool = False) -> tuple[list[str], str]:
    """Split streamed mkvmerge output into clean log lines."""
    lines: list[str] = []
    while "\n" in pending:
        raw_line, pending = pending.split("\n", 1)
        line = _clean_mkvmerge_line(raw_line)
        if line:
            lines.append(line)
    if final and pending:
        line = _clean_mkvmerge_line(pending)
        if line:
            lines.append(line)
        pending = ""
    return lines, pending


def choose_output_path(
    mkv_path: Path,
    subdir: str,
    suffix: str,
    used_paths: set[Path],
) -> Path:
    """Return a per-file output path under <subdir>/ next to mkv_path.

    Uses <stem><suffix> by default. If another file in the same run already
    claimed that path (for example movie.mkv and movie.MKV on Linux), falls
    back to <name><suffix> so neither file overwrites the other.
    """
    out_dir = mkv_path.parent / subdir
    for candidate in (out_dir / f"{mkv_path.stem}{suffix}", out_dir / f"{mkv_path.name}{suffix}"):
        resolved = candidate.resolve()
        if resolved not in used_paths:
            used_paths.add(resolved)
            return candidate
    index = 2
    while True:
        candidate = out_dir / f"{mkv_path.name}.{index}{suffix}"
        resolved = candidate.resolve()
        if resolved not in used_paths:
            used_paths.add(resolved)
            return candidate
        index += 1


def choose_log_path(mkv_path: Path, used_logs: set[Path]) -> Path:
    """Return the per-file log path under logs/ next to mkv_path."""
    return choose_output_path(mkv_path, LOGS_DIR, ".log", used_logs)


def choose_scan_result_path(mkv_path: Path, used_results: set[Path]) -> Path:
    """Return the per-file scan report path under scan_results/ next to mkv_path."""
    return choose_output_path(mkv_path, SCAN_RESULTS_DIR, ".txt", used_results)


def remux(
    mkv_path: Path,
    out_path: Path,
    info: dict,
    kept_attachment_ids: list[int],
) -> None:
    """Rebuild the MKV, copying only the kept attachments.

    Attachments are selected by ID straight from the source file, so their
    names, MIME types, descriptions, and UIDs stay as they were. Title and
    track names are passed through explicitly, including blanks, so an empty
    title is not replaced by the output file name and blank track names stay
    blank. Chapters, defaults, and the other tracks are copied with the
    source file.
    """
    command = [
        "mkvmerge",
        "-o",
        str(out_path),
        "--title",
        mkv_option_value(container_title(info)),
    ]
    for track in info.get("tracks") or []:
        command.extend(
            ["--track-name", f"{track['id']}:{mkv_option_value(track_name(track))}"]
        )
    if kept_attachment_ids:
        command.extend(["--attachments", ",".join(map(str, sorted(kept_attachment_ids)))])
    else:
        command.append("--no-attachments")
    command.append(str(mkv_path))

    tee = sys.stdout if isinstance(sys.stdout, _Tee) else None
    if tee is not None:
        tee.write_log(f"  mkvmerge: {shlex.join(command)}\n")

    def emit_console(chunk: str) -> None:
        if tee is not None:
            tee.write_console(chunk)
            tee.flush_console()
        else:
            sys.stdout.write(chunk)
            sys.stdout.flush()

    def emit_log_lines(lines: list[str]) -> None:
        if tee is not None:
            for line in lines:
                tee.write_log(f"  [mkvmerge] {line}\n")

    # Only a leftover from an interrupted run can be here: the caller has
    # checked that this file was not finished before (no backup in original/).
    out_path.unlink(missing_ok=True)
    proc = None
    try:
        # Stream live to the console (keeping progress updates) while recording
        # clean non-progress lines to the per-file log.
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        assert proc.stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        pending = ""
        last_char = "\n"
        while True:
            raw = proc.stdout.read(4096)
            if not raw:
                break
            chunk = decoder.decode(raw, final=False)
            if chunk:
                emit_console(chunk)
                last_char = chunk[-1]
                lines, pending = _extract_mkvmerge_log_lines(pending + chunk)
                emit_log_lines(lines)
        tail = decoder.decode(b"", final=True)
        if tail:
            emit_console(tail)
            last_char = tail[-1]
            pending += tail
        if last_char != "\n":
            emit_console("\n")
        lines, _ = _extract_mkvmerge_log_lines(pending, final=True)
        emit_log_lines(lines)
        proc.stdout.close()
        returncode = proc.wait()
    except BaseException:
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait()
                    except OSError:
                        pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        # Ctrl+C or closed pipe: never leave a half-written file in finished/.
        out_path.unlink(missing_ok=True)
        raise
    result = subprocess.CompletedProcess(command, returncode)
    if tool_failed(result) or not out_path.is_file():
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"mkvmerge failed (exit {returncode})")
    if returncode == 1:
        print("  mkvmerge finished with warnings (see above); the output file is complete.")


def move_to_failed(mkv_path: Path) -> Path:
    """Move a file that could not be processed into failed/, created only now.

    A re-run then skips it, and it is easy to tell apart from files that were
    not processed yet. Returns the new location, or the old one if the file
    could not be moved.
    """
    target = mkv_path.parent / FAILED_DIR / mkv_path.name
    if target.exists():
        print(f"  {FAILED_DIR}/{target.name} already exists; the file was left where it is.")
        return mkv_path
    try:
        target.parent.mkdir(exist_ok=True)
        shutil.move(str(mkv_path), str(target))
    except OSError as exc:
        print(f"  Could not move the file to {FAILED_DIR}/ ({short_error(exc)}); it was left where it is.")
        return mkv_path
    print(f"  Moved the file to {FAILED_DIR}/")
    return target


def process_mkv(
    mkv_path: Path,
    work: Path,
    dry_run: bool,
    verbose: bool,
    output_label: tuple[str, str] | None = None,
    scan: bool = False,
) -> bool:
    if output_label is None:
        print(f"\n{'Scanning' if dry_run else 'Processing'}: {mkv_path.name}")
    else:
        field_name, field_value = output_label
        print(f"{'Scanning' if dry_run else 'Processing'}: {mkv_path.name}")
        print(f"  {field_name}: {field_value}")
    try:
        work.mkdir(parents=True, exist_ok=True)
        return _process_mkv(mkv_path, work, dry_run, verbose, scan=scan)
    except BrokenPipeError:
        # The output went away (e.g. "| less" was closed). That is not a
        # problem with this file, so stop the run instead of marking it failed.
        raise
    except Exception as exc:
        print(f"  Error: {short_error(exc)}")
        return False
    finally:
        shutil.rmtree(work, ignore_errors=True)


def scan_with_results(
    mkv_path: Path,
    work: Path,
    used_results: set[Path],
) -> bool:
    """Scan one MKV with --scan and save its report to scan_results/<stem>.txt."""
    result_path = choose_scan_result_path(mkv_path, used_results)
    console_out, console_err = sys.stdout, sys.stderr
    started = datetime.now()

    try:
        result_path.parent.mkdir(exist_ok=True)
        result_handle = result_path.open("w", encoding="utf-8", errors="replace", buffering=1)
    except OSError as exc:
        print(f"\nWarning: could not save scan results to {result_path} ({short_error(exc)}); printing to console only.")
        return process_mkv(mkv_path, work, dry_run=True, verbose=True)

    status = "ok"
    ok = False
    try:
        with result_handle as result_file:
            result_file.write(f"SCAN RESULTS FOR: {mkv_path.name}\n")
            result_file.write(f"Scanned at: {started.strftime('%Y-%m-%d %H:%M:%S')}\n")
            result_file.write(f"Input file: {mkv_path.resolve()}\n")
            result_file.write("-" * 80 + "\n")

            tee_out = _Tee(console_out, result_file)
            tee_err = _Tee(console_err, result_file)
            sys.stdout = tee_out
            sys.stderr = tee_err
            try:
                tee_out.write_console("\n")
                ok = process_mkv(
                    mkv_path,
                    work,
                    dry_run=True,
                    verbose=True,
                    output_label=("Results", f"{SCAN_RESULTS_DIR}/{result_path.name}"),
                    scan=True,
                )
                if not ok:
                    status = "failed"
            except KeyboardInterrupt:
                if status == "ok":
                    status = "interrupted"
                tee_out.write_log("Interrupted by user.\n")
                raise
            except BrokenPipeError:
                if status == "ok":
                    status = "interrupted"
                tee_out.write_log("Stopped early: output pipe closed.\n")
                raise
            finally:
                runtime = str(datetime.now() - started).split(".")[0]
                tee_out.write_log("-" * 80 + "\n")
                tee_out.write_log(
                    f"FINISHED SCAN FOR: {mkv_path.name} (status: {status}, runtime: {runtime})\n"
                )
                try:
                    result_file.flush()
                except OSError:
                    pass
                sys.stdout = console_out
                sys.stderr = console_err
    except OSError as exc:
        if isinstance(exc, BrokenPipeError):
            raise
        sys.stdout = console_out
        sys.stderr = console_err
        print(f"  Warning: could not finish writing scan results to {result_path} ({short_error(exc)})")
        return ok

    return ok


def process_with_log(
    mkv_path: Path,
    work: Path,
    verbose: bool,
    used_logs: set[Path],
) -> Path | None:
    """Process one MKV while writing a per-file log into logs/.

    Returns None on success, or the failed file's path (after move_to_failed)
    when processing failed.
    """
    log_path = choose_log_path(mkv_path, used_logs)
    console_out, console_err = sys.stdout, sys.stderr
    started = datetime.now()

    try:
        log_path.parent.mkdir(exist_ok=True)
        log_handle = log_path.open("w", encoding="utf-8", errors="replace", buffering=1)
    except OSError as exc:
        print(f"\nProcessing: {mkv_path.name}")
        print(f"  Error: could not open log file {log_path} ({short_error(exc)})")
        return move_to_failed(mkv_path)

    status = "ok"
    failed_path: Path | None = None
    try:
        with log_handle as log_file:
            log_file.write(f"STARTING LOG FOR: {mkv_path.name}\n")
            log_file.write(f"Processing started at: {started.strftime('%Y-%m-%d %H:%M:%S')}\n")
            log_file.write(f"Input file: {mkv_path.resolve()}\n")
            log_file.write("-" * 80 + "\n")

            tee_out = _Tee(console_out, log_file)
            tee_err = _Tee(console_err, log_file)
            sys.stdout = tee_out
            sys.stderr = tee_err
            try:
                tee_out.write_console("\n")
                ok = process_mkv(
                    mkv_path,
                    work,
                    dry_run=False,
                    verbose=verbose,
                    output_label=("Log", f"{LOGS_DIR}/{log_path.name}"),
                )
                if not ok:
                    status = "failed"
                    failed_path = move_to_failed(mkv_path)
            except KeyboardInterrupt:
                if status == "ok":
                    status = "interrupted"
                tee_out.write_log("Interrupted by user. File left in place.\n")
                raise
            except BrokenPipeError:
                if status == "ok":
                    status = "interrupted"
                tee_out.write_log("Stopped early: output pipe closed.\n")
                raise
            finally:
                runtime = str(datetime.now() - started).split(".")[0]
                tee_out.write_log("-" * 80 + "\n")
                tee_out.write_log(
                    f"FINISHED LOG FOR: {mkv_path.name} (status: {status}, runtime: {runtime})\n"
                )
                try:
                    log_file.flush()
                except OSError:
                    pass
                sys.stdout = console_out
                sys.stderr = console_err
    except OSError as exc:
        if isinstance(exc, BrokenPipeError):
            raise
        sys.stdout = console_out
        sys.stderr = console_err
        print(f"\nProcessing: {mkv_path.name}")
        print(f"  Error: could not write log file {log_path} ({short_error(exc)})")
        if failed_path is None and status == "ok" and mkv_path.exists():
            return move_to_failed(mkv_path)
        return failed_path

    return failed_path


def _process_mkv(
    mkv_path: Path,
    work: Path,
    dry_run: bool,
    verbose: bool,
    scan: bool = False,
) -> bool:
    info = load_mkv_info(mkv_path)
    tracks = info.get("tracks") or []
    attachments = info.get("attachments") or []
    ass_tracks = [track for track in tracks if is_ass_track(track)]
    font_attachments = [item for item in attachments if is_font_attachment(item)]
    font_identities = {id(item) for item in font_attachments}
    other_attachments = [item for item in attachments if id(item) not in font_identities]

    subtitle_error = None
    requested: list[str] = []
    track_report: list[tuple[str, int | None]] = [(track_label(t), None) for t in ass_tracks]
    if ass_tracks:
        extract_cmd = ["mkvextract", "tracks", str(mkv_path)]
        ass_paths: list[Path] = []
        for track in ass_tracks:
            dest = work / f"track_{track['id']}.ass"
            extract_cmd.append(f"{track['id']}:{dest}")
            ass_paths.append(dest)
        result = run_tool(extract_cmd)
        if tool_failed(result) or any(not path.is_file() for path in ass_paths):
            subtitle_error = tool_error(result, "could not extract subtitles")
        else:
            counts: list[tuple[str, int | None]] = []
            for track, ass_path in zip(ass_tracks, ass_paths):
                try:
                    found = read_ass_font_names(ass_path)
                except OSError as exc:
                    subtitle_error = short_error(exc)
                    requested = []
                    break
                requested.extend(sorted(found))
                counts.append((track_label(track), len(found)))
            else:
                track_report = counts

    fonts: list[FontInfo] = []
    extracted = extract_fonts(mkv_path, font_attachments, work)
    for order, attachment in enumerate(font_attachments):
        dest = extracted[int(attachment["id"])]
        if isinstance(dest, str):
            fonts.append(
                FontInfo(
                    file_name=str(attachment.get("file_name") or f"attachment {attachment['id']}"),
                    attachment_id=int(attachment["id"]),
                    order=order,
                    problem=dest,
                )
            )
            continue
        fonts.append(inspect_font(attachment, order, dest))

    keep_unused = subtitle_error is not None
    unused_reason = (
        f"WARNING: subtitles could not be read ({subtitle_error}); keeping it"
        if subtitle_error
        else "not used by any subtitle"
    )
    plan = decide_fonts(
        fonts,
        [] if subtitle_error else requested,
        keep_unused=keep_unused,
        unused_reason=unused_reason,
    )
    note = None
    if subtitle_error:
        note = f"subtitles could not be read ({subtitle_error}); keeping every font"
    elif not ass_tracks and fonts:
        note = "no ASS/SSA subtitle tracks; font attachments are unused"
    print_plan(
        track_report,
        [] if subtitle_error else requested,
        len(other_attachments),
        plan,
        note,
        {font.attachment_id: font.display_names for font in fonts} if verbose else None,
    )

    if dry_run:
        if scan:
            print("  Scan only: MKV was not modified or moved.")
        else:
            print("  Dry run: no files were written or moved.")
        return True

    original_dir = mkv_path.parent / ORIGINAL_DIR
    finished_dir = mkv_path.parent / FINISHED_DIR
    backup_path = original_dir / mkv_path.name
    out_path = finished_dir / mkv_path.name
    # A backup with this name means a file with this name was already
    # processed. Never overwrite it.
    if backup_path.exists():
        raise RuntimeError(
            f"{ORIGINAL_DIR}/{mkv_path.name} already exists; refusing to overwrite the backup"
        )
    original_dir.mkdir(exist_ok=True)
    finished_dir.mkdir(exist_ok=True)

    # Always remux, even when no font is removed: finished/ then holds the
    # whole batch, and a remux also refreshes the track statistics tags.
    # Non-font attachments are not in the decision list, so they stay.
    kept_ids = [
        decision.attachment_id for decision in plan.decisions if decision.action == "keep"
    ] + [int(attachment["id"]) for attachment in other_attachments]
    print(f"  Remuxing to {FINISHED_DIR}/{out_path.name}")
    remux(mkv_path, out_path, info, kept_ids)
    shutil.move(str(mkv_path), str(backup_path))
    print(f"  Moved the original to {ORIGINAL_DIR}/")
    return True


def collect_mkv_files(paths: list[Path]) -> tuple[list[Path], list[Path]]:
    """Return (MKV files to process, paths that do not exist)."""
    files: list[Path] = []
    not_found: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(
                sorted(
                    (item for item in path.iterdir()
                     if item.is_file() and item.suffix.lower() == ".mkv"),
                    key=lambda item: item.name.casefold(),
                )
            )
        elif path.is_file():
            if path.suffix.lower() != ".mkv":
                print(f"Warning: {path.name} does not have an .mkv extension; processing it anyway.")
            files.append(path)
        else:
            not_found.append(path)

    unique: list[Path] = []
    seen: set[Path] = set()
    for path in files:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(path)
    return unique, not_found


def check_tools(report_only: bool = False) -> int:
    """Verify MKVToolNix tools and fonttools are installed.

    With report_only=True (--check), prints an OK/MISSING line for every
    dependency and returns 0 when all are available or 1 otherwise.
    """
    missing_tools = [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]
    has_fonttools = TTFont is not None and TTCollection is not None

    if not report_only:
        failed = False
        if not has_fonttools:
            print("Error: 'fonttools' is required to read font names.")
            print("Install it with: pip install fonttools")
            print("On Arch Linux: sudo pacman -S python-fonttools")
            failed = True
        if missing_tools:
            print("Error: missing required tool(s): " + ", ".join(missing_tools))
            failed = True
        return 1 if failed else 0

    print("Tool check (no files processed)")
    for tool in REQUIRED_TOOLS:
        state = "OK" if tool not in missing_tools else "MISSING"
        print(f"  {state:7} {tool}")
    if missing_tools:
        print("          Install MKVToolNix (Arch: sudo pacman -S mkvtoolnix-cli; Debian/Ubuntu: sudo apt install mkvtoolnix)")
    if has_fonttools:
        print("  OK      fonttools (Python package)")
    else:
        print("  MISSING fonttools (Python package)")
        print("          Arch: sudo pacman -S python-fonttools")
        print("          Else: pip install fonttools")

    missing_all = list(missing_tools)
    if not has_fonttools:
        missing_all.append("fonttools")
    if missing_all:
        print(f"Missing required dependencies: {', '.join(missing_all)}")
        return 1
    print("All required tools are available.")
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            # Line buffering keeps this output in order with mkvmerge's when
            # piped to a log; "replace" avoids crashes on non-UTF-8 consoles.
            sys.stdout.reconfigure(line_buffering=True, errors="replace")
        except (OSError, ValueError):
            pass
    args = parse_args(argv)
    if args.check:
        return check_tools(report_only=True)
    if check_tools(report_only=False) != 0:
        return 1

    mkv_files, not_found = collect_mkv_files(args.paths)
    for path in not_found:
        print(f"Error: not found: {path}")
    if not mkv_files:
        print("No MKV files found.")
        return 1 if not_found else 0

    failed: list[Path] = []
    used_outputs: set[Path] = set()
    # Scratch files go to the system temp folder and are removed even after
    # an error or Ctrl+C.
    with tempfile.TemporaryDirectory(prefix="subtitle_fonts_") as temp_dir:
        for job_index, mkv_path in enumerate(mkv_files):
            work = Path(temp_dir) / f"job_{job_index}"
            if args.scan:
                if not scan_with_results(mkv_path, work, used_outputs):
                    failed.append(mkv_path)
            elif args.dry_run:
                if not process_mkv(mkv_path, work, dry_run=True, verbose=args.verbose):
                    failed.append(mkv_path)
            else:
                failed_path = process_with_log(mkv_path, work, args.verbose, used_outputs)
                if failed_path is not None:
                    failed.append(failed_path)

    done = len(mkv_files) - len(failed)
    print(f"\n{'Scanned' if args.dry_run else 'Processed'} {done} of {len(mkv_files)} file(s).")
    if failed:
        print("Failed:")
        for path in failed:
            print(f"  {path}")
        return 1
    if not_found:
        return 1
    print("All tasks completed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted. Files not processed yet are still in place; run again to continue.")
        sys.exit(130)
    except BrokenPipeError:
        # Output closed early: stop quietly. Point stdout at devnull so the
        # final flush at exit does not raise again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)
