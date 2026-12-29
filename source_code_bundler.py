#!/usr/bin/env python3
"""
Source Code Bundler

A utility for merging multiple source code files into a single file and
splitting them back into individual files. Supports multiple programming
languages with appropriate comment syntax for headers.

Author: Gino Bogo
License: MIT
Version: 2.0
"""

from __future__ import annotations

import argparse
import codecs
import contextlib
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from queue import Empty, Queue
from typing import Any, TypedDict, cast

try:
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import filedialog, ttk
except ImportError:  # pragma: no cover
    tk = None
    tkfont = None
    filedialog = None
    ttk = None

# ==============================================================================
# Constants

# fmt: off
CONFIG_FILE        = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "source_code_bundler.json"
)
GUI_CHECKED_CHAR   = "✓"
GUI_UNCHECKED_CHAR = "☐"
FILE_ENCODINGS     = ["utf-8", "cp1252", "latin-1"]
BUTTON_WIDTH       = 10
FIELD_LABEL_WIDTH  = 14
VERSION            = "2.0"

COLORS = {
    "canvas": "#F4F6FA",
    "surface": "#FFFFFF",
    "surface_alt": "#F8FAFC",
    "border": "#D8DEE9",
    "text": "#0F172A",
    "text_muted": "#64748B",
    "primary": "#2563EB",
    "primary_hover": "#1D4ED8",
    "primary_active": "#1E40AF",
    "success": "#15803D",
    "warning": "#B45309",
    "danger": "#DC2626",
    "disabled": "#94A3B8",
}

DEFAULT_EXTENSIONS = [
    ".py",
    ".rs",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".css",
    ".toml"]

COMMENT_SYNTAX = {
    ".py": "#",
    ".rs": "//",
    ".c": "//",
    ".h": "//",
    ".cpp": "//",
    ".hpp": "//",
    ".css": "/*",
    ".toml": "#",
}

SEPARATOR_MARKER = "[[ SCB ]]"
CONTENT_ESCAPE_MARKER = "[[ SCB-ESCAPE ]]"
CONTENT_ESCAPE_PREFIX = f"{CONTENT_ESCAPE_MARKER} "

# Index Constants
START_FILE_INDEX  = f"{SEPARATOR_MARKER} FILE INDEX START"
END_FILE_INDEX    = f"{SEPARATOR_MARKER} FILE INDEX END"

# Merge Constants
START_FILE_MERGE  = f"{SEPARATOR_MARKER} START FILE:"
END_FILE_MERGE    = f"{SEPARATOR_MARKER} END FILE:"
START_ERROR_MERGE = f"{SEPARATOR_MARKER} START ERROR:"
ERROR_MSG_MERGE   = f"{SEPARATOR_MARKER} ERROR:"
END_ERROR_MERGE   = f"{SEPARATOR_MARKER} END ERROR:"

BUNDLE_HEADER_LINES = [
    "=" * 78,
    "SOURCE CODE BUNDLER — AGENT READ ME",
    "=" * 78,
    "format: source_code_bundle",
    f"version: {VERSION}",
    "",
    "RULES:",
    "1. Never edit, remove, or reformat [[ SCB ]] marker lines.",
    "2. Preserve file order, indentation, whitespace, and line endings exactly.",
    "3. Do not format or lint the bundle; text is normalized to UTF-8 (original encoding/BOM not retained).",
    "4. Keep [[ SCB-ESCAPE ]] prefixes intact; they encode literal content.",
    "5. PATCH MODE: use exact relative paths, verified line numbers, and real context; never guess hunk offsets (`--strip` default 0).",
    "",
    "STRUCTURE:",
    "1. METADATA (this header)",
    "2. FILE INDEX (path | KB | lines, or [Error reading file])",
    "3. FILE BLOCKS (source between START/END markers; error blocks use ERROR markers)",
    "",
    "MARKERS:",
    f"- Start: {START_FILE_MERGE} <path>",
    f"- End:   {END_FILE_MERGE} <path>",
    f"- Error: {START_ERROR_MERGE} <path> ... {END_ERROR_MERGE} <path>",
    "",
    "READING:",
    "- Each START/END pair is one verbatim file; the marker path is its relative path.",
    "- Return edits only inside FILE BLOCKS. Keep markers, metadata, and the index intact.",
    "- Restore with: python source_code_bundler.py --split <bundle> <output_dir>",
    "=" * 78,
]

# Split Regex Patterns
def _create_split_pattern(marker):
    """Creates a regex pattern for splitting content based on a marker.

    Args:
        marker: The marker string to look for.

    Returns:
        re.Pattern: Compiled regex pattern.
    """
    return re.compile(r"^(\S+)\s+" + re.escape(marker) + r"\s+(.+?)(?:\s*\*/)?$")

START_FILE_SPLIT  = _create_split_pattern(START_FILE_MERGE)
END_FILE_SPLIT    = _create_split_pattern(END_FILE_MERGE)
START_ERROR_SPLIT = _create_split_pattern(START_ERROR_MERGE)
ERROR_MSG_SPLIT   = _create_split_pattern(ERROR_MSG_MERGE)
END_ERROR_SPLIT   = _create_split_pattern(END_ERROR_MERGE)
# fmt: on

_CONTENT_SPLIT_PATTERNS = (
    START_FILE_SPLIT,
    END_FILE_SPLIT,
    START_ERROR_SPLIT,
    ERROR_MSG_SPLIT,
    END_ERROR_SPLIT,
)


class FilterRule(TypedDict):
    """A file/directory exclusion rule."""

    rule: str
    active: bool


class OperationCancelled(Exception):
    """Raised to stop an ongoing operation."""


@dataclass
class OperationResult:
    """Summary returned by bundler operations."""

    mode: str
    output_path: str
    files_processed: int = 0
    token_estimate: int | None = None


@dataclass
class _BundleEntry:
    path: Path
    display_path: str


@dataclass
class _PreparedEntry:
    entry: _BundleEntry
    size_str: str | None
    lines: int
    content: str | None
    error: Exception | None


def _warn(message: str, warning_callback: WarningCallback | None = None) -> None:
    """Reports a warning to a callback or stdout."""
    if warning_callback is not None:
        warning_callback(message)
    else:
        print(message)


def _needs_marker_escape(line: str) -> bool:
    """Checks if a content line could be mistaken for a bundle marker."""
    stripped = line.strip()
    if stripped.startswith(CONTENT_ESCAPE_MARKER):
        return True
    return any(pattern.match(stripped) for pattern in _CONTENT_SPLIT_PATTERNS)


def _escape_content(content: str) -> str:
    """Escapes content lines that would otherwise be parsed as markers."""
    if SEPARATOR_MARKER not in content and CONTENT_ESCAPE_MARKER not in content:
        return content
    return "".join(
        f"{CONTENT_ESCAPE_PREFIX}{line}" if _needs_marker_escape(line) else line
        for line in content.splitlines(keepends=True)
    )


def _relative_display_paths(files: list[Path]) -> list[str]:
    """Builds POSIX relative display paths from a common parent directory."""
    if not files:
        return []
    try:
        common_base = os.path.commonpath([str(fp.parent) for fp in files])
        return [Path(os.path.relpath(str(fp), common_base)).as_posix() for fp in files]
    except ValueError:
        used: set[str] = set()
        display_paths = []
        for fp in files:
            candidate = fp.name
            counter = 1
            while candidate.lower() in used:
                counter += 1
                candidate = f"{fp.stem}_{counter}{fp.suffix}"
            used.add(candidate.lower())
            display_paths.append(candidate)
        return display_paths


def _normalize_extensions(extensions: list[str] | None) -> list[str] | None:
    """Normalizes extension values (lowercase, leading dot, deduped).

    Returns None when no extension filter is requested.
    """
    if extensions is None:
        return None
    seen: set[str] = set()
    normalized: list[str] = []
    for ext in extensions:
        value = str(ext).strip().lower()
        if not value:
            continue
        if not value.startswith("."):
            value = f".{value}"
        if value in seen:
            continue
        seen.add(value)
        normalized.append(value)
    return normalized


def _dedupe_filter_rules(rules: list[dict[str, Any]]) -> list[FilterRule]:
    """Returns normalized filter rules with duplicates removed."""
    seen: set[str] = set()
    result: list[FilterRule] = []
    for rule in rules:
        normalized = str(rule.get("rule", "")).strip()
        key = normalized.lower()
        if not normalized or key in seen:
            continue
        seen.add(key)
        result.append({"rule": normalized, "active": bool(rule.get("active", True))})
    return result


# ==============================================================================
# Configuration Helpers


def load_config() -> dict:
    """Loads configuration from the JSON file.

    Returns:
        dict: Configuration dictionary, empty dict if file doesn't exist or is
            invalid.
    """
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(config: dict) -> None:
    """Saves configuration to the JSON file atomically.

    Args:
        config: Configuration dictionary to save.
    """
    tmp_path = None
    try:
        config_dir = os.path.dirname(os.path.abspath(CONFIG_FILE)) or "."
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=config_dir, delete=False
        ) as tmp:
            json.dump(config, tmp, indent=4)
            tmp_path = tmp.name
        os.replace(tmp_path, CONFIG_FILE)
        tmp_path = None
    except (OSError, TypeError) as e:
        print(f"Warning: Failed to save configuration: {e}")
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.remove(tmp_path)


# ==============================================================================
# File I/O Helpers


def _matches_filter(path: Path, filters: list[FilterRule] | None) -> bool:
    """Checks if path matches any active filter rule.

    Args:
        path: The file path to check.
        filters: Filter rules.

    Returns:
        bool: True if the path matches a filter, False otherwise.
    """
    if not filters:
        return False

    for f in filters:
        if not f.get("active", True):
            continue
        rule = f.get("rule", "").strip()
        if not rule:
            continue

        # Check if rule matches the filename or any part of the path
        if fnmatch.fnmatch(path.name, rule) or any(
            fnmatch.fnmatch(part, rule) for part in path.parts
        ):
            return True
    return False


def _collect_files(
    source_path: Path,
    extensions: list[str] | None,
    filters: list[FilterRule] | None,
    *,
    skip_hidden: bool = False,
) -> list[Path]:
    """Collects files matching extensions and filters.

    Args:
        source_path: Root directory to scan.
        extensions: Allowed extensions (normalized). ``None`` accepts all extensions.
        filters: Filter rules to exclude files/directories.
        skip_hidden: Whether to skip hidden files/directories.

    Returns:
        list[Path]: Matching file paths.
    """
    matching_files: list[Path] = []
    for root, dirs, files in os.walk(source_path):
        root_path = Path(root)
        dirs[:] = sorted(
            dirname
            for dirname in dirs
            if (not skip_hidden or not dirname.startswith("."))
            and not _matches_filter(root_path / dirname, filters)
        )
        for filename in sorted(files):
            file_path = root_path / filename
            rel_parts = file_path.relative_to(source_path).parts
            if skip_hidden and any(part.startswith(".") for part in rel_parts):
                continue
            if _matches_filter(file_path, filters):
                continue
            if extensions is None or file_path.suffix.lower() in extensions:
                matching_files.append(file_path)
    return matching_files


def _get_markers(suffix: str, rel_path: str) -> dict:
    """Generates start, end, and error markers based on file extension.

    Args:
        suffix: File extension (e.g., '.py').
        rel_path: Relative path to display in markers.

    Returns:
        dict: Dictionary containing marker strings.
    """
    comment_char = COMMENT_SYNTAX.get(suffix, "//")
    is_css = suffix == ".css"

    markers = {
        "start": f"{comment_char} {START_FILE_MERGE} {rel_path}",
        "end": f"{comment_char} {END_FILE_MERGE} {rel_path}",
        "err_start": f"{comment_char} {START_ERROR_MERGE} {rel_path}",
        "err_msg_prefix": f"{comment_char} {ERROR_MSG_MERGE}",
        "err_end": f"{comment_char} {END_ERROR_MERGE} {rel_path}",
        "err_msg_suffix": "",
    }

    if is_css:
        markers["start"] += " */"
        markers["end"] += " */"
        markers["err_start"] += " */"
        markers["err_end"] += " */"
        markers["err_msg_suffix"] = " */"

    return markers


def _resolve_split_path(
    output_dir: str,
    original_path_str: str,
    warning_callback: WarningCallback | None = None,
) -> Path | None:
    """Resolves and sanitizes the output path for splitting.

    Args:
        output_dir: Base output directory.
        original_path_str: Path string extracted from the bundle.
        warning_callback: Optional warning callback.

    Returns:
        Optional[Path]: Resolved path if safe, None otherwise.
    """
    try:
        posix_path = PurePosixPath(original_path_str)
        if posix_path.is_absolute():
            posix_path = posix_path.relative_to(posix_path.root)

        rel_path_str = str(posix_path)
        if os.path.isabs(rel_path_str):
            _warn(f"Skipping absolute path: {original_path_str}", warning_callback)
            return None

        base_path = os.path.realpath(output_dir)
        full_path = os.path.realpath(os.path.join(base_path, rel_path_str))

        if os.path.commonpath([base_path, full_path]) != base_path:
            _warn(f"Skipping unsafe path: {original_path_str}", warning_callback)
            return None

        return Path(full_path)
    except (OSError, ValueError) as e:
        _warn(f"Error processing path {original_path_str}: {e}", warning_callback)
        return None


def _handle_file_collision(
    target_path: Path,
    overwrite: bool,
    warning_callback: WarningCallback | None = None,
) -> Path:
    """Handles duplicate filenames by renaming or overwriting.

    Args:
        target_path: The intended file path.
        overwrite: Whether to overwrite existing files.
        warning_callback: Optional warning callback.

    Returns:
        Path: The final path to write to (may be renamed).

    Raises:
        RuntimeError: If too many duplicate files exist.
    """
    if target_path.exists() and not (overwrite and target_path.is_file()):
        was_directory = target_path.is_dir()
        stem = target_path.stem
        suffix = target_path.suffix
        counter = 1
        max_duplicates = 10000

        while target_path.exists():
            if counter > max_duplicates:
                raise RuntimeError(f"Too many duplicate files for {stem}{suffix}")
            target_path = target_path.with_name(f"{stem}_{counter}{suffix}")
            counter += 1
        if was_directory:
            _warn(
                "Target path is a directory and cannot be overwritten. "
                f"Renamed to: {target_path.name}",
                warning_callback,
            )
        else:
            _warn(
                f"Duplicate filename detected. Renamed to: {target_path.name}",
                warning_callback,
            )
    return target_path


