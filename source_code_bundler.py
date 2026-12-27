#!/usr/bin/env python3
"""
Source Code Bundler

A utility for merging multiple source code files into a single file and
splitting them back into individual files. Supports multiple programming
languages with appropriate comment syntax for headers.

Author: Gino Bogo
License: MIT
Version: 1.1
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
from typing import Any, cast

try:
    import tkinter as tk
    from tkinter import filedialog, ttk
except ImportError:  # pragma: no cover
    tk = None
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
    "Source Code Bundler bundle",
    "This file contains multiple source files merged into one.",
    "The file index below lists each relative path, size in KB, and line count.",
    "File sections are delimited by these comment markers:",
    f"- {START_FILE_MERGE} <path>",
    f"- {END_FILE_MERGE} <path>",
    "Unreadable files are represented by error blocks.",
    "Preserve each file's original formatting (indentation, spacing, line endings) when reading or editing.",
    "Do not reformat source code or modify marker lines unless explicitly requested.",
    "Restore files with: source_code_bundler.py --split <bundle> <output_dir>",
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
    common_base = os.path.commonpath([str(fp.parent) for fp in files])
    return [
        Path(os.path.relpath(str(fp), common_base)).as_posix() for fp in files
    ]


def _detect_bom_encoding(data: bytes) -> str | None:
    """Detects a BOM and returns the corresponding Python encoding."""
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return "utf-32"
    if data.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    return None


def _dedupe_filter_rules(rules: list[dict]) -> list[dict]:
    """Returns normalized filter rules with duplicates removed."""
    seen = set()
    result = []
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


def _matches_filter(path: Path, filters: list[dict] | None) -> bool:
    """Checks if path matches any active filter rule.

    Args:
        path: The file path to check.
        filters: List of filter dictionaries.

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
    source_path: Path, extensions: list[str], filters: list[dict] | None
) -> list[Path]:
    """Collects files matching extensions and filters.

    Args:
        source_path: Root directory to scan.
        extensions: List of allowed file extensions.
        filters: List of filter dictionaries.

    Returns:
        List[Path]: List of matching file paths.
    """
    matching_files = []
    for root, dirs, files in os.walk(source_path):
        root_path = Path(root)
        dirs[:] = sorted(
            dirname
            for dirname in dirs
            if not dirname.startswith(".")
            and not _matches_filter(root_path / dirname, filters)
        )
        for filename in sorted(files):
            file_path = root_path / filename
            rel_parts = file_path.relative_to(source_path).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            if _matches_filter(file_path, filters):
                continue
            if file_path.suffix.lower() in extensions:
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


def _resolve_split_path(output_dir: str, original_path_str: str) -> Path | None:
    """Resolves and sanitizes the output path for splitting.

    Args:
        output_dir: Base output directory.
        original_path_str: Path string extracted from the bundle.

    Returns:
        Optional[Path]: Resolved path if safe, None otherwise.
    """
    try:
        posix_path = PurePosixPath(original_path_str)
        if posix_path.is_absolute():
            posix_path = posix_path.relative_to(posix_path.root)

        rel_path_str = str(posix_path)
        if os.path.isabs(rel_path_str):
            print(f"Skipping absolute path: {original_path_str}")
            return None

        base_path = os.path.realpath(output_dir)
        full_path = os.path.realpath(os.path.join(base_path, rel_path_str))

        if os.path.commonpath([base_path, full_path]) != base_path:
            print(f"Skipping unsafe path: {original_path_str}")
            return None

        return Path(full_path)
    except (OSError, ValueError) as e:
        print(f"Error processing path {original_path_str}: {e}")
        return None


def _handle_file_collision(target_path: Path, overwrite: bool) -> Path:
    """Handles duplicate filenames by renaming or overwriting.

    Args:
        target_path: The intended file path.
        overwrite: Whether to overwrite existing files.

    Returns:
        Path: The final path to write to (may be renamed).

    Raises:
        RuntimeError: If too many duplicate files exist.
    """
    if target_path.exists() and not (overwrite and target_path.is_file()):
        stem = target_path.stem
        suffix = target_path.suffix
        counter = 1
        max_duplicates = 10000

        while target_path.exists():
            if counter > max_duplicates:
                raise RuntimeError(f"Too many duplicate files for {stem}{suffix}")
            target_path = target_path.with_name(f"{stem}_{counter}{suffix}")
            counter += 1
        print(f"Duplicate filename detected. Renamed to: {target_path.name}")
    return target_path


def _skip_error_section(lines: list[str], current_line: int) -> int:
    """Skips lines until the end of an error block.

    Args:
        lines: List of all lines in the file.
        current_line: Index of the current line.

    Returns:
        int: Index of the line after the error block.
    """
    error_line_count = 0
    max_error_lines = 1000

    while current_line < len(lines) and error_line_count < max_error_lines:
        line_stripped = lines[current_line].strip()
        if END_ERROR_SPLIT.match(line_stripped):
            current_line += 1
            while current_line < len(lines) and not lines[current_line].strip():
                current_line += 1
            return current_line
        current_line += 1
        error_line_count += 1

    print("Warning: Error block exceeded max lines, skipping remaining content")
    return current_line


def read_file_content(file_path: Path) -> str:
    """Attempts to read file content using BOM detection and encodings.

    Args:
        file_path: Path object pointing to the file to read.

    Returns:
        str: File content as string.

    Raises:
        UnicodeDecodeError: If file cannot be decoded with supported encodings.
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
                content = f.read()
                if _is_binary_content(content):
                    raise ValueError("Binary content detected")
                return content
        except (UnicodeDecodeError, ValueError):
            continue
    raise UnicodeDecodeError(
        "utf-8", b"", 0, 1, "Failed to decode with supported encodings"
    )


# ==============================================================================
# Core Logic Functions


@dataclass
class _BundleEntry:
    path: Path
    display_path: str


@dataclass
class _PreparedEntry:
    entry: _BundleEntry
    content: str | None
    size_str: str | None
    lines: int
    error: Exception | None


def _prepare_entries(
    entries: list[_BundleEntry],
) -> tuple[list[_PreparedEntry], int, int]:
    """Reads entries and computes index statistics."""
    prepared = []
    max_size_len = 0
    max_lines_len = 0
    for entry in entries:
        try:
            content = read_file_content(entry.path)
            size_kb = len(content.encode("utf-8")) / 1024
            lines = content.count("\n") + 1
            size_str = f"{size_kb:.1f}"
            prepared.append(_PreparedEntry(entry, content, size_str, lines, None))
            max_size_len = max(max_size_len, len(size_str))
            max_lines_len = max(max_lines_len, len(str(lines)))
        except (OSError, UnicodeError) as e:
            prepared.append(_PreparedEntry(entry, None, None, 0, e))
    return prepared, max_size_len, max_lines_len


def _write_bundle(
    output_path: Path,
    prepared_entries: list[_PreparedEntry],
    max_size_len: int,
    max_lines_len: int,
    progress_callback: Callable | None = None,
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
                    line = f"{bundle_comment_char} {text} */\n"
                else:
                    line = f"{bundle_comment_char} {text}\n"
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
                if prepared.content is not None:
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
                file_path = prepared.entry.path
                display_path = prepared.entry.display_path
                suffix = file_path.suffix.lower()
                markers = _get_markers(suffix, display_path)

                try:
                    s = f"{markers['start']}\n"
                    outfile.write(s)
                    total_chars += len(s)

                    content = prepared.content
                    error = prepared.error
                    if error:
                        raise error
                    content = _escape_content(content or "")
                    outfile.write(content)
                    total_chars += len(content)
                    if content and not content.endswith(("\n", "\r")):
                        outfile.write("\n")
                        total_chars += 1

                    s = f"{markers['end']}\n\n"
                    outfile.write(s)
                    total_chars += len(s)

                except (OSError, UnicodeError) as e:
                    error_msg = (
                        "Cannot read file (binary or unsupported encoding)"
                        if isinstance(e, UnicodeDecodeError)
                        else str(e)
                    ).replace("\r", " ").replace("\n", " ")
                    s = f"{markers['err_start']}\n{markers['err_msg_prefix']} {error_msg}{markers['err_msg_suffix']}\n{markers['err_end']}\n\n"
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
    filters: list[dict] | None = None,
    progress_callback: Callable | None = None,
) -> int:
    """Combines multiple source files into a single file.

    Args:
        source_files: List of file paths to combine.
        output_file: Path to the output combined file.
        extensions: Allowed extensions. ``None`` accepts all extensions;
            an empty list matches no files.
        filters: List of filter rules to exclude files/directories.
        progress_callback: Optional callback for progress updates (current, total).

    Returns:
        int: Estimated number of tokens for the bundled content.
    """
    output_path = Path(output_file)
    output_real = output_path.resolve()

    valid_files: list[Path] = []
    filtered_files = []
    wrong_extension_files = []

    for file_path_str in source_files:
        if not file_path_str.strip():
            continue
        file_path = Path(os.path.abspath(file_path_str.strip()))
        if not file_path.is_file():
            continue
        if file_path.resolve() == output_real:
            continue

        if extensions is not None and file_path.suffix.lower() not in extensions:
            wrong_extension_files.append(str(file_path))
            continue

        if filters is not None and filters and _matches_filter(file_path, filters):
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
            error_msg += "\n\nTo include these files, go to Options and enable the corresponding file extensions."
        if filters is not None and filtered_files:
            error_msg += "\n\nFiles filtered out: " + ", ".join(filtered_files)
            error_msg += (
                "\n\nTo include these files, go to Options and adjust the filter rules."
            )
        if not source_files or all(not f.strip() for f in source_files):
            error_msg = "No files selected."
        raise ValueError(error_msg)

    display_paths = _relative_display_paths(valid_files)
    entries = [
        _BundleEntry(file_path, display_path)
        for file_path, display_path in zip(valid_files, display_paths)
    ]
    prepared, max_size_len, max_lines_len = _prepare_entries(entries)
    return _write_bundle(
        output_path, prepared, max_size_len, max_lines_len, progress_callback
    )


def merge_source_folder(
    source_dir: str,
    output_file: str,
    extensions: list[str] | None = None,
    filters: list[dict] | None = None,
    progress_callback: Callable | None = None,
) -> int:
    """Recursively scans a directory and combines source files.

    Args:
        source_dir: Directory to scan for source files.
        output_file: Path to the output combined file.
        extensions: Allowed extensions. ``None`` uses ``DEFAULT_EXTENSIONS``;
            an empty list matches no files.
        filters: List of filter rules to exclude files/directories.
        progress_callback: Optional callback for progress updates (current, total).

    Returns:
        int: Estimated number of tokens for the bundled content.
    """
    if extensions is None:
        extensions = DEFAULT_EXTENSIONS

    source_path = Path(source_dir).resolve()
    if not source_path.exists():
        raise ValueError(f"Source directory does not exist: {source_dir}")
    if not source_path.is_dir():
        raise ValueError(f"Source must be a directory: {source_dir}")

    output_path = Path(output_file)
    output_real = output_path.resolve()

    matching_files = [
        file_path
        for file_path in _collect_files(source_path, extensions, filters)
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

    prepared, max_size_len, max_lines_len = _prepare_entries(file_entries)
    return _write_bundle(
        output_path, prepared, max_size_len, max_lines_len, progress_callback
    )


def split_source_code(
    source_file: str,
    output_dir: str,
    overwrite: bool = False,
    filters: list[dict] | None = None,
    progress_callback: Callable | None = None,
) -> None:
    """Reconstructs individual source files from a combined file.

    Args:
        source_file: Combined source file to split.
        output_dir: Directory where individual files will be created.
        overwrite: If True, overwrite existing files instead of renaming.
        filters: List of filter rules to exclude files/directories.
        progress_callback: Optional callback for progress updates (current, total).
    """
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    source_path = Path(source_file)
    with source_path.open("r", encoding="utf-8", newline="") as f:
        content = f.read()
    lines = content.splitlines(keepends=True)

    total_lines = len(lines)
    current_file = None
    current_line = 0

    while current_line < len(lines):
        if progress_callback and current_line % 100 == 0:
            progress_callback(current_line, total_lines)

        line = lines[current_line]
        stripped = line.strip()

        # Check START marker
        start_match = START_FILE_SPLIT.match(stripped)
        if start_match:
            if current_file:
                current_file.close()
                current_file = None

            original_path_str = start_match.group(2)
            target_path = _resolve_split_path(output_dir, original_path_str)

            if target_path:
                if _matches_filter(target_path, filters):
                    print(f"Skipping filtered path: {original_path_str}")
                    current_file = None
                    current_line += 1
                    continue

                try:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    target_path = _handle_file_collision(target_path, overwrite)
                    current_file = target_path.open("w", encoding="utf-8", newline="")
                except (OSError, RuntimeError, ValueError) as e:
                    print(f"Error creating file {target_path}: {e}")
                    current_file = None
            else:
                # Path resolution failed
                current_file = None

            # Skip START line
            current_line += 1
            continue

        # Check END marker
        end_match = END_FILE_SPLIT.match(stripped)
        if end_match and current_file:
            current_file.close()
            current_file = None

            # Skip END line
            current_line += 1
            if current_line < len(lines) and not lines[current_line].strip():
                current_line += 1  # Skip empty line
            continue

        # Check ERROR START
        error_start_match = START_ERROR_SPLIT.match(stripped)
        if error_start_match:
            current_line = _skip_error_section(lines, current_line)
            continue

        # Skip error messages
        if ERROR_MSG_SPLIT.match(stripped):
            current_line += 1
            continue

        # Write content
        if current_file:
            current_file.write(line.removeprefix(CONTENT_ESCAPE_PREFIX))

        current_line += 1

    if current_file:
        current_file.close()

    if progress_callback:
        progress_callback(total_lines, total_lines)


def apply_patch(
    patch_file: str,
    target_dir: str,
    progress_callback: Callable | None = None,
    strip: int = 0,
) -> None:
    """Applies a patch file to the target directory using the system 'patch' command.

    Args:
        patch_file: Path to the patch file.
        target_dir: Directory to apply the patch in.
        progress_callback: Optional callback for progress updates.
        strip: Number of leading path components to strip (-p<strip>).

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

    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Patch failed:\n{e.stderr}\n{e.stdout}")

    if progress_callback:
        progress_callback(100, 100)