def _detect_bom_encoding(data: bytes) -> str | None:
    """Detects a BOM and returns the corresponding Python encoding."""
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return "utf-32"
    if data.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    return None


def _is_binary_content(content: str) -> bool:
    """Checks if content appears to be binary based on control characters.

    Args:
        content: The string content to check.

    Returns:
        bool: True if content appears to be binary, False otherwise.
    """
    if not content:
        return False

    # Sample first 8KB
    sample = content[:8192]

    # Count non-printable characters (excluding common whitespace)
    # \t (9), \n (10), \r (13), \f (12) are common in text
    text_controls = {9, 10, 12, 13}

    non_printable_count = sum(
        1 for c in sample if not c.isprintable() and ord(c) not in text_controls
    )

    # If more than 10% non-printable, consider it binary
    return (non_printable_count / len(sample)) > 0.10


def read_file_content(
    file_path: Path,
    cancel_check: Callable[[], bool] | None = None,
) -> str:
    """Attempts to read file content using BOM detection and encodings.

    Args:
        file_path: Path object pointing to the file to read.
        cancel_check: Optional callback returning True to abort the read.

    Returns:
        str: File content as string.

    Raises:
        UnicodeDecodeError: If file cannot be decoded with supported encodings.
        ValueError: If decoded content appears to be binary.
    """
    bom_encoding = None
    with contextlib.suppress(OSError), file_path.open("rb") as raw_file:
        bom_encoding = _detect_bom_encoding(raw_file.read(4))

    encodings = list(FILE_ENCODINGS)
    if bom_encoding and bom_encoding not in encodings:
        encodings.insert(0, bom_encoding)

    for encoding in encodings:
        try:
            with file_path.open("r", encoding=encoding, newline="") as f:
                chunks: list[str] = []
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    if cancel_check and cancel_check():
                        raise OperationCancelled()
                    chunks.append(chunk)
                content = "".join(chunks)
                if _is_binary_content(content):
                    raise ValueError(f"Binary content detected: {file_path.name}")
                return content
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError(
        "utf-8", b"", 0, 1, "Failed to decode with supported encodings"
    )


# ==============================================================================
# Core Logic Functions


ProgressCallback = Callable[[int, int], None]
WarningCallback = Callable[[str], None]