# ==============================================================================
# GUI Helper Functions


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

    return ttk.Button(
        parent, text=text, command=command, width=width, cursor="hand2", **kwargs
    )


def get_checkbox_char(is_checked: bool) -> str:
    """Returns the appropriate checkbox character.

    Args:
        is_checked: Whether the checkbox is checked.

    Returns:
        str: Checkbox character (✓ or ☐).
    """
    return GUI_CHECKED_CHAR if is_checked else GUI_UNCHECKED_CHAR


def insert_checkbox_item(
    tree: ttk.Treeview, text: str, values: tuple, is_checked: bool = True
) -> str:
    """Inserts a checkbox item into a treeview.

    Args:
        tree: Treeview widget.
        text: Display text for the item.
        values: Values tuple for the item.
        is_checked: Whether the checkbox is checked.

    Returns:
        str: Item ID of the inserted item.
    """
    checkbox_text = f" {get_checkbox_char(is_checked)} {text}"
    return tree.insert("", "end", text=checkbox_text, values=values)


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
            canvas.create_text(28, 28, text="●", fill="#0078D7", font=(font_family, 72))
            canvas.create_text(
                28, 28, text="i", fill="white", font=(font_family, 22, "bold")
            )
        elif icon == "warning":
            # Yellow triangle with '!'
            canvas.create_text(28, 28, text="▲", fill="#FFC107", font=(font_family, 64))
            canvas.create_text(
                28, 30, text="!", fill="black", font=(font_family, 22, "bold")
            )
        elif icon == "error":
            # Red circle with 'X'
            canvas.create_text(28, 28, text="●", fill="#E81123", font=(font_family, 72))
            canvas.create_text(
                28, 28, text="X", fill="white", font=(font_family, 20, "bold")
            )
        elif icon == "question":
            # Blue circle with '?'
            canvas.create_text(28, 28, text="●", fill="#0078D7", font=(font_family, 72))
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
        dialog.resizable(False, False)

        # Use consistent font styling
        font_family, font_size, font_style = get_font_style()

        # Get dialog background color
        bg_color = ttk.Style().lookup("TFrame", "background") or "#f0f0f0"

        main_frame = ttk.Frame(dialog, padding=20)
        main_frame.pack(fill=tk.BOTH, expand=True)

        content_frame = ttk.Frame(main_frame)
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

            # Estimate height: ~40 characters per line, min 3 lines, max 10 lines
            estimated_height = min(max(len(plain_message) // 40 + 1, 3), 10)

            # Use Text widget for rich text support
            text_widget = tk.Text(
                content_frame,
                font=font_style,
                wrap=tk.WORD,
                width=40,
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
            text_widget.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            # Configure tags for formatting
            text_widget.tag_configure("bold", font=(font_family, font_size, "bold"))
            text_widget.tag_configure("italic", font=(font_family, font_size, "italic"))
            text_widget.tag_configure(
                "underline", font=(font_family, font_size, "normal", "underline")
            )
            text_widget.tag_configure("red", foreground="#E81123")
            text_widget.tag_configure("blue", foreground="#0078D7")
            text_widget.tag_configure("green", foreground="#107C10")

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
            label = ttk.Label(
                content_frame,
                text=message,
                font=font_style,
                wraplength=350,
                justify=tk.LEFT,
            )
            label.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Button setup
        btn_frame = ttk.Frame(main_frame)
        btn_frame.pack(fill=tk.X)
        container = ttk.Frame(btn_frame)
        container.pack(anchor=tk.CENTER)
        result = None

        def on_btn(value):
            nonlocal result
            result = value
            dialog.destroy()

        # Create buttons
        for text, value, default in buttons:
            btn = ttk.Button(
                container,
                text=text,
                command=lambda v=value: on_btn(v),
                width=10,
                cursor="hand2",
            )
            btn.pack(side=tk.LEFT, padx=5)
            if default:
                btn.focus_set()
                dialog.bind("<Return>", lambda e, v=value: on_btn(v))

        # Keyboard shortcuts
        dialog.bind("<Escape>", lambda e: dialog.destroy())

        # Center dialog
        center_dialog(root, dialog)

        dialog.wait_window()
        return result

    @staticmethod
    def showinfo(
        title: str,
        message: str,
        parent: tk.Widget | None = None,
        rich_text: bool = False,
    ) -> None:
        GMessageBox._create_dialog(
            title,
            message,
            parent,
            [("OK", None, True)],
            icon="information",
            rich_text=rich_text,
        )

    @staticmethod
    def showwarning(
        title: str,
        message: str,
        parent: tk.Widget | None = None,
        rich_text: bool = False,
    ) -> None:
        GMessageBox._create_dialog(
            title,
            message,
            parent,
            [("OK", None, True)],
            icon="warning",
            rich_text=rich_text,
        )

    @staticmethod
    def showerror(
        title: str,
        message: str,
        parent: tk.Widget | None = None,
        rich_text: bool = False,
    ) -> None:
        GMessageBox._create_dialog(
            title,
            message,
            parent,
            [("OK", None, True)],
            icon="error",
            rich_text=rich_text,
        )

    @staticmethod
    def askyesno(
        title: str,
        message: str,
        parent: tk.Widget | None = None,
        icon: str = "question",
        rich_text: bool = False,
    ) -> bool | None:
        return GMessageBox._create_dialog(
            title,
            message,
            parent,
            [("Yes", True, True), ("No", False, False)],
            icon=icon if icon in ["warning", "error", "information"] else "question",
            rich_text=rich_text,
        )

def select_directory(title: str = "Select Directory") -> str:
    """Opens a directory selection dialog.

    Args:
        title: Dialog window title.

    Returns:
        str: Selected directory path or empty string if canceled.
    """
    return filedialog.askdirectory(title=title)


def select_file(title: str = "Select File", filetypes: list | None = None) -> str:
    """Opens a file selection dialog.

    Args:
        title: Dialog window title.
        filetypes: List of file type tuples [(description, pattern)].

    Returns:
        str: Selected file path or empty string if canceled.
    """
    return filedialog.askopenfilename(title=title, filetypes=filetypes)


def select_files(
    title: str = "Select Files", filetypes: list | None = None
) -> list[str]:
    """Opens a file selection dialog that allows multiple file selection.

    Args:
        title: Dialog window title.
        filetypes: List of file type tuples [(description, pattern)].

    Returns:
        List[str]: List of selected file paths or empty list if canceled.
    """
    return filedialog.askopenfilenames(title=title, filetypes=filetypes)


def save_file_dialog(title: str = "Save File", filetypes: list | None = None) -> str:
    """Opens a save file dialog.

    Args:
        title: Dialog window title.
        filetypes: List of file type tuples [(description, pattern)].

    Returns:
        str: Selected save path or empty string if canceled.
    """
    return filedialog.asksaveasfilename(title=title, filetypes=filetypes)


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
    entry_var = tk.StringVar(value=initial_value)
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
    input_dialog.minsize(320, 130)

    # Center dialog relative to parent
    parent.update_idletasks()
    x = parent.winfo_x() + (parent.winfo_width() // 2) - (300 // 2)
    y = parent.winfo_y() + (parent.winfo_height() // 2) - (150 // 2)
    input_dialog.geometry(f"300x150+{x}+{y}")

    content_frame = ttk.Frame(input_dialog, padding=10)
    content_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

    ttk.Label(content_frame, text=prompt_text).pack(anchor=tk.W, pady=(0, 5))

    entry = ttk.Entry(content_frame, textvariable=entry_var)
    entry.pack(fill=tk.X)
    entry.focus_set()
    entry.select_range(0, "end")
    entry.bind("<Return>", lambda e: on_apply())

    button_frame = ttk.Frame(input_dialog, padding=10)
    button_frame.pack(side=tk.BOTTOM, fill=tk.X)

    btn_container = ttk.Frame(button_frame)
    btn_container.pack(anchor=tk.CENTER)

    create_styled_button(btn_container, "Apply", on_apply).pack(
        side=tk.LEFT, padx=5, pady=10
    )
    create_styled_button(btn_container, "Cancel", input_dialog.destroy).pack(
        side=tk.LEFT, padx=5, pady=10
    )

    input_dialog.wait_window()
    return result


# ==============================================================================
# GUI Callback Functions


def update_progress(
    current: int,
    total: int,
    progress_var: tk.DoubleVar,
    root: tk.Tk,
) -> None:
    """Update progress bar based on current progress.

    Args:
        current: Current progress value.
        total: Total value for 100% completion.
        progress_var: Progress bar variable.
        root: Tkinter root window.
    """
    if total > 0:
        percentage = (current / total) * 100
        progress_var.set(percentage)
        root.update_idletasks()


def update_history(
    src: str,
    dst: str,
    operation_mode: tk.StringVar,
    source_entry: ttk.Combobox,
    destination_entry: ttk.Combobox,
    merge_source_history: list,
    merge_dest_history: list,
    split_source_history: list,
    split_dest_history: list,
    patch_source_history: list,
    patch_dest_history: list,
) -> None:
    """Updates the history for source and destination comboboxes.

    Args:
        src: Source path.
        dst: Destination path.
        operation_mode: StringVar indicating operation mode.
        source_entry: Source combobox widget.
        destination_entry: Destination combobox widget.
        merge_source_history: Merge mode source history list.
        merge_dest_history: Merge mode destination history list.
        split_source_history: Split mode source history list.
        split_dest_history: Split mode destination history list.
        patch_source_history: Patch mode source history list.
        patch_dest_history: Patch mode destination history list.
    """
    mode = operation_mode.get()
    if mode == "split":
        s_hist = split_source_history
        d_hist = split_dest_history
    elif mode == "patch":
        s_hist = patch_source_history
        d_hist = patch_dest_history
    else:
        s_hist = merge_source_history
        d_hist = merge_dest_history

    if src in s_hist:
        s_hist.remove(src)
    s_hist.insert(0, src)
    del s_hist[10:]
    source_entry["values"] = s_hist

    if dst in d_hist:
        d_hist.remove(dst)
    d_hist.insert(0, dst)
    del d_hist[10:]
    destination_entry["values"] = d_hist


# ==============================================================================
# Execution Modes


def run_cli() -> int:
    """Parses command-line arguments and executes the requested operation.

    Returns:
        int: Process exit status (0 on success, 1 on failure).
    """
    parser = argparse.ArgumentParser(description="Source Code Bundler")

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
        default=DEFAULT_EXTENSIONS,
        help=f"List of file extensions to include (default: {' '.join(DEFAULT_EXTENSIONS)})",
    )

    parser.add_argument(
        "--source-files",
        action="store_true",
        help="Interpret the --merge source as semicolon-separated file paths",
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

    if args.merge:
        source, output = args.merge
        output_path = Path(output)
        if output_path.exists() and not args.overwrite:
            print(
                f"Error: Output file already exists: {output}. "
                "Use --overwrite to replace it."
            )
            return 1
        print(f"Merging files from '{source}' to '{output}'...")
        try:
            if args.source_files:
                tokens = merge_source_files(
                    source.split(";"), output, extensions=None, filters=None
                )
            else:
                tokens = merge_source_folder(source, output, extensions=args.extensions)
            print(f"Merge completed successfully. Estimated tokens: {tokens}")
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"Error during merge: {e}")
            return 1
    elif args.split:
        source, output = args.split
        print(f"Splitting files from '{source}' to '{output}'...")
        try:
            split_source_code(source, output, overwrite=args.overwrite)
            print("Split completed successfully.")
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"Error during split: {e}")
            return 1
    elif args.patch:
        patch_file, target_dir = args.patch
        print(f"Applying patch '{patch_file}' to '{target_dir}'...")
        try:
            apply_patch(patch_file, target_dir, strip=args.strip)
            print("Patch applied successfully.")
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"Error during patch: {e}")
            return 1
    return 1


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

    root = tk.Tk()
    root.title("Source Code Bundler")

    window_width = 600
    window_height = 360

    config = load_config()
    if "geometry" in config:
        root.geometry(config["geometry"])
    else:
        screen_width = root.winfo_screenwidth()
        screen_height = root.winfo_screenheight()
        center_x = screen_width // 2 - window_width // 2
        center_y = screen_height // 2 - window_height // 2
        root.geometry(f"{window_width}x{window_height}+{center_x}+{center_y}")

    root.minsize(window_width, window_height)

    style = ttk.Style()
    available_themes = style.theme_names()
    if "clam" in available_themes:
        style.theme_use("clam")
    elif (
        "vista" in available_themes and root.tk.call("tk", "windowingsystem") == "win32"
    ):
        style.theme_use("vista")

    style.configure("TNotebook.Tab", width=15, anchor="center")
    style.configure("Horizontal.TProgressbar", background="#4caf50")

    filetypes_list = [(f"{ext} files", f"*{ext}") for ext in DEFAULT_EXTENSIONS]
    filetypes_list.extend([("Text files", "*.txt"), ("All files", "*.*")])

    source_var = tk.StringVar()
    dest_var = tk.StringVar()
    operation_mode = tk.StringVar(value="merge")
    last_mode = "merge"
    overwrite_mode = tk.BooleanVar(value=config.get("overwrite_mode", False))
    source_files_mode = tk.BooleanVar(value=config.get("source_files_mode", False))
    progress_var = tk.DoubleVar()
    extensions_config = config.get("extensions", {})
    extension_vars = {
        ext: tk.BooleanVar(value=extensions_config.get(ext, True))
        for ext in DEFAULT_EXTENSIONS
    }

    merge_source_history = config.get("merge_source_history", [])
    merge_dest_history = config.get("merge_dest_history", [])
    split_source_history = config.get("split_source_history", [])
    split_dest_history = config.get("split_dest_history", [])
    patch_source_history = config.get("patch_source_history", [])
    patch_dest_history = config.get("patch_dest_history", [])
    filter_rules = config.get("filters", [])

    def select_source() -> None:
        """Opens file dialog for source selection based on current mode."""
        mode = operation_mode.get()
        if mode == "patch":
            selected = select_file(
                "Select Patch File",
                [("Patch files", "*.patch *.diff"), ("All files", "*.*")],
            )
        elif mode == "split":
            selected = select_file(
                "Select Bundled Source File",
                filetypes_list,
            )
        elif mode == "merge" and source_files_mode.get():
            # Multiple file selection for Source Files Mode
            selected_files = select_files(
                "Select Source Files",
                filetypes_list,
            )
            if selected_files:
                # Get current files and append new ones
                current_files = source_var.get().split(";") if source_var.get() else []
                # Filter out empty strings and remove duplicates
                new_files = [f for f in selected_files if f.strip()]
                combined_files = current_files + new_files
                # Remove duplicates while preserving order
                seen = set()
                unique_files = []
                for f in combined_files:
                    if f not in seen:
                        seen.add(f)
                        unique_files.append(f)
                # Join multiple files with a separator
                selected = ";".join(unique_files)
            else:
                selected = ""
        else:
            selected = select_directory("Select Source Directory")

        if selected:
            source_var.set(selected)

    def select_destination() -> None:
        """Opens file dialog for destination selection based on current mode."""
        mode = operation_mode.get()
        if mode == "split" or mode == "patch":
            selected = select_directory(
                "Select Output Directory"
                if mode == "split"
                else "Select Target Directory"
            )
        else:
            selected = save_file_dialog("Save Bundled Output", filetypes_list)

        if selected:
            dest_var.set(selected)

    def show_options() -> None:
        """Opens a dialog to select file extensions and filters."""
        dialog = tk.Toplevel(root)
        dialog.title("Options")
        dialog.geometry("450x400")
        dialog.minsize(450, 350)

        # Create local copies of extension states
        local_extension_vars = {
            ext: extension_vars[ext].get() for ext in DEFAULT_EXTENSIONS
        }

        # Create local copy of filter rules
        local_filter_rules = [f.copy() for f in filter_rules]

        notebook = ttk.Notebook(dialog)
        notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # Tab 1: Extensions
        extensions_tab = ttk.Frame(notebook)
        notebook.add(extensions_tab, text="Extensions")

        ttk.Label(extensions_tab, text="Include Extensions:").pack(pady=10)

        list_frame = ttk.Frame(extensions_tab)
        list_frame.pack(fill=tk.BOTH, expand=True, padx=10)

        tree = ttk.Treeview(list_frame, show="tree", selectmode="none")
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)

        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        for ext in DEFAULT_EXTENSIONS:
            is_checked = local_extension_vars[ext]
            insert_checkbox_item(tree, ext, (ext,), is_checked)

        def toggle_checkbox_local(event: tk.Event) -> None:
            """Toggle the checkbox state for the selected extension in local state."""
            item_id = tree.identify_row(event.y)
            if not item_id:
                return

            ext = tree.item(item_id, "values")[0]
            current_val = local_extension_vars[ext]
            new_val = not current_val
            local_extension_vars[ext] = new_val

            char = get_checkbox_char(new_val)
            tree.item(item_id, text=f" {char} {ext}")

        tree.bind("<Button-1>", toggle_checkbox_local)

        # Tab 2: Filters
        filters_tab = ttk.Frame(notebook)
        notebook.add(filters_tab, text="Filters")

        filter_frame = ttk.Frame(filters_tab)
        filter_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        filter_frame.rowconfigure(0, weight=1)
        filter_frame.columnconfigure(0, weight=1)

        filter_tree = ttk.Treeview(
            filter_frame, columns=("check", "rule"), show="headings"
        )
        filter_tree.heading("check", text="")
        filter_tree.column("check", width=40, anchor="center", stretch=False)

        filter_tree.heading("rule", text="Filter Rule")
        filter_tree.column("rule", anchor="w", stretch=True)

        filter_tree.grid(row=0, column=0, sticky=tk.NSEW)

        scrollbar = ttk.Scrollbar(filter_frame, command=filter_tree.yview)
        scrollbar.grid(row=0, column=1, sticky=tk.NS)
        filter_tree.config(yscrollcommand=scrollbar.set)

        def refresh_filter_tree(selected_index: int | None = None) -> None:
            """Rebuilds the filter tree from the local filter rules."""
            for item in filter_tree.get_children():
                filter_tree.delete(item)
            for f in local_filter_rules:
                char = get_checkbox_char(f.get("active", True))
                filter_tree.insert("", "end", values=(char, f["rule"]))
            if selected_index is not None:
                children = filter_tree.get_children()
                if 0 <= selected_index < len(children):
                    filter_tree.selection_set(children[selected_index])

        def selected_filter_index() -> int | None:
            selected = filter_tree.selection()
            if not selected:
                return None
            return filter_tree.index(selected[0])

        def toggle_filter(event):
            """Toggles the active state of a filter rule on click in local state."""
            item_id = filter_tree.identify_row(event.y)
            if not item_id:
                return
            index = filter_tree.index(item_id)
            if not 0 <= index < len(local_filter_rules):
                return
            new_state = not local_filter_rules[index].get("active", True)
            local_filter_rules[index]["active"] = new_state
            filter_tree.item(
                item_id,
                values=(
                    get_checkbox_char(new_state),
                    local_filter_rules[index]["rule"],
                ),
            )

        filter_tree.bind("<Button-1>", toggle_filter)

        def insert_filter():
            """Opens dialog to add a new filter rule."""
            rule = _create_rule_input_dialog(
                dialog, "Insert Filter", "Enter filter rule (e.g., node_modules):"
            )
            if not rule:
                return
            normalized = rule.strip()
            if any(
                f["rule"].lower() == normalized.lower() for f in local_filter_rules
            ):
                GMessageBox.showwarning(
                    "Duplicate Filter",
                    f"Filter rule already exists:\n{normalized}",
                    parent=dialog,
                )
                return
            local_filter_rules.append({"rule": normalized, "active": True})
            local_filter_rules.sort(key=lambda x: x.get("rule", "").lower())
            refresh_filter_tree()

        def edit_filter():
            """Opens dialog to edit the selected filter rule."""
            index = selected_filter_index()
            if index is None:
                return
            old_rule = local_filter_rules[index]["rule"]
            new_rule = _create_rule_input_dialog(
                dialog, "Edit Filter", "Edit filter rule:", old_rule
            )
            if not new_rule:
                return
            normalized = new_rule.strip()
            if any(
                i != index and f["rule"].lower() == normalized.lower()
                for i, f in enumerate(local_filter_rules)
            ):
                GMessageBox.showwarning(
                    "Duplicate Filter",
                    f"Filter rule already exists:\n{normalized}",
                    parent=dialog,
                )
                return
            local_filter_rules[index]["rule"] = normalized
            local_filter_rules.sort(key=lambda x: x.get("rule", "").lower())
            refresh_filter_tree()

        def remove_filter():
            """Removes the selected filter rule."""
            index = selected_filter_index()
            if index is None:
                return
            del local_filter_rules[index]
            refresh_filter_tree()

        context_menu = tk.Menu(filter_tree, tearoff=0)
        context_menu.add_command(label="Insert", command=insert_filter)
        context_menu.add_command(label="Remove", command=remove_filter)
        context_menu.add_command(label="Edit", command=edit_filter)

        def show_context_menu(event):
            """Displays the context menu for filter rules."""
            item = filter_tree.identify_row(event.y)
            if item:
                filter_tree.selection_set(item)
                context_menu.entryconfig("Remove", state="normal")
                context_menu.entryconfig("Edit", state="normal")
            else:
                context_menu.entryconfig("Remove", state="disabled")
                context_menu.entryconfig("Edit", state="disabled")
            context_menu.post(event.x_root, event.y_root)

        filter_tree.bind("<Button-3>", show_context_menu)
        filter_tree.bind("<Escape>", lambda e: context_menu.unpost())

        local_filter_rules[:] = _dedupe_filter_rules(local_filter_rules)
        local_filter_rules.sort(key=lambda x: x.get("rule", "").lower())
        refresh_filter_tree()

        def open_project_file():
            """Opens a JSON project file and loads its settings."""
            filename = filedialog.askopenfilename(
                parent=dialog,
                title="Open Project File",
                filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
            )
            if not filename:
                return
            try:
                with open(filename, "r", encoding="utf-8") as f:
                    project_config = json.load(f)

                if "extensions" in project_config:
                    for ext in DEFAULT_EXTENSIONS:
                        local_extension_vars[ext] = project_config["extensions"].get(
                            ext, True
                        )

                if "filters" in project_config:
                    local_filter_rules.clear()
                    local_filter_rules.extend(
                        [f.copy() for f in project_config["filters"]]
                    )
                    local_filter_rules[:] = _dedupe_filter_rules(local_filter_rules)

                if "overwrite_mode" in project_config:
                    overwrite_mode.set(project_config["overwrite_mode"])

                if "source_files_mode" in project_config:
                    source_files_mode.set(bool(project_config["source_files_mode"]))

                history_mapping = {
                    "merge_source_history": merge_source_history,
                    "merge_dest_history": merge_dest_history,
                    "split_source_history": split_source_history,
                    "split_dest_history": split_dest_history,
                    "patch_source_history": patch_source_history,
                    "patch_dest_history": patch_dest_history,
                }
                for key, target in history_mapping.items():
                    value = project_config.get(key)
                    if isinstance(value, list):
                        target[:] = [str(item) for item in value[:10]]

                mode = project_config.get("operation_mode", operation_mode.get())
                if mode not in ("merge", "split", "patch"):
                    mode = "merge"
                set_mode_without_swap(mode)

                source_value = project_config.get("source")
                dest_value = project_config.get("destination")
                if not source_value:
                    source_value = next(
                        (
                            hist[0]
                            for hist in (
                                merge_source_history,
                                split_source_history,
                                patch_source_history,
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
                                merge_dest_history,
                                split_dest_history,
                                patch_dest_history,
                            )
                            if hist
                        ),
                        "",
                    )
                source_var.set(source_value or "")
                dest_var.set(dest_value or "")

                for item in tree.get_children():
                    tree.delete(item)
                for ext in DEFAULT_EXTENSIONS:
                    is_checked = local_extension_vars[ext]
                    insert_checkbox_item(tree, ext, (ext,), is_checked)

                local_filter_rules.sort(key=lambda x: x.get("rule", "").lower())
                refresh_filter_tree()

            except Exception as e:  # noqa: BLE001
                GMessageBox.showerror(
                    "Error", f"Failed to open project file:\n{e}", parent=dialog
                )

        def save_project_file():
            """Saves current settings to a JSON project file."""
            filename = filedialog.asksaveasfilename(
                parent=dialog,
                title="Save Project File",
                defaultextension="json",
                filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
            )
            if not filename:
                return
            if not filename.lower().endswith(".json"):
                filename += ".json"

            try:
                project_config = {
                    "operation_mode": operation_mode.get(),
                    "source": source_var.get(),
                    "destination": dest_var.get(),
                    "source_files_mode": source_files_mode.get(),
                    "extensions": {
                        ext: local_extension_vars[ext] for ext in DEFAULT_EXTENSIONS
                    },
                    "filters": [f.copy() for f in local_filter_rules],
                    "overwrite_mode": overwrite_mode.get(),
                    "merge_source_history": list(merge_source_history),
                    "merge_dest_history": list(merge_dest_history),
                    "split_source_history": list(split_source_history),
                    "split_dest_history": list(split_dest_history),
                    "patch_source_history": list(patch_source_history),
                    "patch_dest_history": list(patch_dest_history),
                }

                with open(filename, "w", encoding="utf-8") as f:
                    json.dump(project_config, f, indent=4)

                GMessageBox.showinfo(
                    "Success", "Project file saved successfully!", parent=dialog
                )
            except Exception as e:  # noqa: BLE001
                GMessageBox.showerror(
                    "Error", f"Failed to save project file:\n{e}", parent=dialog
                )

        def apply_options():
            """Saves changes to global state and closes the options dialog."""
            # Update global extension vars
            for ext in DEFAULT_EXTENSIONS:
                extension_vars[ext].set(local_extension_vars[ext])

            # Update global filter rules
            filter_rules.clear()
            filter_rules.extend(local_filter_rules)
            dialog.destroy()

        def cancel_options():
            """Closes the options dialog without saving changes."""
            dialog.destroy()

        dialog.protocol("WM_DELETE_WINDOW", cancel_options)

        # Open, Save, Apply, and Cancel buttons
        button_frame = ttk.Frame(dialog)
        button_frame.pack(pady=(10, 20))

        create_styled_button(button_frame, "Open", open_project_file).pack(
            side=tk.LEFT, padx=5
        )

        create_styled_button(button_frame, "Save", save_project_file).pack(
            side=tk.LEFT, padx=5
        )

        create_styled_button(button_frame, "Apply", apply_options).pack(
            side=tk.LEFT, padx=5
        )

        create_styled_button(button_frame, "Cancel", cancel_options).pack(
            side=tk.LEFT, padx=5
        )

        # Center dialog
        center_dialog(root, dialog)

    def run_operation() -> None:
        """Executes merge, split, or patch operation based on current mode."""
        src = source_var.get()
        dst = dest_var.get()
        mode = operation_mode.get()

        if not src or not dst:
            GMessageBox.showwarning(
                "Missing Information",
                "Please specify both source and destination paths.",
            )
            return

        current_overwrite = overwrite_mode.get()
        current_source_files_mode = source_files_mode.get()
        current_filters = [f.copy() for f in filter_rules]

        if mode == "split":
            src_path = Path(src)
            if not src_path.exists():
                GMessageBox.showerror(
                    "Invalid Source", f"Source path does not exist:\n{src}"
                )
                return
            if not src_path.is_file():
                GMessageBox.showerror(
                    "Invalid Source", "Source must be a file in split mode."
                )
                return
        elif mode == "patch":
            src_path = Path(src)
            if not src_path.exists():
                GMessageBox.showerror(
                    "Invalid Source", f"Source path does not exist:\n{src}"
                )
                return
            if not src_path.is_file():
                GMessageBox.showerror(
                    "Invalid Source", "Source must be a patch file."
                )
                return
        else:
            if current_source_files_mode:
                source_files = src.split(";")
                invalid_files = []
                for file_path in source_files:
                    if not file_path.strip():
                        continue
                    path = Path(file_path.strip())
                    if not path.is_file():
                        invalid_files.append(file_path.strip())

                if invalid_files:
                    GMessageBox.showerror(
                        "Invalid Source",
                        "The following files do not exist:\n"
                        + "\n".join(invalid_files),
                    )
                    return
            else:
                src_path = Path(src)
                if not src_path.exists():
                    GMessageBox.showerror(
                        "Invalid Source", f"Source path does not exist:\n{src}"
                    )
                    return
                if not src_path.is_dir():
                    GMessageBox.showerror(
                        "Invalid Source",
                        "Source must be a directory in merge mode.",
                    )
                    return

            dst_path = Path(dst)
            if dst_path.exists() and not GMessageBox.askyesno(
                "Confirm Overwrite",
                f"The file '{dst_path.name}' already exists.\n\nDo you want to overwrite it?",
                root,
                "warning",
            ):
                return

        active_extensions = (
            [ext for ext, var in extension_vars.items() if var.get()]
            if mode == "merge" and not current_source_files_mode
            else []
        )

        progress_var.set(0)
        execute_button.config(state="disabled")
        progress_queue: Queue = Queue()

        def progress_callback(current: int, total: int) -> None:
            progress_queue.put(("progress", current, total))

        def worker() -> None:
            try:
                result = None
                if mode == "split":
                    split_source_code(
                        src,
                        dst,
                        overwrite=current_overwrite,
                        filters=current_filters,
                        progress_callback=progress_callback,
                    )
                elif mode == "patch":
                    apply_patch(
                        src,
                        dst,
                        progress_callback=progress_callback,
                    )
                elif current_source_files_mode:
                    result = merge_source_files(
                        src.split(";"),
                        dst,
                        extensions=None,
                        filters=None,
                        progress_callback=progress_callback,
                    )
                else:
                    result = merge_source_folder(
                        src,
                        dst,
                        extensions=active_extensions,
                        filters=current_filters,
                        progress_callback=progress_callback,
                    )
                progress_queue.put(("done", mode, dst, result))
            except Exception as error:  # noqa: BLE001
                progress_queue.put(("error", error))

        def poll_progress() -> None:
            while True:
                try:
                    message = progress_queue.get_nowait()
                except Empty:
                    break
                kind = message[0]
                if kind == "progress":
                    _, current, total = message
                    update_progress(current, total, progress_var, root)
                elif kind == "done":
                    _, done_mode, done_dst, result = message
                    execute_button.config(state="normal")
                    progress_var.set(0)
                    update_history(
                        src,
                        dst,
                        operation_mode,
                        source_entry,
                        destination_entry,
                        merge_source_history,
                        merge_dest_history,
                        split_source_history,
                        split_dest_history,
                        patch_source_history,
                        patch_dest_history,
                    )
                    if done_mode == "split":
                        GMessageBox.showinfo(
                            "Operation Complete",
                            f"Successfully split source code into:\n{done_dst}",
                        )
                    elif done_mode == "patch":
                        GMessageBox.showinfo(
                            "Operation Complete", "Patch applied successfully."
                        )
                    else:
                        GMessageBox.showinfo(
                            "Operation Complete",
                            f"Successfully bundled source code into:\n{done_dst}\n\nEstimated Tokens: {result}",
                        )
                    return
                elif kind == "error":
                    _, error = message
                    execute_button.config(state="normal")
                    progress_var.set(0)
                    GMessageBox.showerror("Operation Failed", str(error))
                    return

            if worker_thread.is_alive() or not progress_queue.empty():
                root.after(50, poll_progress)
            else:
                execute_button.config(state="normal")
                progress_var.set(0)

        worker_thread = threading.Thread(target=worker, daemon=True)
        worker_thread.start()
        root.after(50, poll_progress)

    def update_source_label() -> None:
        """Updates source label based on operation mode and source files mode."""
        mode = operation_mode.get()
        if mode == "merge" and source_files_mode.get():
            source_label.config(text="Source Files:")
        elif mode == "split":
            source_label.config(text="Source File:")
        elif mode == "patch":
            source_label.config(text="Patch File:")
        else:
            source_label.config(text="Source Directory:")

    def toggle_source_files_mode() -> None:
        """Handles Source Files Mode checkbox toggle."""
        update_source_label()

    def apply_mode_ui(mode: str) -> None:
        """Updates labels and widget states for the selected mode."""
        if mode == "split":
            destination_label.config(text="Output Directory:")
            source_entry["values"] = split_source_history
            destination_entry["values"] = split_dest_history
            overwrite_check.config(state="normal")
            source_files_check.config(state="disabled")
        elif mode == "patch":
            destination_label.config(text="Target Directory:")
            source_entry["values"] = patch_source_history
            destination_entry["values"] = patch_dest_history
            overwrite_check.config(state="disabled")
            source_files_check.config(state="disabled")
        else:
            destination_label.config(text="Output File:")
            source_entry["values"] = merge_source_history
            destination_entry["values"] = merge_dest_history
            overwrite_check.config(state="disabled")
            source_files_check.config(state="normal")

        update_source_label()

    def set_mode_without_swap(mode: str) -> None:
        """Sets operation mode and refreshes UI without swapping paths."""
        nonlocal last_mode
        operation_mode.set(mode)
        last_mode = mode
        apply_mode_ui(mode)

    def toggle_operation_mode() -> None:
        """Updates UI labels when operation mode changes."""
        nonlocal last_mode
        mode = operation_mode.get()

        if (last_mode == "merge" and mode == "split") or (
            last_mode == "split" and mode == "merge"
        ):
            src_val = source_var.get()
            dst_val = dest_var.get()
            source_var.set(dst_val)
            dest_var.set(src_val)

        last_mode = mode
        apply_mode_ui(mode)

    # Main GUI Layout
    main_frame = ttk.Frame(root, padding=10)
    main_frame.pack(fill=tk.BOTH, expand=True)

    # First frame: Inputs
    input_frame = ttk.LabelFrame(main_frame, text="Configuration", padding=10)
    input_frame.pack(fill=tk.BOTH, expand=True)
    input_frame.columnconfigure(1, weight=1)

    source_label = ttk.Label(
        input_frame, text="Source Directory:", width=15, anchor="e"
    )
    source_label.grid(row=0, column=0, sticky=tk.E, pady=5)

    source_entry = ttk.Combobox(
        input_frame, textvariable=source_var, values=merge_source_history
    )
    source_entry.grid(row=0, column=1, sticky=tk.W + tk.E, padx=5)

    source_button = create_styled_button(input_frame, "Browse", select_source)
    source_button.grid(row=0, column=2, padx=5, pady=5)

    destination_label = ttk.Label(
        input_frame, text="Output File:", width=15, anchor="e"
    )
    destination_label.grid(row=1, column=0, sticky=tk.E, pady=5)

    destination_entry = ttk.Combobox(
        input_frame, textvariable=dest_var, values=merge_dest_history
    )
    destination_entry.grid(row=1, column=1, sticky=tk.W + tk.E, padx=5)

    destination_button = create_styled_button(
        input_frame, "Save As", select_destination
    )
    destination_button.grid(row=1, column=2, padx=5, pady=5)

    mode_frame = ttk.Frame(input_frame)
    mode_frame.grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=10)

    ttk.Radiobutton(
        mode_frame,
        text="Merge Mode",
        variable=operation_mode,
        value="merge",
        command=toggle_operation_mode,
    ).pack(side=tk.LEFT, padx=(0, 10))

    ttk.Radiobutton(
        mode_frame,
        text="Split Mode",
        variable=operation_mode,
        value="split",
        command=toggle_operation_mode,
    ).pack(side=tk.LEFT, padx=(0, 10))

    ttk.Radiobutton(
        mode_frame,
        text="Patch Mode",
        variable=operation_mode,
        value="patch",
        command=toggle_operation_mode,
    ).pack(side=tk.LEFT)

    source_files_check = ttk.Checkbutton(
        input_frame,
        text="Source Files Mode",
        variable=source_files_mode,
        state="normal",
        command=toggle_source_files_mode,
    )
    source_files_check.grid(row=3, column=0, columnspan=2, sticky=tk.W, pady=(0, 5))

    overwrite_check = ttk.Checkbutton(
        input_frame,
        text="Overwrite Mode",
        variable=overwrite_mode,
        state="disabled",
    )
    overwrite_check.grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(0, 10))

    # Second frame: Actions
    action_frame = ttk.Frame(main_frame)
    action_frame.pack(fill=tk.BOTH, expand=True)
    action_frame.grid_propagate(True)
    action_frame.columnconfigure(0, weight=1)
    action_frame.rowconfigure(1, weight=1)

    progress_bar = ttk.Progressbar(action_frame, variable=progress_var, maximum=100)
    progress_bar.grid(row=0, column=0, sticky="ew", pady=(10, 5))

    def on_closing() -> None:
        """Saves configuration and closes the application."""
        config["geometry"] = root.geometry()
        config["extensions"] = {ext: var.get() for ext, var in extension_vars.items()}
        config["overwrite_mode"] = overwrite_mode.get()
        config["source_files_mode"] = source_files_mode.get()
        config["merge_source_history"] = merge_source_history
        config["merge_dest_history"] = merge_dest_history
        config["split_source_history"] = split_source_history
        config["split_dest_history"] = split_dest_history
        config["patch_source_history"] = patch_source_history
        config["patch_dest_history"] = patch_dest_history
        config["filters"] = filter_rules
        save_config(config)
        root.destroy()

    button_frame = ttk.Frame(action_frame)
    button_frame.grid(row=1, column=0, pady=10, sticky="s")

    options_button = create_styled_button(button_frame, "Options", show_options)
    options_button.pack(side=tk.LEFT, padx=5)

    execute_button = create_styled_button(button_frame, "Execute", run_operation)
    execute_button.pack(side=tk.LEFT, padx=5)

    exit_button = create_styled_button(button_frame, "Exit", on_closing)
    exit_button.pack(side=tk.LEFT, padx=5)

    root.protocol("WM_DELETE_WINDOW", on_closing)

    # Initialize source label based on current mode and checkbox state
    update_source_label()

    root.mainloop()
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(run_cli())
    else:
        sys.exit(run_gui())