def _prepare_entries(
    entries: list[_BundleEntry],
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[list[_PreparedEntry], int, int]:
    """Reads entries once and computes index statistics."""
    prepared: list[_PreparedEntry] = []
    max_size_len = 0
    max_lines_len = 0
    for entry in entries:
        if cancel_check and cancel_check():
            raise OperationCancelled()
        try:
            content = read_file_content(entry.path, cancel_check=cancel_check)
            size_kb = len(content.encode("utf-8")) / 1024
            lines = len(content.splitlines())
            size_str = f"{size_kb:.1f}"
            prepared.append(_PreparedEntry(entry, size_str, lines, content, None))
            max_size_len = max(max_size_len, len(size_str))
            max_lines_len = max(max_lines_len, len(str(lines)))
        except (OSError, UnicodeError, ValueError) as e:
            prepared.append(_PreparedEntry(entry, None, 0, None, e))
    return prepared, max_size_len, max_lines_len


def _write_bundle(
    output_path: Path,
    prepared_entries: list[_PreparedEntry],
    max_size_len: int,
    max_lines_len: int,
    progress_callback: ProgressCallback | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> int:
    """Writes the bundle atomically and returns the estimated token count."""
    total_files = len(prepared_entries)
    bundle_suffix = output_path.suffix.lower()
    bundle_comment_char = COMMENT_SYNTAX.get(bundle_suffix, "#")
    is_css_bundle = bundle_suffix == ".css"
    max_path_len = max(
        (len(prepared.entry.display_path) for prepared in prepared_entries),
        default=0,
    )
    total_chars = 0
    tmp_path: str | None = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as outfile:
            tmp_path = outfile.name

            def write_index_line(text: str) -> None:
                nonlocal total_chars
                if is_css_bundle:
                    line = (
                        f"{bundle_comment_char} {text} */\n"
                        if text
                        else f"{bundle_comment_char} */\n"
                    )
                else:
                    line = (
                        f"{bundle_comment_char} {text}\n"
                        if text
                        else f"{bundle_comment_char}\n"
                    )
                outfile.write(line)
                total_chars += len(line)

            for header_line in BUNDLE_HEADER_LINES:
                write_index_line(header_line)
            write_index_line("")
            write_index_line(START_FILE_INDEX)
            write_index_line(f"Total Files: {total_files}")
            write_index_line("")
            for prepared in prepared_entries:
                display_path = prepared.entry.display_path
                if prepared.error is None:
                    write_index_line(
                        f"{display_path.ljust(max_path_len)} | SIZE: {prepared.size_str:>{max_size_len}}kb | LINES: {prepared.lines:>{max_lines_len}}"
                    )
                else:
                    write_index_line(
                        f"{display_path.ljust(max_path_len)} [Error reading file]"
                    )
            write_index_line(END_FILE_INDEX)
            outfile.write("\n")
            total_chars += 1

            for index, prepared in enumerate(prepared_entries, 1):
                if cancel_check and cancel_check():
                    raise OperationCancelled()
                display_path = prepared.entry.display_path
                suffix = prepared.entry.path.suffix.lower()
                markers = _get_markers(suffix, display_path)

                try:
                    s = f"{markers['start']}\n"
                    outfile.write(s)
                    total_chars += len(s)

                    if prepared.error is not None:
                        raise prepared.error

                    content = _escape_content(prepared.content or "")
                    outfile.write(content)
                    total_chars += len(content)
                    if content and not content.endswith(("\n", "\r")):
                        outfile.write("\n")
                        total_chars += 1

                    s = f"{markers['end']}\n\n"
                    outfile.write(s)
                    total_chars += len(s)

                except (OSError, UnicodeError, ValueError) as e:
                    if isinstance(e, (UnicodeDecodeError, ValueError)):
                        error_msg = "Cannot read file (binary or unsupported encoding)"
                    else:
                        error_msg = str(e)
                    error_msg = error_msg.replace("\r", " ").replace("\n", " ")
                    s = (
                        f"{markers['err_start']}\n"
                        f"{markers['err_msg_prefix']} {error_msg}{markers['err_msg_suffix']}\n"
                        f"{markers['err_end']}\n\n"
                    )
                    outfile.write(s)
                    total_chars += len(s)

                if progress_callback:
                    progress_callback(index, total_files)

        os.replace(tmp_path, output_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.remove(tmp_path)

    return total_chars // 4


def merge_source_files(
    source_files: list[str],
    output_file: str,
    extensions: list[str] | None = None,
    filters: list[FilterRule] | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_check: Callable[[], bool] | None = None,
    *,
    skip_hidden: bool = False,
    warning_callback: WarningCallback | None = None,
) -> OperationResult:
    """Combines multiple source files into a single file.

    Args:
        source_files: List of file paths to combine.
        output_file: Path to the output combined file.
        extensions: Allowed extensions (normalized). ``None`` accepts all extensions;
            an empty list matches no files.
        filters: Filter rules to exclude files/directories.
        progress_callback: Optional callback for progress updates (current, total).
        cancel_check: Optional callback returning True to abort the operation.
        skip_hidden: Whether to skip hidden files.
        warning_callback: Optional warning callback.

    Returns:
        OperationResult: Merge summary.
    """
    output_path = Path(output_file)
    output_real = output_path.resolve()
    extensions = _normalize_extensions(extensions)
    filters = _dedupe_filter_rules(filters or [])

    valid_files: list[Path] = []
    filtered_files: list[str] = []
    wrong_extension_files: list[str] = []

    for file_path_str in source_files:
        if not file_path_str.strip():
            continue
        file_path = Path(os.path.abspath(file_path_str.strip()))
        if not file_path.is_file():
            continue
        if file_path.resolve() == output_real:
            continue
        if skip_hidden and any(part.startswith(".") for part in file_path.parts):
            continue

        if extensions is not None and file_path.suffix.lower() not in extensions:
            wrong_extension_files.append(str(file_path))
            continue

        if filters and _matches_filter(file_path, filters):
            filtered_files.append(str(file_path))
            continue

        valid_files.append(file_path)

    total_files = len(valid_files)
    if total_files == 0:
        error_msg = "No valid files to merge."
        if extensions is not None and wrong_extension_files:
            error_msg += "\n\nFiles with unsupported extensions: " + ", ".join(
                wrong_extension_files
            )
            error_msg += (
                "\n\nTo include these files, adjust the extension filter/options."
            )
        if filters and filtered_files:
            error_msg += "\n\nFiles filtered out: " + ", ".join(filtered_files)
            error_msg += "\n\nTo include these files, adjust the filter rules."
        if not source_files or all(not f.strip() for f in source_files):
            error_msg = "No files selected."
        raise ValueError(error_msg)

    display_paths = _relative_display_paths(valid_files)
    entries = [
        _BundleEntry(file_path, display_path)
        for file_path, display_path in zip(valid_files, display_paths)
    ]
    prepared, max_size_len, max_lines_len = _prepare_entries(
        entries, cancel_check=cancel_check
    )
    token_estimate = _write_bundle(
        output_path,
        prepared,
        max_size_len,
        max_lines_len,
        progress_callback,
        cancel_check=cancel_check,
    )
    for prepared_entry in prepared:
        if prepared_entry.error is not None:
            _warn(
                f"Warning: Could not read file {prepared_entry.entry.path}: {prepared_entry.error}",
                warning_callback,
            )
    return OperationResult(
        mode="merge",
        output_path=str(output_path),
        files_processed=total_files,
        token_estimate=token_estimate,
    )


def merge_source_folder(
    source_dir: str,
    output_file: str,
    extensions: list[str] | None = None,
    filters: list[FilterRule] | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_check: Callable[[], bool] | None = None,
    *,
    skip_hidden: bool = True,
    warning_callback: WarningCallback | None = None,
) -> OperationResult:
    """Recursively scans a directory and combines source files.

    Args:
        source_dir: Directory to scan for source files.
        output_file: Path to the output combined file.
        extensions: Allowed extensions (normalized). ``None`` accepts all extensions;
            an empty list matches no files.
        filters: Filter rules to exclude files/directories.
        progress_callback: Optional callback for progress updates (current, total).
        cancel_check: Optional callback returning True to abort the operation.
        skip_hidden: Whether to skip hidden files/directories.
        warning_callback: Optional warning callback.

    Returns:
        OperationResult: Merge summary.
    """
    extensions = _normalize_extensions(extensions)
    filters = _dedupe_filter_rules(filters or [])

    source_path = Path(source_dir).resolve()
    if not source_path.exists():
        raise ValueError(f"Source directory does not exist: {source_dir}")
    if not source_path.is_dir():
        raise ValueError(f"Source must be a directory: {source_dir}")

    output_path = Path(output_file)
    output_real = output_path.resolve()

    matching_files = [
        file_path
        for file_path in _collect_files(
            source_path, extensions, filters, skip_hidden=skip_hidden
        )
        if file_path.resolve() != output_real
    ]

    file_entries: list[_BundleEntry] = []
    source_parent = source_path.parent

    for file_path in matching_files:
        if source_parent == source_path:
            rel_path = file_path.relative_to(source_path)
            rel_path_display = (
                f"./{source_path.name}/{rel_path}"
                if source_path.name
                else f"./{rel_path}"
            )
        else:
            rel_path = file_path.relative_to(source_parent)
            rel_path_display = f"./{rel_path}"

        display_path = Path(rel_path_display).as_posix()
        file_entries.append(_BundleEntry(file_path, display_path))

    file_entries.sort(key=lambda entry: entry.display_path)
    if not file_entries:
        raise ValueError("No valid files to merge.")

    prepared, max_size_len, max_lines_len = _prepare_entries(
        file_entries, cancel_check=cancel_check
    )
    token_estimate = _write_bundle(
        output_path,
        prepared,
        max_size_len,
        max_lines_len,
        progress_callback,
        cancel_check=cancel_check,
    )
    for prepared_entry in prepared:
        if prepared_entry.error is not None:
            _warn(
                f"Warning: Could not read file {prepared_entry.entry.path}: {prepared_entry.error}",
                warning_callback,
            )
    return OperationResult(
        mode="merge",
        output_path=str(output_path),
        files_processed=len(file_entries),
        token_estimate=token_estimate,
    )


def split_source_code(
    source_file: str,
    output_dir: str,
    overwrite: bool = False,
    filters: list[FilterRule] | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_check: Callable[[], bool] | None = None,
    *,
    warning_callback: WarningCallback | None = None,
) -> OperationResult:
    """Reconstructs individual source files from a combined file.

    Args:
        source_file: Combined source file to split.
        output_dir: Directory where individual files will be created.
        overwrite: If True, overwrite existing files instead of renaming.
        filters: Filter rules to exclude files/directories.
        progress_callback: Optional callback for progress updates (current, total).
        cancel_check: Optional callback returning True to abort the operation.
        warning_callback: Optional warning callback.

    Returns:
        OperationResult: Split summary.
    """
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    filters = _dedupe_filter_rules(filters or [])

    source_path = Path(source_file)
    total_bytes = source_path.stat().st_size
    bytes_read = 0
    current_file = None
    skip_error_block = False
    files_written = 0

    try:
        with source_path.open("r", encoding="utf-8", newline="") as f:
            for line_number, line in enumerate(f, 1):
                bytes_read += len(line.encode("utf-8"))
                if cancel_check and cancel_check():
                    raise OperationCancelled()
                if progress_callback and line_number % 100 == 0:
                    progress_callback(bytes_read, total_bytes)

                stripped = line.strip()

                if skip_error_block:
                    if END_ERROR_SPLIT.match(stripped):
                        skip_error_block = False
                    continue

                # Check START marker
                start_match = START_FILE_SPLIT.match(stripped)
                if start_match:
                    if current_file:
                        current_file.close()
                        current_file = None

                    original_path_str = start_match.group(2)
                    target_path = _resolve_split_path(
                        output_dir, original_path_str, warning_callback=warning_callback
                    )

                    if target_path:
                        if _matches_filter(target_path, filters):
                            _warn(
                                f"Skipping filtered path: {original_path_str}",
                                warning_callback,
                            )
                            current_file = None
                            continue

                        try:
                            target_path.parent.mkdir(parents=True, exist_ok=True)
                            target_path = _handle_file_collision(
                                target_path,
                                overwrite,
                                warning_callback=warning_callback,
                            )
                            current_file = target_path.open(
                                "w", encoding="utf-8", newline=""
                            )
                            files_written += 1
                        except (OSError, RuntimeError, ValueError) as e:
                            _warn(
                                f"Error creating file {target_path}: {e}",
                                warning_callback,
                            )
                            current_file = None
                    else:
                        current_file = None
                    continue

                # Check END marker
                end_match = END_FILE_SPLIT.match(stripped)
                if end_match and current_file:
                    current_file.close()
                    current_file = None
                    continue

                # Check ERROR START
                if START_ERROR_SPLIT.match(stripped):
                    skip_error_block = True
                    continue

                # Skip error messages
                if ERROR_MSG_SPLIT.match(stripped):
                    continue

                # Write content
                if current_file:
                    current_file.write(line.removeprefix(CONTENT_ESCAPE_PREFIX))
    finally:
        if current_file:
            current_file.close()

    if progress_callback:
        progress_callback(total_bytes, total_bytes)
    return OperationResult(
        mode="split", output_path=str(output_path), files_processed=files_written
    )


def apply_patch(
    patch_file: str,
    target_dir: str,
    progress_callback: ProgressCallback | None = None,
    strip: int = 0,
    cancel_check: Callable[[], bool] | None = None,
) -> OperationResult:
    """Applies a patch file to the target directory using the system 'patch' command.

    Args:
        patch_file: Path to the patch file.
        target_dir: Directory to apply the patch in.
        progress_callback: Optional callback for progress updates.
        strip: Number of leading path components to strip (-p<strip>).
        cancel_check: Optional callback returning True to abort the operation.

    Returns:
        OperationResult: Patch summary.

    Raises:
        FileNotFoundError: If 'patch' command is missing.
        RuntimeError: If patch application fails.
    """
    if strip < 0:
        raise ValueError("strip must be non-negative")

    if not shutil.which("patch"):
        raise FileNotFoundError(
            "The 'patch' command is not found in system PATH. "
            "Install patch or use Git Bash on Windows."
        )

    cmd = [
        "patch",
        "--batch",
        "--forward",
        f"-p{strip}",
        "-d",
        target_dir,
        "-i",
        patch_file,
    ]

    if cancel_check is None:
        try:
            subprocess.run(cmd, capture_output=True, text=True, check=True)
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"Patch failed:\n{e.stderr}\n{e.stdout}")
    else:
        with (
            tempfile.TemporaryFile(mode="w+") as out_file,
            tempfile.TemporaryFile(mode="w+") as err_file,
        ):
            proc = subprocess.Popen(cmd, stdout=out_file, stderr=err_file, text=True)
            while True:
                if cancel_check():
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    raise OperationCancelled()
                try:
                    proc.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    continue

            out_file.seek(0)
            err_file.seek(0)
            stdout = out_file.read()
            stderr = err_file.read()
            if proc.returncode != 0:
                raise RuntimeError(f"Patch failed:\n{stderr}\n{stdout}")

    if progress_callback:
        progress_callback(100, 100)
    return OperationResult(mode="patch", output_path=str(target_dir), files_processed=1)


# ==============================================================================
# GUI Helper Functions


def _pick_font_family(root: tk.Tk) -> str:
    """Selects a preferred UI font family available on the platform."""
    if tkfont is None:
        return "Helvetica"
    available = set(tkfont.families(root))
    for family in (
        "Segoe UI",
        "SF Pro Text",
        "Helvetica Neue",
        "DejaVu Sans",
        "Helvetica",
    ):
        if family in available:
            return family
    return "Helvetica"


def configure_styles(root: tk.Tk) -> None:
    """Applies the application colour palette and ttk styles."""
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")

    family = _pick_font_family(root)
    base = (family, 10)
    small = (family, 9)
    section = (family, 12, "bold")
    title = (family, 16, "bold")

    root.configure(bg=COLORS["canvas"])
    style.configure(
        ".",
        font=base,
        background=COLORS["canvas"],
        foreground=COLORS["text"],
    )
    style.configure("TFrame", background=COLORS["canvas"])
    style.configure("App.TFrame", background=COLORS["canvas"])
    style.configure("Surface.TFrame", background=COLORS["surface"])
    style.configure(
        "Card.TFrame",
        background=COLORS["surface"],
        bordercolor=COLORS["border"],
        relief="solid",
        borderwidth=1,
    )
    style.configure(
        "StatusBar.TFrame",
        background=COLORS["surface"],
        bordercolor=COLORS["border"],
        relief="solid",
        borderwidth=1,
    )
    style.configure(
        "Header.TLabel",
        background=COLORS["canvas"],
        foreground=COLORS["text"],
        font=title,
    )
    style.configure(
        "Subtitle.TLabel",
        background=COLORS["canvas"],
        foreground=COLORS["text_muted"],
        font=small,
    )
    style.configure(
        "Card.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["text"],
        font=base,
    )
    style.configure(
        "Section.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["text"],
        font=section,
    )
    style.configure(
        "Muted.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["text_muted"],
        font=small,
    )
    style.configure(
        "Status.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["text"],
        font=small,
    )
    style.configure(
        "StatusSuccess.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["success"],
        font=small,
    )
    style.configure(
        "StatusWarning.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["warning"],
        font=small,
    )
    style.configure(
        "StatusError.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["danger"],
        font=small,
    )
    style.configure(
        "TButton",
        background=COLORS["surface_alt"],
        foreground=COLORS["text"],
        bordercolor=COLORS["border"],
        padding=(12, 8),
        font=base,
    )
    style.map(
        "TButton",
        background=[("active", COLORS["border"]), ("pressed", COLORS["border"])],
        foreground=[("disabled", COLORS["disabled"])],
    )
    style.configure(
        "Accent.TButton",
        background=COLORS["primary"],
        foreground="#FFFFFF",
        bordercolor=COLORS["primary"],
        padding=(12, 8),
        font=base,
    )
    style.map(
        "Accent.TButton",
        background=[
            ("active", COLORS["primary_hover"]),
            ("pressed", COLORS["primary_active"]),
            ("disabled", COLORS["disabled"]),
        ],
        foreground=[("disabled", "#FFFFFF")],
    )
    style.configure(
        "Danger.TButton",
        background=COLORS["danger"],
        foreground="#FFFFFF",
        bordercolor=COLORS["danger"],
        padding=(12, 8),
        font=base,
    )
    style.map(
        "Danger.TButton",
        background=[("active", COLORS["warning"]), ("disabled", COLORS["disabled"])],
        foreground=[("disabled", "#FFFFFF")],
    )
    style.configure(
        "TCheckbutton",
        background=COLORS["surface"],
        foreground=COLORS["text"],
        font=base,
    )
    style.map(
        "TCheckbutton",
        background=[("active", COLORS["surface"])],
        foreground=[("disabled", COLORS["disabled"])],
    )
    style.configure(
        "Mode.Toolbutton",
        background=COLORS["surface"],
        foreground=COLORS["text"],
        bordercolor=COLORS["border"],
        lightcolor=COLORS["border"],
        darkcolor=COLORS["border"],
        borderwidth=1,
        relief="solid",
        padding=(12, 8),
        font=base,
    )
    style.map(
        "Mode.Toolbutton",
        bordercolor=[
            ("selected", COLORS["primary"]),
            ("disabled", COLORS["disabled"]),
        ],
        foreground=[("selected", COLORS["primary"]), ("disabled", COLORS["disabled"])],
    )
    style.configure(
        "TEntry",
        fieldbackground=COLORS["surface"],
        foreground=COLORS["text"],
        bordercolor=COLORS["border"],
        lightcolor=COLORS["border"],
        darkcolor=COLORS["border"],
        padding=6,
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", COLORS["primary"])],
        lightcolor=[("focus", COLORS["primary"])],
        darkcolor=[("focus", COLORS["primary"])],
    )
    style.configure(
        "TCombobox",
        fieldbackground=COLORS["surface"],
        background=COLORS["surface"],
        foreground=COLORS["text"],
        arrowcolor=COLORS["text"],
        bordercolor=COLORS["border"],
        padding=6,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", COLORS["surface"])],
        bordercolor=[("focus", COLORS["primary"])],
    )
    style.configure(
        "TNotebook",
        background=COLORS["canvas"],
        bordercolor=COLORS["border"],
    )
    style.configure(
        "TNotebook.Tab",
        background=COLORS["surface_alt"],
        foreground=COLORS["text"],
        padding=(14, 8),
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", COLORS["surface"])],
        foreground=[("selected", COLORS["primary"])],
    )
    style.configure(
        "Treeview",
        background=COLORS["surface"],
        fieldbackground=COLORS["surface"],
        foreground=COLORS["text"],
        rowheight=28,
        font=base,
        bordercolor=COLORS["border"],
    )
    style.map(
        "Treeview",
        background=[("selected", COLORS["primary"])],
        foreground=[("selected", "#FFFFFF")],
    )
    style.configure(
        "Treeview.Heading",
        background=COLORS["surface_alt"],
        foreground=COLORS["text_muted"],
        font=(family, 9, "bold"),
        relief="flat",
    )
    style.map("Treeview.Heading", background=[("active", COLORS["border"])])
    style.configure(
        "Horizontal.TProgressbar",
        troughcolor=COLORS["surface_alt"],
        background=COLORS["primary"],
        bordercolor=COLORS["border"],
        lightcolor=COLORS["primary"],
        darkcolor=COLORS["primary"],
        thickness=12,
    )

    style.layout(
        "Vertical.TScrollbar",
        [
            (
                "Vertical.Scrollbar.trough",
                {
                    "sticky": "ns",
                    "children": [
                        ("Vertical.Scrollbar.thumb", {"expand": True, "sticky": "nswe"})
                    ],
                },
            )
        ],
    )
    style.configure(
        "Vertical.TScrollbar",
        width=8,
        borderwidth=0,
        background=COLORS["border"],
        troughcolor=COLORS["surface"],
        bordercolor=COLORS["surface"],
        lightcolor=COLORS["border"],
        darkcolor=COLORS["border"],
    )


def _open_path(path: str) -> None:
    """Opens a file or folder in the platform file manager."""
    target = path if os.path.isdir(path) else os.path.dirname(path)
    try:
        if os.name == "nt":
            os.startfile(target)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
    except OSError as e:
        print(f"Failed to open path: {e}")


def _estimate_text_lines(text: str, width: int) -> int:
    """Estimates the number of wrapped lines needed for dialog text."""
    safe_width = max(width, 1)
    lines = text.splitlines() or [""]
    wrapped = sum(max(1, (len(line) + safe_width - 1) // safe_width) for line in lines)
    return max(wrapped, 2)


def get_font_style() -> tuple:
    """Returns consistent font styling based on operating system.

    Returns:
        tuple: (font_family, font_size, font_style)
    """
    font_family = "Segoe UI" if os.name == "nt" else "Helvetica"
    font_size = 9 if os.name == "nt" else 10
    font_style = (font_family, font_size)
    return font_family, font_size, font_style


def center_dialog(parent: tk.Widget, dialog: tk.Toplevel) -> None:
    """Centers a dialog relative to its parent window.

    Args:
        parent: Parent widget to center relative to.
        dialog: Dialog window to center.
    """
    dialog.update_idletasks()
    if parent:
        x = parent.winfo_x() + (parent.winfo_width() - dialog.winfo_reqwidth()) // 2
        y = parent.winfo_y() + (parent.winfo_height() - dialog.winfo_reqheight()) // 2
        dialog.geometry(f"+{x}+{y}")


def create_styled_button(
    parent: tk.Widget,
    text: str,
    command: Callable,
    width: int | None = None,
    **kwargs,
) -> ttk.Button:
    """Creates a consistently styled button.

    Args:
        parent: Parent widget.
        text: Button text.
        command: Button command function.
        width: Button width (defaults to BUTTON_WIDTH).
        **kwargs: Additional ttk.Button arguments.

    Returns:
        ttk.Button: Configured button widget.
    """
    if width is None:
        width = BUTTON_WIDTH

    return ChamferButton(
        parent, text=text, command=command, width=width, cursor="hand2", **kwargs
    )


def _set_button_enabled(widget: ttk.Widget, enabled: bool) -> None:
    """Enables or disables a button-like widget and updates its cursor."""
    widget.state(["!disabled"] if enabled else ["disabled"])
    widget.configure(cursor="hand2" if enabled else "")


def get_checkbox_char(is_checked: bool) -> str:
    """Returns the appropriate checkbox character.

    Args:
        is_checked: Whether the checkbox is checked.

    Returns:
        str: Checkbox character (✓ or ☐).
    """
    return GUI_CHECKED_CHAR if is_checked else GUI_UNCHECKED_CHAR


if tk is not None:

    class GButton(tk.Canvas):
        def __init__(
            self,
            parent,
            text,
            command=None,
            cut=10,
            width=110,
            height=36,
            fill="#2563EB",
            hover="#1D4ED8",
            pressed="#1E40AF",
            fg="#FFFFFF",
            bg="#F4F6FA",
            font=("Segoe UI", 10),
        ):
            super().__init__(
                parent,
                width=width,
                height=height,
                bg=bg,
                bd=0,
                highlightthickness=0,
                takefocus=1,
                cursor="hand2",
            )
            self.command = command
            self.cut = cut
            self.colors = {"normal": fill, "hover": hover, "pressed": pressed}
            self.fg = fg
            self.enabled = True
            self.inside = self.down = self.focused = False
            self.font = tkfont.Font(self, font=font)
            self.shape = self.create_polygon(0, 0, 0, 0, 0, 0)
            self.label = self.create_text(0, 0, text=text, font=self.font)
            self.bind("<Configure>", lambda e: self._draw())
            self.bind("<Enter>", lambda e: self._set(inside=True))
            self.bind("<Leave>", lambda e: self._set(inside=False))
            self.bind("<ButtonPress-1>", lambda e: self._set(down=True))
            self.bind("<ButtonRelease-1>", self._release)
            self.bind("<FocusIn>", lambda e: self._set(focused=True))
            self.bind("<FocusOut>", lambda e: self._set(focused=False))
            self.bind("<Return>", lambda e: self.invoke())
            self.bind("<space>", lambda e: self.invoke())
            self._draw()

        def _set(self, **changes):
            self.__dict__.update(changes)
            self._draw()

        def _draw(self):
            # Use the real size once shown, the requested size before that.
            w = self.winfo_width() if self.winfo_width() > 1 else int(self["width"])
            h = self.winfo_height() if self.winfo_height() > 1 else int(self["height"])
            r, b, c = w - 1, h - 1, self.cut
            self.coords(self.shape, c, 0, r, 0, r, b - c, r - c, b, 0, b, 0, c)
            if not self.enabled:
                color = "#94A3B8"
            elif self.down and self.inside:
                color = self.colors["pressed"]
            elif self.inside:
                color = self.colors["hover"]
            else:
                color = self.colors["normal"]
            outline = "#0F172A" if self.focused else color
            self.itemconfigure(self.shape, fill=color, outline=outline)
            self.coords(self.label, w / 2, h / 2)
            self.itemconfigure(self.label, fill=self.fg if self.enabled else "#FFFFFF")

        def _release(self, event):
            clicked = self.down and self.inside
            self._set(down=False)
            if clicked:
                self.invoke()

        def invoke(self):
            if self.enabled and self.command:
                self.command()

        # Same calls the bundler already makes on its ttk buttons.
        def state(self, flags):
            if "disabled" in flags:
                self.enabled, self.down = False, False
            elif "!disabled" in flags:
                self.enabled = True
            super().configure(cursor="hand2" if self.enabled else "")
            self._draw()

        def configure(self, cnf=None, **kw):
            text = kw.pop("text", None)
            if text is not None:
                self.itemconfigure(self.label, text=text)
                if not kw and cnf is None:
                    return None
            return super().configure(cnf, **kw)

        def cget(self, key):
            if key == "text":
                return self.itemcget(self.label, "text")
            return super().cget(key)

        config = configure

    class ChamferButton(GButton):
        def __init__(
            self,
            parent,
            text,
            command=None,
            style="TButton",
            width=10,
            cursor="hand2",
            state="normal",
        ):
            fill, hover, pressed, fg = {
                "Accent.TButton": (
                    COLORS["primary"],
                    COLORS["primary_hover"],
                    COLORS["primary_active"],
                    "#FFFFFF",
                ),
                "Danger.TButton": ("#FEE2E2", "#FECACA", "#FCA5A5", COLORS["danger"]),
            }.get(style, ("#E2E8F0", "#CBD5E1", "#B6C2D2", COLORS["text"]))
            on_card = str(parent.cget("style")).startswith("Surface")
            super().__init__(
                parent,
                text,
                command,
                width=104,
                height=34,
                fill=fill,
                hover=hover,
                pressed=pressed,
                fg=fg,
                bg=COLORS["surface" if on_card else "canvas"],
                font=(_pick_font_family(parent), 10),
            )
            if state == "disabled":
                self.state(["disabled"])

    class GRadioButton(tk.Label):
        """Radio button drawn as a circle plus a label (no canvas)."""

        def __init__(self, parent, text, value, variable, command=None):
            font = tkfont.Font(parent, font=(_pick_font_family(parent), 10))
            super().__init__(
                parent,
                text=" " + text,
                compound=tk.LEFT,
                bg=COLORS["surface"],
                padx=4,
                pady=4,
                bd=0,
                highlightthickness=0,
                highlightbackground=COLORS["surface"],
                highlightcolor=COLORS["primary"],
                takefocus=1,
                font=font,
            )
            # Circle size follows the font, so it scales with the display.
            self._size = max(14, font.metrics("linespace"))
            self._icons = {}
            self.value = value
            self.variable = variable
            self.command = command
            self.enabled = True
            self.hover = False
            self.bind("<Enter>", lambda e: self._set_hover(True))
            self.bind("<Leave>", lambda e: self._set_hover(False))
            self.bind("<ButtonRelease-1>", self._release)
            self.bind("<space>", lambda e: self.invoke())
            self.bind("<Return>", lambda e: self.invoke())
            self.bind("<FocusIn>", lambda e: self._refresh())
            self.bind("<FocusOut>", lambda e: self._refresh())
            self.bind("<Destroy>", self._remove_trace)
            self._trace = variable.trace_add("write", lambda *_: self._refresh())
            self._refresh()

        def _set_hover(self, hover):
            self.hover = hover
            self._refresh()

        def _release(self, event):
            # Ignore a release after the pointer was dragged off the button.
            if 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
                self.focus_set()
                self.invoke()

        def _circle(self, color, filled):
            """Return a cached, anti-aliased image of a ring or a filled disc."""
            key = (color, filled)
            if key not in self._icons:
                size = self._size
                back = self.winfo_rgb(COLORS["surface"])
                front = self.winfo_rgb(color)
                center, outer = size / 2, size / 2 - 0.5
                inner = -1 if filled else outer - max(1.5, size / 10)
                rows = []
                for y in range(size):
                    row = []
                    for x in range(size):
                        # 4x4 samples per pixel give a smooth edge.
                        hits = sum(
                            inner
                            <= (
                                (x + (i + 0.5) / 4 - center) ** 2
                                + (y + (j + 0.5) / 4 - center) ** 2
                            )
                            ** 0.5
                            <= outer
                            for i in range(4)
                            for j in range(4)
                        )
                        rgb = (
                            (f * hits + b * (16 - hits)) // (16 * 257)
                            for f, b in zip(front, back)
                        )
                        row.append("#{:02x}{:02x}{:02x}".format(*tuple(rgb)))
                    rows.append("{" + " ".join(row) + "}")
                image = tk.PhotoImage(master=self, width=size, height=size)
                image.put(" ".join(rows))
                self._icons[key] = image
            return self._icons[key]

        def _refresh(self):
            selected = self.variable.get() == self.value
            if not self.enabled:
                color = COLORS["disabled"]
            elif selected or self.hover:
                color = COLORS["primary"]
            else:
                color = COLORS["text_muted"]
            self.configure(
                image=self._circle(color, selected),
                fg=COLORS["text" if self.enabled else "disabled"],
                cursor="hand2" if self.enabled else "",
            )

        def invoke(self):
            if self.enabled and self.variable.get() != self.value:
                self.variable.set(self.value)
                if self.command:
                    self.command()

        def state(self, flags):
            """Accept the same enable/disable calls as ttk widgets."""
            if "disabled" in flags:
                self.enabled = False
            elif "!disabled" in flags:
                self.enabled = True
            self._refresh()

        def _remove_trace(self, _event):
            self.variable.trace_remove("write", self._trace)


class GMessageBox:
    """Custom message box with consistent font sizing."""

    @staticmethod
    def _draw_icon(canvas: tk.Canvas, icon: str) -> None:
        """Draws the specified icon onto the canvas."""
        # Use text characters for shapes to ensure antialiasing on all platforms
        # Circle: ● (U+25CF), Triangle: ▲ (U+25B2)

        font_family, _, _ = get_font_style()

        if icon == "information":
            # Blue circle with 'i'
            canvas.create_text(
                28, 28, text="●", fill=COLORS["primary"], font=(font_family, 72)
            )
            canvas.create_text(
                28, 28, text="i", fill="white", font=(font_family, 22, "bold")
            )
        elif icon == "warning":
            # Amber triangle with '!'
            canvas.create_text(
                28, 28, text="▲", fill=COLORS["warning"], font=(font_family, 64)
            )
            canvas.create_text(
                28, 30, text="!", fill="white", font=(font_family, 22, "bold")
            )
        elif icon == "error":
            # Red circle with 'X'
            canvas.create_text(
                28, 28, text="●", fill=COLORS["danger"], font=(font_family, 72)
            )
            canvas.create_text(
                28, 28, text="X", fill="white", font=(font_family, 20, "bold")
            )
        elif icon == "question":
            # Blue circle with '?'
            canvas.create_text(
                28, 28, text="●", fill=COLORS["primary"], font=(font_family, 72)
            )
            canvas.create_text(
                28, 28, text="?", fill="white", font=(font_family, 22, "bold")
            )

    @staticmethod
    def _create_dialog(
        title: str,
        message: str,
        parent: tk.Widget | None = None,
        buttons: list[tuple] | None = None,
        icon: str | None = None,
        rich_text: bool = False,
        extra_actions: dict[str, Callable[[], None]] | None = None,
        text_width: int = 50,
        text_height: int | None = None,
        wrap: bool = True,
        monospace: bool = False,
    ) -> Any:
        # Default buttons if not provided
        if buttons is None:
            buttons = [("OK", None, True)]

        dialog = tk.Toplevel()
        dialog.title(title)
        if parent:
            dialog.transient(cast(tk.Wm, parent))
            root = parent
        else:
            root = dialog.master
            if root:
                dialog.transient(cast(tk.Wm, root))
        dialog.grab_set()
        dialog.resizable(True, True)

        # Use consistent font styling
        font_family, font_size, font_style = get_font_style()
        if monospace:
            try:
                fixed = tkfont.nametofont("TkFixedFont")
                fixed = fixed.copy()
                fixed.configure(size=font_size)
                font_style = fixed
            except (tk.TclError, AttributeError, RuntimeError):
                font_style = ("Courier New", font_size)

        # Get dialog background color
        bg_color = COLORS["surface"]

        main_frame = ttk.Frame(dialog, padding=20, style="Surface.TFrame")
        main_frame.pack(fill=tk.BOTH, expand=True)

        content_frame = ttk.Frame(main_frame, style="Surface.TFrame")
        content_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 20))

        if icon:
            icon_canvas = tk.Canvas(
                content_frame,
                width=56,
                height=56,
                highlightthickness=0,
                bg=bg_color,
            )
            icon_canvas.pack(side=tk.LEFT, anchor=tk.N, padx=(0, 15))
            GMessageBox._draw_icon(icon_canvas, icon)

        message_frame = ttk.Frame(content_frame, style="Surface.TFrame")
        message_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        text_container = ttk.Frame(message_frame, style="Surface.TFrame")
        text_container.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        text_container.columnconfigure(0, weight=1)
        text_container.rowconfigure(0, weight=1)

        wrap_mode = tk.WORD if wrap else tk.NONE

        if rich_text:
            # Calculate appropriate height based on content
            plain_message = message
            for tag in [
                "<b>",
                "</b>",
                "<i>",
                "</i>",
                "<u>",
                "</u>",
                "<red>",
                "</red>",
                "<blue>",
                "</blue>",
                "<green>",
                "</green>",
            ]:
                plain_message = plain_message.replace(tag, "")

            if text_height is not None:
                estimated_height = text_height
            elif wrap:
                estimated_height = _estimate_text_lines(plain_message, text_width)
            else:
                estimated_height = max(len(plain_message.splitlines() or [""]), 2)

            # Use Text widget for rich text support
            text_widget = tk.Text(
                text_container,
                font=font_style,
                wrap=wrap_mode,
                width=text_width,
                height=estimated_height,
                relief=tk.FLAT,
                borderwidth=0,
                padx=0,
                pady=0,
                bg=bg_color,
                selectbackground=bg_color,
                inactiveselectbackground=bg_color,
                highlightthickness=0,
                exportselection=False,
            )
            text_widget.grid(row=0, column=0, sticky="nsew")

            # Configure tags for formatting
            text_widget.tag_configure("bold", font=(font_family, font_size, "bold"))
            text_widget.tag_configure("italic", font=(font_family, font_size, "italic"))
            text_widget.tag_configure(
                "underline", font=(font_family, font_size, "normal", "underline")
            )
            text_widget.tag_configure("red", foreground=COLORS["danger"])
            text_widget.tag_configure("blue", foreground=COLORS["primary"])
            text_widget.tag_configure("green", foreground=COLORS["success"])

            # Rich text markup parsing with state tracking
            i = 0
            bold_on = False
            italic_on = False
            underline_on = False
            red_on = False
            blue_on = False
            green_on = False

            while i < len(message):
                if message.startswith("<b>", i):
                    bold_on = True
                    i += 3
                    continue
                elif message.startswith("</b>", i):
                    bold_on = False
                    i += 4
                    continue
                elif message.startswith("<i>", i):
                    italic_on = True
                    i += 3
                    continue
                elif message.startswith("</i>", i):
                    italic_on = False
                    i += 4
                    continue
                elif message.startswith("<u>", i):
                    underline_on = True
                    i += 3
                    continue
                elif message.startswith("</u>", i):
                    underline_on = False
                    i += 4
                    continue
                elif message.startswith("<red>", i):
                    red_on = True
                    i += 5
                    continue
                elif message.startswith("</red>", i):
                    red_on = False
                    i += 6
                    continue
                elif message.startswith("<blue>", i):
                    blue_on = True
                    i += 6
                    continue
                elif message.startswith("</blue>", i):
                    blue_on = False
                    i += 7
                    continue
                elif message.startswith("<green>", i):
                    green_on = True
                    i += 7
                    continue
                elif message.startswith("</green>", i):
                    green_on = False
                    i += 8
                    continue
                else:
                    # Insert character with current formatting
                    tags = []
                    if bold_on:
                        tags.append("bold")
                    if italic_on:
                        tags.append("italic")
                    if underline_on:
                        tags.append("underline")
                    if red_on:
                        tags.append("red")
                    if blue_on:
                        tags.append("blue")
                    if green_on:
                        tags.append("green")

                    text_widget.insert(tk.END, message[i], tuple(tags) if tags else ())
                    i += 1

            text_widget.config(state=tk.DISABLED)
        else:
            if text_height is not None:
                estimated_height = text_height
            elif wrap:
                estimated_height = _estimate_text_lines(message, text_width)
            else:
                estimated_height = max(len(message.splitlines() or [""]), 2)
            text_widget = tk.Text(
                text_container,
                font=font_style,
                wrap=wrap_mode,
                width=text_width,
                height=estimated_height,
                relief=tk.FLAT,
                borderwidth=0,
                padx=0,
                pady=0,
                bg=bg_color,
                selectbackground=COLORS["primary"],
                selectforeground="#FFFFFF",
                inactiveselectbackground=bg_color,
                highlightthickness=0,
                exportselection=False,
            )
            text_widget.insert(tk.END, message)
            text_widget.config(state=tk.DISABLED)
            text_widget.grid(row=0, column=0, sticky="nsew")

        if not wrap:
            h_scroll = ttk.Scrollbar(
                text_container, orient="horizontal", command=text_widget.xview
            )
            text_widget.configure(xscrollcommand=h_scroll.set)
            h_scroll.grid(row=1, column=0, sticky="ew", pady=(6, 0))

        # Button setup
        btn_frame = ttk.Frame(main_frame, style="Surface.TFrame")
        btn_frame.pack(fill=tk.X)
        container = ttk.Frame(btn_frame, style="Surface.TFrame")
        container.pack(anchor=tk.CENTER)
        result = None

        def on_btn(value):
            nonlocal result
            if value == "__copy_message__":
                dialog.clipboard_clear()
                dialog.clipboard_append(message)
                return
            if extra_actions and value in extra_actions:
                extra_actions[value]()
                return
            result = value
            dialog.destroy()

        # Create buttons
        for text, value, default in buttons:
            btn = ChamferButton(
                container,
                text=text,
                command=lambda v=value: on_btn(v),
                width=BUTTON_WIDTH,
                cursor="hand2",
                style="Accent.TButton" if default else "TButton",
            )
            btn.pack(side=tk.LEFT, padx=5)
            if default:
                btn.focus_set()
                dialog.bind("<Return>", lambda e, v=value: on_btn(v))

        # Keyboard shortcuts
        dialog.bind("<Escape>", lambda e: dialog.destroy())

        # Set minimum size to the layout-computed size, then center.
        dialog.update_idletasks()
        dialog.minsize(dialog.winfo_reqwidth(), dialog.winfo_reqheight())
        center_dialog(root, dialog)

        dialog.wait_window()
        return result

    @staticmethod
    def showinfo(
        title: str,
        message: str,
        parent: tk.Widget | None = None,
        rich_text: bool = False,
        text_width: int = 40,
        text_height: int | None = None,
        wrap: bool = True,
        monospace: bool = False,
    ) -> None:
        GMessageBox._create_dialog(
            title,
            message,
            parent,
            [("OK", None, True)],
            icon="information",
            rich_text=rich_text,
            text_width=text_width,
            text_height=text_height,
            wrap=wrap,
            monospace=monospace,
        )

    @staticmethod
    def showwarning(
        title: str,
        message: str,
        parent: tk.Widget | None = None,
        rich_text: bool = False,
        wrap: bool = True,
    ) -> None:
        GMessageBox._create_dialog(
            title,
            message,
            parent,
            [("OK", None, True)],
            icon="warning",
            rich_text=rich_text,
            wrap=wrap,
        )

    @staticmethod
    def showerror(
        title: str,
        message: str,
        parent: tk.Widget | None = None,
        rich_text: bool = False,
        wrap: bool = True,
    ) -> None:
        GMessageBox._create_dialog(
            title,
            message,
            parent,
            [("Copy", "__copy_message__", False), ("OK", None, True)],
            icon="error",
            rich_text=rich_text,
            wrap=wrap,
        )

    @staticmethod
    def askyesno(
        title: str,
        message: str,
        parent: tk.Widget | None = None,
        icon: str = "question",
        rich_text: bool = False,
        wrap: bool = True,
    ) -> bool | None:
        return GMessageBox._create_dialog(
            title,
            message,
            parent,
            [("Yes", True, True), ("No", False, False)],
            icon=icon if icon in ["warning", "error", "information"] else "question",
            rich_text=rich_text,
            wrap=wrap,
        )


def select_directory(
    title: str = "Select Directory", parent: tk.Misc | None = None
) -> str:
    """Opens a directory selection dialog.

    Args:
        title: Dialog window title.
        parent: Optional parent window.

    Returns:
        str: Selected directory path or empty string if canceled.
    """
    return filedialog.askdirectory(title=title, parent=parent)


def select_file(
    title: str = "Select File",
    filetypes: list[tuple[str, str]] | None = None,
    parent: tk.Misc | None = None,
) -> str:
    """Opens a file selection dialog.

    Args:
        title: Dialog window title.
        filetypes: List of file type tuples [(description, pattern)].
        parent: Optional parent window.

    Returns:
        str: Selected file path or empty string if canceled.
    """
    return filedialog.askopenfilename(title=title, filetypes=filetypes, parent=parent)


def select_files(
    title: str = "Select Files",
    filetypes: list[tuple[str, str]] | None = None,
    parent: tk.Misc | None = None,
) -> tuple[str, ...] | list[str]:
    """Opens a file selection dialog that allows multiple file selection.

    Args:
        title: Dialog window title.
        filetypes: List of file type tuples [(description, pattern)].
        parent: Optional parent window.

    Returns:
        List[str]: List of selected file paths or empty list if canceled.
    """
    return filedialog.askopenfilenames(title=title, filetypes=filetypes, parent=parent)


def save_file_dialog(
    title: str = "Save File",
    filetypes: list[tuple[str, str]] | None = None,
    parent: tk.Misc | None = None,
) -> str:
    """Opens a save file dialog.

    Args:
        title: Dialog window title.
        filetypes: List of file type tuples [(description, pattern)].
        parent: Optional parent window.

    Returns:
        str: Selected save path or empty string if canceled.
    """
    return filedialog.asksaveasfilename(title=title, filetypes=filetypes, parent=parent)


def _create_rule_input_dialog(
    parent: tk.Toplevel, title: str, prompt_text: str, initial_value: str = ""
) -> str | None:
    """Create a dialog to get a filter rule from the user.

    Args:
        parent: Parent window widget.
        title: Dialog title.
        prompt_text: Text to display in the dialog.
        initial_value: Initial value for the input field.

    Returns:
        Optional[str]: User input string, or None if canceled.
    """
    entry_var = tk.StringVar(master=parent, value=initial_value)
    result = None

    def on_apply():
        """Handles the apply button click event."""
        nonlocal result
        result = entry_var.get().strip()
        if result:
            input_dialog.destroy()

    input_dialog = tk.Toplevel(parent)
    input_dialog.transient(parent)
    input_dialog.grab_set()
    input_dialog.title(title)
    input_dialog.resizable(False, False)
    input_dialog.configure(background=COLORS["canvas"])

    content_frame = ttk.Frame(input_dialog, style="Surface.TFrame", padding=12)
    content_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

    ttk.Label(content_frame, text=prompt_text, style="Card.TLabel").pack(
        anchor=tk.W, pady=(0, 6)
    )

    entry = ttk.Entry(content_frame, textvariable=entry_var, width=40)
    entry.pack(fill=tk.X)
    entry.focus_set()
    entry.select_range(0, "end")
    entry.bind("<Return>", lambda e: on_apply())

    button_frame = ttk.Frame(
        input_dialog, style="Surface.TFrame", padding=(12, 0, 12, 12)
    )
    button_frame.pack(side=tk.BOTTOM, fill=tk.X)

    btn_container = ttk.Frame(button_frame, style="Surface.TFrame")
    btn_container.pack(anchor=tk.CENTER)

    create_styled_button(btn_container, "Apply", on_apply).pack(side=tk.LEFT, padx=5)
    create_styled_button(btn_container, "Cancel", input_dialog.destroy).pack(
        side=tk.LEFT, padx=5
    )

    input_dialog.update_idletasks()
    center_dialog(parent, input_dialog)
    input_dialog.wait_window()
    return result


# ==============================================================================
# Main Window and Options Dialog


class BundlerGUI:
    """Main application window for Source Code Bundler."""

    def __init__(self, root: tk.Tk, config: dict) -> None:
        self.root = root
        self.config = config
        configure_styles(root)
        self.root.title("Source Code Bundler")
        self._apply_initial_geometry()

        self.current_mode = "merge"
        self.mode_state: dict[str, dict] = {
            "merge": {"source": "", "destination": "", "source_files": []},
            "split": {"source": "", "destination": ""},
            "patch": {"source": "", "destination": ""},
        }

        self.merge_source_history = list(config.get("merge_source_history", []))[:10]
        self.merge_dest_history = list(config.get("merge_dest_history", []))[:10]
        self.split_source_history = list(config.get("split_source_history", []))[:10]
        self.split_dest_history = list(config.get("split_dest_history", []))[:10]
        self.patch_source_history = list(config.get("patch_source_history", []))[:10]
        self.patch_dest_history = list(config.get("patch_dest_history", []))[:10]

        for mode in ("merge", "split", "patch"):
            source_hist, dest_hist = self._history_for_mode(mode)
            if source_hist:
                self.mode_state[mode]["source"] = source_hist[0]
            if dest_hist:
                self.mode_state[mode]["destination"] = dest_hist[0]

        self.extension_vars = {
            ext: tk.BooleanVar(value=config.get("extensions", {}).get(ext, True))
            for ext in DEFAULT_EXTENSIONS
        }
        self.overwrite_mode = tk.BooleanVar(value=config.get("overwrite_mode", False))
        self.source_files_mode = tk.BooleanVar(
            value=config.get("source_files_mode", False)
        )
        self.filter_rules = _dedupe_filter_rules(
            [f.copy() for f in config.get("filters", [])]
        )

        self.source_var = tk.StringVar()
        self.dest_var = tk.StringVar()
        self.operation_mode = tk.StringVar(value=self.current_mode)
        self.progress_var = tk.DoubleVar(value=0)
        self.status_var = tk.StringVar(value="Ready")
        self.summary_var = tk.StringVar(value="")
        self.progress_label_var = tk.StringVar(value="Idle")

        self.operation_running = False
        self.worker_thread: threading.Thread | None = None
        self.progress_queue: Queue = Queue()
        self.cancel_event = threading.Event()
        self._operation_source = ""

        self.recent_projects = [
            str(path) for path in config.get("recent_projects", [])[:10]
        ]
        self.recent_menu: tk.Menu | None = None
        self._filetypes = [
            (f"{ext} files", f"*{ext}") for ext in DEFAULT_EXTENSIONS
        ] + [("Text files", "*.txt"), ("All files", "*.*")]

        self.build_ui()
        self.build_menu()
        self.bind_shortcuts()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.source_var.trace_add("write", self._on_source_var_change)
        self.dest_var.trace_add("write", self._on_dest_var_change)
        self.source_var.set(self.mode_state[self.current_mode]["source"])
        self.dest_var.set(self.mode_state[self.current_mode]["destination"])
        self.update_mode_ui()
        self.validate_inputs()

    # ------------------------------------------------------------------
    # Setup helpers

    def _apply_initial_geometry(self) -> None:
        geometry = self.config.get("geometry")
        if geometry:
            self.root.geometry(geometry)
        else:
            width, height = 800, 700
            screen_width = self.root.winfo_screenwidth()
            screen_height = self.root.winfo_screenheight()
            x = (screen_width - width) // 2
            y = (screen_height - height) // 2
            self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(720, 560)

    def _history_for_mode(self, mode: str) -> tuple[list[str], list[str]]:
        if mode == "split":
            return self.split_source_history, self.split_dest_history
        if mode == "patch":
            return self.patch_source_history, self.patch_dest_history
        return self.merge_source_history, self.merge_dest_history

    def build_ui(self) -> None:
        main = ttk.Frame(self.root, style="App.TFrame", padding=16)
        main.pack(fill=tk.BOTH, expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(2, weight=1)

        header = ttk.Frame(main, style="App.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        ttk.Label(header, text="Source Code Bundler", style="Header.TLabel").pack(
            anchor="w"
        )
        ttk.Label(
            header,
            text="Merge, split, and patch source bundles with a clean workflow.",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 0))

        mode_card = ttk.Frame(main, style="Card.TFrame", padding=12)
        mode_card.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        mode_card.columnconfigure(0, weight=1)

        mode_row = ttk.Frame(mode_card, style="Surface.TFrame")
        mode_row.grid(row=1, column=0, sticky="w")
        self.mode_buttons = []
        for value, label in (
            ("merge", "Merge"),
            ("split", "Split"),
            ("patch", "Patch"),
        ):
            mode_button = GRadioButton(
                mode_row,
                text=label,
                value=value,
                variable=self.operation_mode,
                command=self.on_mode_change,
            )
            mode_button.pack(side=tk.LEFT, padx=(0, 8))
            self.mode_buttons.append(mode_button)

        options_row = ttk.Frame(mode_card, style="Surface.TFrame")
        options_row.grid(row=2, column=0, sticky="w", pady=(10, 0))
        self.source_files_check = ttk.Checkbutton(
            options_row,
            text="Source Files Mode",
            variable=self.source_files_mode,
            command=self.on_source_files_toggle,
        )
        self.source_files_check.pack(side=tk.LEFT, padx=(0, 16))
        self.overwrite_check = ttk.Checkbutton(
            options_row,
            text="Overwrite existing files",
            variable=self.overwrite_mode,
        )
        self.overwrite_check.pack(side=tk.LEFT)

        paths_card = ttk.Frame(main, style="Card.TFrame", padding=12)
        paths_card.grid(row=2, column=0, sticky="nsew", pady=(0, 12))
        paths_card.columnconfigure(0, weight=1)
        paths_card.rowconfigure(1, weight=0)
        self.paths_card = paths_card

        self.source_row = ttk.Frame(paths_card, style="Surface.TFrame")
        self.source_row.grid(row=0, column=0, sticky="new", pady=(0, 10))
        self.source_row.columnconfigure(1, weight=1)
        self.source_label = ttk.Label(
            self.source_row,
            text="Source Directory:",
            style="Card.TLabel",
            width=FIELD_LABEL_WIDTH,
            anchor="e",
        )
        self.source_label.grid(row=0, column=0, sticky="e", padx=(0, 8))
        self.source_entry = ttk.Combobox(
            self.source_row,
            textvariable=self.source_var,
            values=self.merge_source_history,
        )
        self.source_entry.grid(row=0, column=1, sticky="ew")
        self.source_button = ChamferButton(
            self.source_row,
            text="Browse",
            command=self.select_source,
            cursor="hand2",
            width=BUTTON_WIDTH,
        )
        self.source_button.grid(row=0, column=2, padx=(8, 0))

        self.files_panel = ttk.Frame(paths_card, style="Surface.TFrame")
        self.files_panel.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        files_header = ttk.Frame(self.files_panel, style="Surface.TFrame")
        files_header.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(files_header, text="Source Files", style="Section.TLabel").pack(
            side=tk.LEFT
        )
        self.file_count_label = ttk.Label(
            files_header, text="0 files selected", style="Muted.TLabel"
        )
        self.file_count_label.pack(side=tk.RIGHT)

        files_buttons = ttk.Frame(self.files_panel, style="Surface.TFrame")
        files_buttons.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))
        self.add_files_button = ChamferButton(
            files_buttons,
            text="Add",
            command=self.add_source_files,
            cursor="hand2",
            width=BUTTON_WIDTH,
        )
        self.add_files_button.pack(side=tk.LEFT)
        self.remove_files_button = ChamferButton(
            files_buttons,
            text="Remove",
            command=self.remove_selected_files,
            cursor="",
            state="disabled",
            width=BUTTON_WIDTH,
        )
        self.remove_files_button.pack(side=tk.LEFT, padx=(8, 0))
        self.clear_files_button = ChamferButton(
            files_buttons,
            text="Clear",
            command=self.clear_source_files,
            cursor="",
            style="Danger.TButton",
            state="disabled",
            width=BUTTON_WIDTH,
        )
        self.clear_files_button.pack(side=tk.LEFT, padx=(8, 0))

        files_tree_frame = ttk.Frame(self.files_panel, style="Surface.TFrame")
        files_tree_frame.pack(fill=tk.BOTH, expand=True)
        self.files_tree = ttk.Treeview(
            files_tree_frame,
            columns=("file", "folder"),
            show="headings",
            selectmode="extended",
            height=6,
        )
        self.files_tree.heading("file", text="File")
        self.files_tree.heading("folder", text="Folder")
        self.files_tree.column("file", width=200, anchor="w")
        self.files_tree.column("folder", width=420, anchor="w")
        self.files_tree.tag_configure("odd", background=COLORS["surface"])
        self.files_tree.tag_configure("even", background=COLORS["surface_alt"])
        files_scroll = ttk.Scrollbar(
            files_tree_frame, orient="vertical", command=self.files_tree.yview
        )
        self.files_tree.configure(yscrollcommand=files_scroll.set)
        self.files_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        files_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.files_tree.bind(
            "<<TreeviewSelect>>", lambda _e: self._update_file_buttons()
        )

        self.destination_row = ttk.Frame(paths_card, style="Surface.TFrame")
        self.destination_row.grid(row=2, column=0, sticky="ew")
        self.destination_row.columnconfigure(1, weight=1)
        self.destination_label = ttk.Label(
            self.destination_row,
            text="Output File:",
            style="Card.TLabel",
            width=FIELD_LABEL_WIDTH,
            anchor="e",
        )
        self.destination_label.grid(row=0, column=0, sticky="e", padx=(0, 8))
        self.destination_entry = ttk.Combobox(
            self.destination_row,
            textvariable=self.dest_var,
            values=self.merge_dest_history,
        )
        self.destination_entry.grid(row=0, column=1, sticky="ew")
        self.destination_button = ChamferButton(
            self.destination_row,
            text="Select",
            command=self.select_destination,
            cursor="hand2",
            width=BUTTON_WIDTH,
        )
        self.destination_button.grid(row=0, column=2, padx=(8, 0))

        progress_card = self.progress_card = ttk.Frame(
            main, style="Card.TFrame", padding=12
        )
        progress_card.grid(row=3, column=0, sticky="ew", pady=(0, 12))
        progress_card.columnconfigure(0, weight=1)
        self.progress_bar = ttk.Progressbar(
            progress_card,
            variable=self.progress_var,
            maximum=100,
            style="Horizontal.TProgressbar",
        )
        self.progress_bar.grid(row=0, column=0, sticky="ew")
        ttk.Label(
            progress_card,
            textvariable=self.progress_label_var,
            style="Muted.TLabel",
        ).grid(row=0, column=1, padx=(10, 0))

        progress_card.grid_remove()

        actions = ttk.Frame(main, style="App.TFrame")
        actions.grid(row=4, column=0, sticky="ew", pady=(0, 12))
        actions.columnconfigure(0, weight=1)
        self.execute_button = ChamferButton(
            actions,
            text="Merge",
            command=self.start_operation,
            style="Accent.TButton",
            cursor="hand2",
            width=BUTTON_WIDTH,
        )
        self.execute_button.grid(row=0, column=2, padx=(8, 0))
        right_actions = ttk.Frame(actions, style="App.TFrame")
        right_actions.grid(row=0, column=1, sticky="e")
        self.options_button = ChamferButton(
            right_actions,
            text="Options",
            command=self.show_options,
            cursor="hand2",
            width=BUTTON_WIDTH,
        )
        self.options_button.pack(side=tk.LEFT, padx=(0, 8))
        self.cancel_button = ChamferButton(
            right_actions,
            text="Cancel",
            command=self.cancel_operation,
            cursor="",
            state="disabled",
            width=BUTTON_WIDTH,
        )
        self.cancel_button.pack(side=tk.LEFT)

        status_bar = ttk.Frame(main, style="StatusBar.TFrame", padding=(12, 8))
        status_bar.grid(row=5, column=0, sticky="ew")
        status_bar.columnconfigure(1, weight=1)
        self.status_dot = ttk.Label(status_bar, text="●", style="Status.TLabel")
        self.status_dot.grid(row=0, column=0, padx=(0, 8))
        self.status_label = ttk.Label(
            status_bar, textvariable=self.status_var, style="Status.TLabel"
        )
        self.status_label.grid(row=0, column=1, sticky="w")
        self.summary_label = ttk.Label(
            status_bar, textvariable=self.summary_var, style="Muted.TLabel"
        )
        self.summary_label.grid(row=0, column=2, sticky="e")

    def build_menu(self) -> None:
        menubar = tk.Menu(self.root)
        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(
            label="Open Project…", accelerator="Ctrl+O", command=self.open_project
        )
        file_menu.add_command(
            label="Save Project…", accelerator="Ctrl+S", command=self.save_project
        )
        self.recent_menu = tk.Menu(
            file_menu, tearoff=0, postcommand=self._rebuild_recent_menu
        )
        file_menu.add_cascade(label="Recent Projects", menu=self.recent_menu)
        file_menu.add_command(label="Clear History", command=self.clear_history)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", accelerator="Ctrl+Q", command=self.on_close)
        menubar.add_cascade(label="File", menu=file_menu)

        tools_menu = tk.Menu(menubar, tearoff=0)
        tools_menu.add_command(label="Options…", command=self.show_options)
        menubar.add_cascade(label="Tools", menu=tools_menu)

        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(
            label="Bundle Format Guide", command=self.show_format_guide
        )
        help_menu.add_command(label="About", command=self.show_about)
        menubar.add_cascade(label="Help", menu=help_menu)

        self.root.config(menu=menubar)

    def bind_shortcuts(self) -> None:
        self.root.bind("<Control-o>", lambda _e: self.open_project())
        self.root.bind("<Control-s>", lambda _e: self.save_project())
        self.root.bind("<F5>", lambda _e: self.start_operation())
        self.root.bind("<Control-q>", lambda _e: self.on_close())
        self.root.bind(
            "<Escape>",
            lambda _e: self.cancel_operation() if self.operation_running else None,
        )

    # ------------------------------------------------------------------
    # Mode and path state

    def _on_source_var_change(self, *_args) -> None:
        if self.current_mode in self.mode_state:
            self.mode_state[self.current_mode]["source"] = self.source_var.get()
        self.validate_inputs()

    def _on_dest_var_change(self, *_args) -> None:
        if self.current_mode in self.mode_state:
            self.mode_state[self.current_mode]["destination"] = self.dest_var.get()
        self.validate_inputs()

    def _save_current_paths_to_mode_state(self) -> None:
        state = self.mode_state[self.current_mode]
        state["source"] = self.source_var.get()
        state["destination"] = self.dest_var.get()

    def on_mode_change(self) -> None:
        new_mode = self.operation_mode.get()
        if new_mode == self.current_mode:
            return
        self._save_current_paths_to_mode_state()
        self.current_mode = new_mode
        state = self.mode_state[new_mode]
        self.source_var.set(state.get("source", ""))
        self.dest_var.set(state.get("destination", ""))
        self.update_mode_ui()

    def on_source_files_toggle(self) -> None:
        self.update_mode_ui()
        self.validate_inputs()

    def update_mode_ui(self) -> None:
        mode = self.current_mode
        source_hist, dest_hist = self._history_for_mode(mode)
        self.source_entry["values"] = source_hist
        self.destination_entry["values"] = dest_hist

        if mode == "split":
            self.source_label.config(text="Source File:")
            self.destination_label.config(text="Output Directory:")
            self.destination_button.config(text="Select")
            self.execute_button.config(text="Split")
            self.overwrite_check.config(state="normal")
            self.source_files_check.config(state="disabled")
        elif mode == "patch":
            self.source_label.config(text="Patch File:")
            self.destination_label.config(text="Target Directory:")
            self.destination_button.config(text="Select")
            self.execute_button.config(text="Patch")
            self.overwrite_check.config(state="disabled")
            self.source_files_check.config(state="disabled")
        else:
            self.source_label.config(text="Source Directory:")
            self.destination_label.config(text="Output File:")
            self.destination_button.config(text="Select")
            self.execute_button.config(text="Merge")
            self.overwrite_check.config(state="disabled")
            self.source_files_check.config(state="normal")

        if mode == "merge" and self.source_files_mode.get():
            self.source_row.grid_remove()
            self.files_panel.grid()
            self.paths_card.rowconfigure(1, weight=1)
            self.refresh_files_tree()
        else:
            self.files_panel.grid_remove()
            self.source_row.grid()
            self.paths_card.rowconfigure(1, weight=0)

        self._update_summary()

    # ------------------------------------------------------------------
    # Source file list

    def refresh_files_tree(self) -> None:
        files = self.mode_state["merge"]["source_files"]
        for item in self.files_tree.get_children():
            self.files_tree.delete(item)
        for index, path in enumerate(files):
            tag = "odd" if index % 2 == 0 else "even"
            self.files_tree.insert(
                "",
                "end",
                values=(os.path.basename(path), os.path.dirname(path)),
                tags=(tag,),
            )
        count = len(files)
        if count == 0:
            self.file_count_label.config(text="No files selected — click Add")
        else:
            suffix = "file" if count == 1 else "files"
            self.file_count_label.config(text=f"{count} {suffix} selected")
        self._update_file_buttons()

    def _update_file_buttons(self) -> None:
        files = self.mode_state["merge"]["source_files"]
        has_selection = bool(self.files_tree.selection())
        _set_button_enabled(self.remove_files_button, has_selection)
        _set_button_enabled(self.clear_files_button, bool(files))

    def add_source_files(self) -> None:
        selected = select_files(
            "Select Source Files", self._filetypes, parent=self.root
        )
        if not selected:
            return
        files = self.mode_state["merge"]["source_files"]
        existing = set(files)
        for path in selected:
            if path and path not in existing:
                files.append(path)
                existing.add(path)
        self.refresh_files_tree()
        self.validate_inputs()

    def remove_selected_files(self) -> None:
        selected = self.files_tree.selection()
        if not selected:
            return
        indices = sorted(
            (self.files_tree.index(item) for item in selected), reverse=True
        )
        files = self.mode_state["merge"]["source_files"]
        for index in indices:
            if 0 <= index < len(files):
                del files[index]
        self.refresh_files_tree()
        self.validate_inputs()

    def clear_source_files(self) -> None:
        self.mode_state["merge"]["source_files"].clear()
        self.refresh_files_tree()
        self.validate_inputs()

    # ------------------------------------------------------------------
    # Validation and status

    def validate_inputs(self) -> bool:
        if self.operation_running:
            return False

        mode = self.current_mode
        source = self.source_var.get().strip()
        dest = self.dest_var.get().strip()
        valid = False
        message = ""
        level = "info"

        if mode == "merge":
            if self.source_files_mode.get():
                files = self.mode_state["merge"]["source_files"]
                if not files:
                    message = "Add one or more source files to begin."
                elif not all(os.path.isfile(path) for path in files):
                    message = "One or more selected files no longer exist."
                    level = "warning"
                elif not dest:
                    message = "Select an output file."
                else:
                    valid = True
                    message = "Ready to merge selected files."
            elif not source:
                message = "Select a source directory."
            elif not Path(source).is_dir():
                message = "Source directory does not exist."
                level = "warning"
            elif not any(var.get() for var in self.extension_vars.values()):
                message = "Enable at least one file extension."
                level = "warning"
            elif not dest:
                message = "Choose an output file."
            else:
                valid = True
                message = "Ready to merge the source directory."
        elif mode == "split":
            if not source:
                message = "Select a bundled source file."
            elif not Path(source).is_file():
                message = "Source file does not exist."
                level = "warning"
            elif not dest:
                message = "Choose an output directory."
            else:
                valid = True
                message = "Ready to split the bundle."
        else:
            if not source:
                message = "Select a patch file."
            elif not Path(source).is_file():
                message = "Patch file does not exist."
                level = "warning"
            elif not dest:
                message = "Choose a target directory."
            else:
                valid = True
                message = "Ready to apply the patch."

        _set_button_enabled(self.execute_button, valid)
        self._set_status(message, "info" if valid else level)
        return valid

    def _set_status(self, message: str, level: str = "info") -> None:
        self.status_var.set(message)
        colors = {
            "info": COLORS["text_muted"],
            "success": COLORS["success"],
            "warning": COLORS["warning"],
            "error": COLORS["danger"],
        }
        self.status_dot.configure(foreground=colors.get(level, colors["info"]))

    def _update_summary(self) -> None:
        active_extensions = sum(1 for var in self.extension_vars.values() if var.get())
        active_filters = sum(
            1 for rule in self.filter_rules if rule.get("active", True)
        )
        self.summary_var.set(
            f"{active_extensions} extensions · {active_filters} filters"
        )

    def _update_progress(self, current: int, total: int) -> None:
        if total > 0:
            percent = (current / total) * 100
            self.progress_var.set(percent)
            self.progress_label_var.set(f"{percent:.0f}%")
            self._set_status("Working…", "info")

    def _set_controls_enabled(self, enabled: bool) -> None:
        widgets = [
            self.execute_button,
            self.options_button,
            self.source_entry,
            self.destination_entry,
            self.source_button,
            self.destination_button,
            self.source_files_check,
            self.overwrite_check,
            self.add_files_button,
            self.remove_files_button,
            self.clear_files_button,
            self.files_tree,
            *self.mode_buttons,
        ]
        for widget in widgets:
            if isinstance(widget, (ChamferButton, ttk.Radiobutton)):
                _set_button_enabled(widget, enabled)
            else:
                widget.state(["!disabled"] if enabled else ["disabled"])
        _set_button_enabled(self.cancel_button, False)
        if enabled:
            self.update_mode_ui()
            self._update_file_buttons()
            self.validate_inputs()

    # ------------------------------------------------------------------
    # File selectors

    def select_source(self) -> None:
        if self.current_mode == "patch":
            selected = select_file(
                "Select Patch File",
                [("Patch files", "*.patch *.diff"), ("All files", "*.*")],
                parent=self.root,
            )
        elif self.current_mode == "split":
            selected = select_file(
                "Select Bundled Source File", self._filetypes, parent=self.root
            )
        else:
            selected = select_directory("Select Source Directory", parent=self.root)
        if selected:
            self.source_var.set(selected)

    def select_destination(self) -> None:
        if self.current_mode in ("split", "patch"):
            title = (
                "Select Output Directory"
                if self.current_mode == "split"
                else "Select Target Directory"
            )
            selected = select_directory(title, parent=self.root)
        else:
            selected = save_file_dialog(
                "Save Bundled Output", self._filetypes, parent=self.root
            )
        if selected:
            self.dest_var.set(selected)

    # ------------------------------------------------------------------
    # Operations

    def start_operation(self) -> None:
        if self.operation_running or not self.validate_inputs():
            return

        mode = self.current_mode
        src = self.source_var.get().strip()
        dst = self.dest_var.get().strip()
        current_overwrite = self.overwrite_mode.get()
        current_filters = [f.copy() for f in self.filter_rules]
        source_files = list(self.mode_state["merge"]["source_files"])
        active_extensions = [
            ext for ext, var in self.extension_vars.items() if var.get()
        ]
        source_files_mode = self.source_files_mode.get()
        self._operation_source = (
            ";".join(source_files) if mode == "merge" and source_files_mode else src
        )

        self.operation_running = True
        self.cancel_event.clear()
        self.progress_var.set(0)
        self.progress_label_var.set("0%")
        self._set_controls_enabled(False)
        _set_button_enabled(self.cancel_button, True)
        self._set_status("Starting operation…", "info")
        self.progress_queue = Queue()
        cancel_check = self.cancel_event.is_set
        warnings: list[str] = []

        def warning_callback(message: str) -> None:
            warnings.append(message)

        def progress_callback(current: int, total: int) -> None:
            if self.cancel_event.is_set():
                raise OperationCancelled()
            self.progress_queue.put(("progress", current, total))

        self.progress_card.grid()

        def worker() -> None:
            try:
                result: OperationResult | None = None
                if mode == "split":
                    result = split_source_code(
                        src,
                        dst,
                        overwrite=current_overwrite,
                        filters=current_filters,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                        warning_callback=warning_callback,
                    )
                elif mode == "patch":
                    result = apply_patch(
                        src,
                        dst,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                    )
                elif source_files_mode:
                    result = merge_source_files(
                        source_files,
                        dst,
                        extensions=None,
                        filters=current_filters,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                        skip_hidden=False,
                        warning_callback=warning_callback,
                    )
                else:
                    result = merge_source_folder(
                        src,
                        dst,
                        extensions=active_extensions,
                        filters=current_filters,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                        skip_hidden=True,
                        warning_callback=warning_callback,
                    )
                self.progress_queue.put(("done", mode, dst, result, list(warnings)))
            except OperationCancelled:
                self.progress_queue.put(("cancelled",))
            except Exception as error:  # noqa: BLE001
                self.progress_queue.put(("error", error))

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()
        self.root.after(50, self._poll_operation)

    def _poll_operation(self) -> None:
        while True:
            try:
                message = self.progress_queue.get_nowait()
            except Empty:
                break

            kind = message[0]
            if kind == "progress":
                _, current, total = message
                self._update_progress(current, total)
            elif kind == "done":
                _, done_mode, done_dst, result, warnings = message
                self._record_history(done_mode, self._operation_source, done_dst)
                self._finish_operation()
                if done_mode == "split":
                    files_count = result.files_processed if result else 0
                    summary = (
                        f"Successfully split source code into:\n{done_dst}\n\n"
                        f"Files: {files_count}"
                    )
                elif done_mode == "patch":
                    summary = "Patch applied successfully."
                else:
                    token_estimate = result.token_estimate if result else 0
                    files_count = result.files_processed if result else 0
                    summary = (
                        f"Successfully bundled source code into:\n{done_dst}\n\n"
                        f"Files: {files_count}\n"
                        f"Tokens: {token_estimate}"
                    )
                if warnings:
                    summary += "\n\nWarnings:\n" + "\n".join(warnings[:10])
                    if len(warnings) > 10:
                        summary += f"\n... ({len(warnings) - 10} more)"
                self._set_status("Operation completed.", "success")
                self._show_completion("Operation Complete", summary, done_dst)
                return
            elif kind == "cancelled":
                self._finish_operation()
                self._set_status("Operation cancelled.", "warning")
                GMessageBox.showwarning(
                    "Cancelled", "The operation was cancelled.", parent=self.root
                )
                return
            elif kind == "error":
                _, error = message
                self._finish_operation()
                self._set_status("Operation failed.", "error")
                GMessageBox.showerror("Operation Failed", str(error), parent=self.root)
                return

        if (self.worker_thread and self.worker_thread.is_alive()) or (
            not self.progress_queue.empty()
        ):
            self.root.after(50, self._poll_operation)
        elif self.operation_running:
            self._finish_operation()
            self._set_status("Operation finished.", "info")

    def _finish_operation(self) -> None:
        self.progress_card.grid_remove()
        self.operation_running = False
        self.cancel_event.clear()
        self.progress_var.set(0)
        self.progress_label_var.set("Idle")
        self._set_controls_enabled(True)

    def cancel_operation(self) -> None:
        if not self.operation_running:
            return
        self.cancel_event.set()
        _set_button_enabled(self.cancel_button, False)
        self._set_status("Cancelling operation…", "warning")

    def _record_history(self, mode: str, src: str, dst: str) -> None:
        if not src or not dst:
            return
        source_hist, dest_hist = self._history_for_mode(mode)
        if src in source_hist:
            source_hist.remove(src)
        source_hist.insert(0, src)
        del source_hist[10:]
        if dst in dest_hist:
            dest_hist.remove(dst)
        dest_hist.insert(0, dst)
        del dest_hist[10:]

    def _show_completion(self, title: str, message: str, output_path: str) -> None:
        def copy_path() -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(output_path)
            self._set_status("Path copied to clipboard.", "success")

        def open_folder() -> None:
            _open_path(output_path)

        GMessageBox._create_dialog(
            title,
            message,
            parent=self.root,
            buttons=[
                ("Copy", "copy", False),
                ("Open", "open", False),
                ("OK", None, True),
            ],
            icon="information",
            extra_actions={"copy": copy_path, "open": open_folder},
        )

    # ------------------------------------------------------------------
    # Options, projects, menus, and shutdown

    def show_options(self) -> None:
        if self.operation_running:
            return
        dialog = OptionsDialog(self)
        self.root.wait_window(dialog)

    def on_options_applied(self) -> None:
        self._update_summary()
        self.validate_inputs()

    def _add_recent_project(self, filename: str) -> None:
        if filename in self.recent_projects:
            self.recent_projects.remove(filename)
        self.recent_projects.insert(0, filename)
        del self.recent_projects[10:]

    def _rebuild_recent_menu(self) -> None:
        if self.recent_menu is None:
            return
        self.recent_menu.delete(0, tk.END)
        existing = [path for path in self.recent_projects if os.path.exists(path)]
        self.recent_projects = existing
        if not existing:
            self.recent_menu.add_command(label="No recent projects", state="disabled")
            return
        for path in existing:
            label = f"{os.path.basename(path)} — {os.path.dirname(path)}"
            self.recent_menu.add_command(
                label=label,
                command=lambda p=path: self.open_project_file(p),
            )
        self.recent_menu.add_separator()
        self.recent_menu.add_command(
            label="Clear Recent", command=self.clear_recent_projects
        )

    def clear_recent_projects(self) -> None:
        self.recent_projects.clear()
        self._set_status("Recent projects cleared.", "info")

    def clear_history(self) -> None:
        for history in (
            self.merge_source_history,
            self.merge_dest_history,
            self.split_source_history,
            self.split_dest_history,
            self.patch_source_history,
            self.patch_dest_history,
        ):
            history.clear()
        self.update_mode_ui()
        self._set_status("History cleared.", "info")

    def open_project(self) -> None:
        filename = select_file(
            "Open Project File",
            [("JSON files", "*.json"), ("All files", "*.*")],
            parent=self.root,
        )
        if filename:
            self.open_project_file(filename)

    def open_project_file(self, filename: str) -> None:
        try:
            with open(filename, "r", encoding="utf-8") as f:
                project_config = json.load(f)
            self._apply_project_config(project_config)
        except Exception as e:  # noqa: BLE001
            GMessageBox.showerror(
                "Error", f"Failed to open project file:\n{e}", parent=self.root
            )
            return
        self._add_recent_project(filename)
        self._set_status("Project loaded.", "success")

    def _apply_project_config(self, project_config: dict) -> None:
        if not isinstance(project_config, dict):
            raise TypeError("Project file does not contain a JSON object.")

        if "extensions" in project_config:
            for ext in DEFAULT_EXTENSIONS:
                self.extension_vars[ext].set(
                    bool(project_config["extensions"].get(ext, True))
                )

        if "filters" in project_config:
            self.filter_rules = _dedupe_filter_rules(
                [f.copy() for f in project_config["filters"]]
            )

        if "overwrite_mode" in project_config:
            self.overwrite_mode.set(bool(project_config["overwrite_mode"]))
        if "source_files_mode" in project_config:
            self.source_files_mode.set(bool(project_config["source_files_mode"]))
        if "source_files" in project_config and isinstance(
            project_config["source_files"], list
        ):
            self.mode_state["merge"]["source_files"] = [
                str(path) for path in project_config["source_files"]
            ]

        history_mapping = {
            "merge_source_history": self.merge_source_history,
            "merge_dest_history": self.merge_dest_history,
            "split_source_history": self.split_source_history,
            "split_dest_history": self.split_dest_history,
            "patch_source_history": self.patch_source_history,
            "patch_dest_history": self.patch_dest_history,
        }
        for key, target in history_mapping.items():
            value = project_config.get(key)
            if isinstance(value, list):
                target[:] = [str(item) for item in value[:10]]

        mode = project_config.get("operation_mode", self.current_mode)
        if mode not in ("merge", "split", "patch"):
            mode = "merge"

        self.operation_mode.set(mode)
        self.current_mode = mode

        for mode_name in ("merge", "split", "patch"):
            source_hist, dest_hist = self._history_for_mode(mode_name)
            state = self.mode_state[mode_name]
            state["source"] = source_hist[0] if source_hist else ""
            state["destination"] = dest_hist[0] if dest_hist else ""

        source_value = project_config.get("source")
        dest_value = project_config.get("destination")
        if not source_value:
            source_value = next(
                (
                    hist[0]
                    for hist in (
                        self.merge_source_history,
                        self.split_source_history,
                        self.patch_source_history,
                    )
                    if hist
                ),
                "",
            )
        if not dest_value:
            dest_value = next(
                (
                    hist[0]
                    for hist in (
                        self.merge_dest_history,
                        self.split_dest_history,
                        self.patch_dest_history,
                    )
                    if hist
                ),
                "",
            )

        state = self.mode_state[mode]
        state["source"] = source_value or ""
        state["destination"] = dest_value or ""
        self.source_var.set(state["source"])
        self.dest_var.set(state["destination"])
        self.update_mode_ui()
        self._update_summary()

    def save_project(self) -> None:
        filename = filedialog.asksaveasfilename(
            parent=self.root,
            title="Save Project File",
            defaultextension="json",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not filename:
            return
        if not filename.lower().endswith(".json"):
            filename += ".json"

        try:
            self._save_current_paths_to_mode_state()
            project_config = {
                "operation_mode": self.current_mode,
                "source": self.source_var.get(),
                "destination": self.dest_var.get(),
                "source_files_mode": self.source_files_mode.get(),
                "source_files": list(self.mode_state["merge"]["source_files"]),
                "extensions": {
                    ext: var.get() for ext, var in self.extension_vars.items()
                },
                "filters": [f.copy() for f in self.filter_rules],
                "overwrite_mode": self.overwrite_mode.get(),
                "merge_source_history": list(self.merge_source_history),
                "merge_dest_history": list(self.merge_dest_history),
                "split_source_history": list(self.split_source_history),
                "split_dest_history": list(self.split_dest_history),
                "patch_source_history": list(self.patch_source_history),
                "patch_dest_history": list(self.patch_dest_history),
            }
            with open(filename, "w", encoding="utf-8") as f:
                json.dump(project_config, f, indent=4)
            self._add_recent_project(filename)
            GMessageBox.showinfo(
                "Success", "Project file saved successfully!", parent=self.root
            )
        except Exception as e:  # noqa: BLE001
            GMessageBox.showerror(
                "Error", f"Failed to save project file:\n{e}", parent=self.root
            )

    def show_about(self) -> None:
        GMessageBox.showinfo(
            "About",
            f"Source Code Bundler\nVersion {VERSION}\n\n"
            "Merge and split source code bundles.",
            parent=self.root,
        )

    def show_format_guide(self) -> None:
        GMessageBox.showinfo(
            "Bundle Format Guide",
            "\n".join(BUNDLE_HEADER_LINES),
            parent=self.root,
            text_width=78,
            wrap=False,
            monospace=True,
        )

    def on_close(self) -> None:
        if self.operation_running:
            if not GMessageBox.askyesno(
                "Exit",
                "An operation is still running. Cancel it and exit?",
                parent=self.root,
                icon="warning",
            ):
                return
            self.cancel_operation()
            if self.worker_thread is not None:
                self.worker_thread.join(timeout=3.0)
        self._save_current_paths_to_mode_state()
        config = self.config
        config["geometry"] = self.root.geometry()
        config["extensions"] = {
            ext: var.get() for ext, var in self.extension_vars.items()
        }
        config["overwrite_mode"] = self.overwrite_mode.get()
        config["source_files_mode"] = self.source_files_mode.get()
        config["merge_source_history"] = list(self.merge_source_history)
        config["merge_dest_history"] = list(self.merge_dest_history)
        config["split_source_history"] = list(self.split_source_history)
        config["split_dest_history"] = list(self.split_dest_history)
        config["patch_source_history"] = list(self.patch_source_history)
        config["patch_dest_history"] = list(self.patch_dest_history)
        config["filters"] = [f.copy() for f in self.filter_rules]
        config["recent_projects"] = list(self.recent_projects)
        save_config(config)
        self.root.destroy()


_ToplevelBase = tk.Toplevel if tk is not None else object


class OptionsDialog(_ToplevelBase):
    """Dialog for editing file extensions and filter rules."""

    def __init__(self, parent: BundlerGUI) -> None:
        super().__init__(parent.root)
        self.parent = parent
        self.title("Options")
        self.transient(parent.root)
        self.resizable(False, False)
        self.configure(background=COLORS["canvas"])
        self.local_extension_vars = {
            ext: tk.BooleanVar(master=self, value=parent.extension_vars[ext].get())
            for ext in DEFAULT_EXTENSIONS
        }
        self.local_filter_rules = _dedupe_filter_rules(
            [f.copy() for f in parent.filter_rules]
        )
        self.local_filter_rules.sort(key=lambda x: x.get("rule", "").lower())
        self.build_ui()
        self.refresh_filter_tree()
        self.grab_set()
        center_dialog(parent.root, self)
        self.protocol("WM_DELETE_WINDOW", self.cancel)

    def build_ui(self) -> None:
        main = ttk.Frame(self, style="App.TFrame", padding=16)
        main.pack(fill=tk.BOTH, expand=True)
        notebook = ttk.Notebook(main)
        notebook.pack(fill=tk.BOTH, expand=True)

        ext_tab = ttk.Frame(notebook, style="Surface.TFrame", padding=16)
        notebook.add(ext_tab, text="Extensions")
        ttk.Label(
            ext_tab,
            text="Include these file extensions in directory merges:",
            style="Card.TLabel",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        for index, ext in enumerate(DEFAULT_EXTENSIONS):
            row = index // 2 + 1
            col = index % 2
            ttk.Checkbutton(
                ext_tab,
                text=ext,
                variable=self.local_extension_vars[ext],
            ).grid(row=row, column=col, sticky="w", padx=(0, 24), pady=4)
        ext_tab.columnconfigure(0, weight=1)
        ext_tab.columnconfigure(1, weight=1)

        filters_tab = ttk.Frame(notebook, style="Surface.TFrame", padding=16)
        notebook.add(filters_tab, text="Filters")
        ttk.Label(
            filters_tab,
            text="Glob patterns to exclude (for example: *.log, node_modules).",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 8))

        toolbar = ttk.Frame(filters_tab, style="Surface.TFrame")
        toolbar.pack(fill=tk.X, pady=(0, 8))
        self.add_filter_button = ChamferButton(
            toolbar,
            text="Add",
            command=self.add_filter,
            cursor="hand2",
            width=BUTTON_WIDTH,
        )
        self.add_filter_button.pack(side=tk.LEFT)
        self.edit_filter_button = ChamferButton(
            toolbar,
            text="Edit",
            command=self.edit_filter,
            cursor="",
            state="disabled",
            width=BUTTON_WIDTH,
        )
        self.edit_filter_button.pack(side=tk.LEFT, padx=(8, 0))
        self.remove_filter_button = ChamferButton(
            toolbar,
            text="Remove",
            command=self.remove_filter,
            cursor="",
            state="disabled",
            width=BUTTON_WIDTH,
        )
        self.remove_filter_button.pack(side=tk.LEFT, padx=(8, 0))
        self.toggle_filter_button = ChamferButton(
            toolbar,
            text="Toggle",
            command=self.toggle_selected_filter,
            cursor="",
            state="disabled",
            width=BUTTON_WIDTH,
        )
        self.toggle_filter_button.pack(side=tk.LEFT, padx=(8, 0))

        tree_frame = ttk.Frame(filters_tab, style="Surface.TFrame")
        tree_frame.pack(fill=tk.BOTH, expand=True)
        self.filter_tree = ttk.Treeview(
            tree_frame,
            columns=("check", "rule"),
            show="headings",
            selectmode="browse",
            height=8,
        )
        self.filter_tree.heading("check", text="")
        self.filter_tree.heading("rule", text="Filter Rule")
        self.filter_tree.column("check", width=48, anchor="center", stretch=False)
        self.filter_tree.column("rule", anchor="w", stretch=True)
        self.filter_tree.tag_configure("inactive", foreground=COLORS["text_muted"])
        scrollbar = ttk.Scrollbar(
            tree_frame, orient="vertical", command=self.filter_tree.yview
        )
        self.filter_tree.configure(yscrollcommand=scrollbar.set)
        self.filter_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.filter_tree.bind(
            "<<TreeviewSelect>>", lambda _e: self.update_filter_buttons()
        )
        self.filter_tree.bind("<Button-1>", self.on_filter_click)
        self.filter_tree.bind("<Double-1>", lambda _e: self.edit_filter())

        self.context_menu = tk.Menu(self.filter_tree, tearoff=0)
        self.context_menu.add_command(label="Add…", command=self.add_filter)
        self.context_menu.add_command(label="Edit…", command=self.edit_filter)
        self.context_menu.add_command(
            label="Toggle", command=self.toggle_selected_filter
        )
        self.context_menu.add_command(label="Remove", command=self.remove_filter)
        self.filter_tree.bind("<Button-3>", self.show_filter_context_menu)
        self.filter_tree.bind("<Escape>", lambda _e: self.context_menu.unpost())

        button_frame = ttk.Frame(main, style="App.TFrame")
        button_frame.pack(fill=tk.X, pady=(12, 0))
        ChamferButton(
            button_frame,
            text="Cancel",
            command=self.cancel,
            cursor="hand2",
            width=BUTTON_WIDTH,
        ).pack(side=tk.RIGHT)
        ChamferButton(
            button_frame,
            text="Apply",
            command=self.apply,
            cursor="hand2",
            width=BUTTON_WIDTH,
        ).pack(side=tk.RIGHT, padx=(0, 8))
        ChamferButton(
            button_frame,
            text="OK",
            command=self.ok,
            style="Accent.TButton",
            cursor="hand2",
            width=BUTTON_WIDTH,
        ).pack(side=tk.RIGHT, padx=(0, 8))

    # Filter helpers ----------------------------------------------------

    def refresh_filter_tree(self, select_index: int | None = None) -> None:
        self.local_filter_rules[:] = _dedupe_filter_rules(self.local_filter_rules)
        self.local_filter_rules.sort(key=lambda x: x.get("rule", "").lower())
        for item in self.filter_tree.get_children():
            self.filter_tree.delete(item)
        for rule in self.local_filter_rules:
            active = bool(rule.get("active", True))
            values = (get_checkbox_char(active), rule["rule"])
            tags = () if active else ("inactive",)
            self.filter_tree.insert("", "end", values=values, tags=tags)
        if select_index is not None:
            children = self.filter_tree.get_children()
            if 0 <= select_index < len(children):
                self.filter_tree.selection_set(children[select_index])
                self.filter_tree.see(children[select_index])
        self.update_filter_buttons()

    def update_filter_buttons(self) -> None:
        enabled = bool(self.filter_tree.selection())
        for button in (
            self.edit_filter_button,
            self.remove_filter_button,
            self.toggle_filter_button,
        ):
            _set_button_enabled(button, enabled)

    def selected_filter_index(self) -> int | None:
        selected = self.filter_tree.selection()
        if not selected:
            return None
        return self.filter_tree.index(selected[0])

    def on_filter_click(self, event: tk.Event) -> None:
        region = self.filter_tree.identify_region(event.x, event.y)
        if region != "cell":
            return
        if self.filter_tree.identify_column(event.x) != "#1":
            return
        item_id = self.filter_tree.identify_row(event.y)
        if not item_id:
            return
        self.filter_tree.selection_set(item_id)
        index = self.filter_tree.index(item_id)
        if 0 <= index < len(self.local_filter_rules):
            rule = self.local_filter_rules[index]
            rule["active"] = not rule.get("active", True)
            self.refresh_filter_tree(select_index=index)

    def toggle_selected_filter(self) -> None:
        index = self.selected_filter_index()
        if index is None:
            return
        rule = self.local_filter_rules[index]
        rule["active"] = not rule.get("active", True)
        self.refresh_filter_tree(select_index=index)

    def add_filter(self) -> None:
        rule = _create_rule_input_dialog(
            self,
            "Insert Filter",
            "Enter glob pattern (e.g., node_modules):",
        )
        if not rule:
            return
        normalized = rule.strip()
        if any(
            existing["rule"].lower() == normalized.lower()
            for existing in self.local_filter_rules
        ):
            GMessageBox.showwarning(
                "Duplicate Filter",
                f"Filter rule already exists:\n{normalized}",
                parent=self,
            )
            return
        self.local_filter_rules.append({"rule": normalized, "active": True})
        self.refresh_filter_tree()
        new_index = next(
            (
                index
                for index, existing in enumerate(self.local_filter_rules)
                if existing["rule"].lower() == normalized.lower()
            ),
            None,
        )
        if new_index is not None:
            self.refresh_filter_tree(select_index=new_index)

    def edit_filter(self) -> None:
        index = self.selected_filter_index()
        if index is None:
            return
        old_rule = self.local_filter_rules[index]["rule"]
        new_rule = _create_rule_input_dialog(
            self, "Edit Filter", "Edit filter rule:", old_rule
        )
        if not new_rule:
            return
        normalized = new_rule.strip()
        if any(
            i != index and existing["rule"].lower() == normalized.lower()
            for i, existing in enumerate(self.local_filter_rules)
        ):
            GMessageBox.showwarning(
                "Duplicate Filter",
                f"Filter rule already exists:\n{normalized}",
                parent=self,
            )
            return
        self.local_filter_rules[index]["rule"] = normalized
        self.refresh_filter_tree()
        new_index = next(
            (
                i
                for i, existing in enumerate(self.local_filter_rules)
                if existing["rule"].lower() == normalized.lower()
            ),
            None,
        )
        if new_index is not None:
            self.refresh_filter_tree(select_index=new_index)

    def remove_filter(self) -> None:
        index = self.selected_filter_index()
        if index is None:
            return
        del self.local_filter_rules[index]
        self.refresh_filter_tree()

    def show_filter_context_menu(self, event: tk.Event) -> None:
        item_id = self.filter_tree.identify_row(event.y)
        if item_id:
            self.filter_tree.selection_set(item_id)
        self.update_filter_buttons()
        state = "normal" if item_id else "disabled"
        for label in ("Edit…", "Toggle", "Remove"):
            self.context_menu.entryconfig(label, state=state)
        self.context_menu.post(event.x_root, event.y_root)

    # Dialog actions ----------------------------------------------------

    def apply(self) -> None:
        for ext in DEFAULT_EXTENSIONS:
            self.parent.extension_vars[ext].set(self.local_extension_vars[ext].get())
        self.parent.filter_rules = [rule.copy() for rule in self.local_filter_rules]
        self.parent.on_options_applied()

    def ok(self) -> None:
        self.apply()
        self.destroy()

    def cancel(self) -> None:
        self.destroy()


# ==============================================================================
# Execution Modes


def run_cli() -> int:
    """Parses command-line arguments and executes the requested operation.

    Returns:
        int: Process exit status (0 on success, 1 on failure).
    """
    parser = argparse.ArgumentParser(
        description="Source Code Bundler",
        epilog=(
            "Examples:\n"
            "  python source_code_bundler.py --merge ./src bundle.py\n"
            '  python source_code_bundler.py --merge "a.py;b.py" bundle.py --source-files\n'
            "  python source_code_bundler.py --split bundle.py ./output --overwrite\n"
            "  python source_code_bundler.py --patch changes.patch ./target --strip 2"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {VERSION}",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress informational output",
    )

    group = parser.add_mutually_exclusive_group(required=True)

    group.add_argument(
        "--merge",
        nargs=2,
        metavar=("SOURCE_DIR", "OUTPUT_FILE"),
        help="Merge source files from directory to output file",
    )

    group.add_argument(
        "--split",
        nargs=2,
        metavar=("SOURCE_FILE", "OUTPUT_DIR"),
        help="Split bundled file to output directory",
    )

    group.add_argument(
        "--patch",
        nargs=2,
        metavar=("PATCH_FILE", "TARGET_DIR"),
        help="Apply a patch file to a target directory",
    )

    parser.add_argument(
        "--extensions",
        nargs="+",
        default=None,
        help=(
            "List of file extensions to include. "
            f"Default for folder merge: {' '.join(DEFAULT_EXTENSIONS)}. "
            "Source-files mode accepts all selected files unless this is set."
        ),
    )

    parser.add_argument(
        "--source-files",
        action="store_true",
        help="Interpret the --merge source as semicolon-separated file paths (merge mode only)",
    )

    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing output file (merge and split modes)",
    )

    parser.add_argument(
        "--strip",
        type=int,
        default=0,
        help="Strip leading path components when applying a patch (default: 0)",
    )

    args = parser.parse_args()

    def info(message: str) -> None:
        if not args.quiet:
            print(message)

    if args.source_files and not args.merge:
        print("Error: --source-files can only be used with --merge.")
        return 1

    if args.merge:
        source, output = args.merge
        output_path = Path(output)
        if output_path.exists() and not args.overwrite:
            print(
                f"Error: Output file already exists: {output}. "
                "Use --overwrite to replace it."
            )
            return 1
        info(f"Merging files from '{source}' to '{output}'...")
        try:
            if args.source_files:
                extensions = _normalize_extensions(args.extensions)
                result = merge_source_files(
                    source.split(";"),
                    output,
                    extensions=extensions,
                    filters=None,
                    skip_hidden=False,
                )
            else:
                extensions = _normalize_extensions(args.extensions)
                if extensions is None:
                    extensions = list(DEFAULT_EXTENSIONS)
                result = merge_source_folder(
                    source,
                    output,
                    extensions=extensions,
                    skip_hidden=True,
                )
            info(
                "Merge completed successfully. "
                f"Files: {result.files_processed}. Approx. tokens: {result.token_estimate}"
            )
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"Error during merge: {e}")
            return 1
    elif args.split:
        source, output = args.split
        info(f"Splitting files from '{source}' to '{output}'...")
        try:
            result = split_source_code(source, output, overwrite=args.overwrite)
            info(f"Split completed successfully. Files: {result.files_processed}.")
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"Error during split: {e}")
            return 1
    elif args.patch:
        patch_file, target_dir = args.patch
        info(f"Applying patch '{patch_file}' to '{target_dir}'...")
        try:
            apply_patch(patch_file, target_dir, strip=args.strip)
            info("Patch applied successfully.")
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"Error during patch: {e}")
            return 1
    return 1


def enable_dpi_awareness() -> None:
    """Enables DPI awareness on Windows when supported."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, ImportError, OSError):
        return


def run_gui() -> int:
    """Initializes and runs the graphical user interface.

    Returns:
        int: Process exit status (0 on normal exit, 1 if Tkinter is unavailable).
    """
    if tk is None or ttk is None or filedialog is None:
        print(
            "Tkinter is required for GUI mode. Install Tkinter or use the CLI.",
            file=sys.stderr,
        )
        return 1

    enable_dpi_awareness()
    root = tk.Tk()
    config = load_config()
    BundlerGUI(root, config)
    root.mainloop()
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(run_cli())
    else:
        sys.exit(run_gui())
