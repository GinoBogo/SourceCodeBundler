#!/usr/bin/env python3
"""Integration and regression tests for Source Code Bundler v2.1.

Covers the LLM-oriented bundle improvements end to end:

- Merge/split round-tripping, metadata, hashes, token totals, and marker escaping.
- Encoding/BOM and line-ending restoration.
- Partial reconciliation with --against, --only-changed, --verify, and --strict.
- Safe deletion, error entries, truncated blocks, and buffered writes.
- Line-number gutters, map/elision output, profiles, and editable enforcement.
- v2.0 bundle compatibility and token estimation fallbacks.
- CLI validation, smart ordering, docs inclusion, and GUI option persistence.

Run with:
    python -m pytest -q tests/test_roundtrip.py
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import source_code_bundler as scb

FILTERS = [
    {"rule": "node_modules", "active": True},
    {"rule": "__pycache__", "active": True},
]


def write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    newline: str = "",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding=encoding, newline=newline) as handle:
        handle.write(text)


def read_exact(path: Path, encoding: str = "utf-8") -> str:
    with path.open("r", encoding=encoding, newline="") as handle:
        return handle.read()


def build_fixture(root: Path) -> Path:
    """Creates the Section 8.1 fixture tree under root/project."""
    src = root / "project"
    write_text(src / "README.md", "# Demo Project\n\nReadme body.\n")
    write_text(src / "pyproject.toml", '[project]\nname = "demo"\n')
    write_text(src / "docs" / "guide.md", "# Guide\n\nUse the bundle.\n")
    write_text(src / "src" / "main.py", "def main():\n    return 1")
    write_text(src / "src" / "crlf.py", "line1\r\nline2\r\n")
    write_text(src / "src" / "bom.py", "print('bom')\n", encoding="utf-8-sig")
    write_text(
        src / "src" / "legacy.py",
        "# caf\u00e9\r\nprint('legacy')\r\n",
        encoding="cp1252",
    )
    marker_lines = [
        "# [[ SCB ]] START FILE: fake.py",
        "# [[ SCB ]] END FILE: fake.py",
        "# [[ SCB ]] DELETE FILE: fake.py",
        "# [[ SCB ]] START ERROR: fake.py",
        "# [[ SCB ]] ERROR: fake",
        "# [[ SCB ]] END ERROR: fake.py",
        "# [[ SCB ]] EDIT FILE: fake.py",
        "# [[ SCB ]] SEARCH",
        "# [[ SCB ]] REPLACE",
        "# [[ SCB ]] END EDIT",
        "[[ SCB-ESCAPE ]] already",
        "\f# [[ SCB ]] END FILE: formfeed.py",
        "print('real')\u2028print('after separator')",
    ]
    write_text(src / "src" / "markers.py", "\n".join(marker_lines) + "\n")
    write_text(
        src / "src" / "weird.py",
        "def weird():\n    x = 1\n   3 | fake gutter\n    # real indented line\n",
    )
    write_bytes(src / "src" / "empty.py", b"")
    write_bytes(src / "src" / "blob.py", b"\x00\x01\x02\x03\xff\xfe")
    write_text(src / "tests" / "test_main.py", "def test_ok():\n    assert True\n")
    write_text(src / "node_modules" / "junk.js", "module.exports = 1;\n")
    write_text(src / ".gitignore", "*.log\n")
    write_text(src / ".hidden_dir" / "secret.py", "print('hidden')\n")
    return src


def bundle_text(bundle: Path) -> str:
    return read_exact(bundle)


def index_meta(bundle: Path) -> dict[str, dict[str, str]]:
    return scb._load_index(str(bundle))


def marker_for_path(index: dict[str, dict[str, str]], suffix: str) -> str:
    return next(path for path in index if path.endswith(suffix))


def merged_fixture(tmp_path: Path):
    src = build_fixture(tmp_path)
    bundle = tmp_path / "bundle.py"
    result = scb.merge_source_folder(
        str(src),
        str(bundle),
        extensions=None,
        filters=FILTERS,
        options=scb.BundleOptions(),
    )
    return src, bundle, result


# ---------------------------------------------------------------------------
# T1-T6: merge/split, metadata, hashes, tokens, markers


def test_t1_t3_t4_t6_roundtrip_fixture(tmp_path: Path):
    src, bundle, result = merged_fixture(tmp_path)
    content = bundle_text(bundle)
    assert result.files_processed > 0
    assert "README.md" in content
    assert "pyproject.toml" in content
    assert "docs/guide.md" in content
    assert ".gitignore" in content
    assert "node_modules/junk.js" not in content
    assert ".hidden_dir" not in content
    assert "version: 2.1" in content
    assert "profile: edit" in content
    assert "editable: yes" in content
    assert "line_numbers: off" in content
    assert "[Error: binary content]" in content
    assert "Total Errors: 1" in content

    # T4: error entry has no stray START FILE block.
    assert "START FILE: project/src/blob.py" not in content
    assert f"{scb.START_ERROR_MERGE} project/src/blob.py" in content

    out = tmp_path / "out"
    split_result = scb.split_source_code(
        str(bundle), str(out), overwrite=True, filters=FILTERS
    )
    assert split_result.report["structural"] == []
    assert "project/src/blob.py" in split_result.report["error_entries"]
    restored_base = out / src.name
    assert not (restored_base / "src" / "blob.py").exists()
    assert not (restored_base / "node_modules").exists()
    assert not (restored_base / ".hidden_dir").exists()

    # T1/T3/T6: every text file restores by canonical hash, incl. markers.
    original_files = [
        p
        for p in src.rglob("*")
        if p.is_file()
        and p.name != "blob.py"
        and "node_modules" not in p.parts
        and ".hidden_dir" not in p.parts
    ]
    meta = index_meta(bundle)
    for original in original_files:
        rel = original.relative_to(src)
        restored = restored_base / rel
        assert restored.is_file(), rel
        original_text, _ = scb.read_file_text(original)
        restored_text = read_exact(restored)
        assert scb._hash_text(original_text) == scb._hash_text(restored_text), rel
        index_path = f"{src.name}/{rel.as_posix()}"
        assert meta[index_path]["SHA256"] == scb._hash_text(original_text)
        assert meta[index_path]["ENC"] in {"utf-8", "utf-8-sig", "cp1252"}

    # T3 explicit marker/escape equality and no leaked prefix.
    markers_orig = read_exact(src / "src" / "markers.py")
    markers_new = read_exact(restored_base / "src" / "markers.py")
    assert markers_new == markers_orig
    assert markers_orig.count("[[ SCB-ESCAPE ]]") == markers_new.count(
        "[[ SCB-ESCAPE ]]"
    )
    assert not (restored_base / "src" / "fake.py").exists()

    # T4 empty stays empty.
    assert (restored_base / "src" / "empty.py").read_bytes() == b""

    # T5 token totals equal sum of per-file TOKENS.
    total_line = next(
        line for line in content.splitlines() if "Total Content Tokens (est):" in line
    )
    total_tokens = int(total_line.rsplit(":", 1)[1].strip())
    assert (
        sum(int(entry["TOKENS"]) for entry in meta.values() if "TOKENS" in entry)
        == total_tokens
    )
    assert "Token Method: heuristic (content only; markers excluded)" in content


def test_t2_restore_encoding_and_eol_bytes(tmp_path: Path):
    src = build_fixture(tmp_path)
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=None, filters=FILTERS)
    out = tmp_path / "out"
    result = scb.split_source_code(
        str(bundle),
        str(out),
        overwrite=True,
        filters=FILTERS,
        restore_eol=True,
        restore_encoding=True,
    )
    assert result.report["structural"] == []
    base = out / src.name
    for rel in ("src/crlf.py", "src/bom.py", "src/legacy.py"):
        assert (base / rel).read_bytes() == (src / rel).read_bytes(), rel


def test_t2_utf16_bom_restore(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "u16.py", "print('utf16')\n", encoding="utf-16")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    out = tmp_path / "out"
    scb.split_source_code(str(bundle), str(out), overwrite=True, restore_encoding=True)
    restored = out / "project" / "u16.py"
    data = restored.read_bytes()
    assert data.startswith((b"\xff\xfe", b"\xfe\xff"))
    assert data.decode("utf-16") == "print('utf16')\n"


# ---------------------------------------------------------------------------
# T7/T8: partial reconciliation, verify and strict


def test_t7_partial_against_report(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    write_text(src / "b.py", "print('b')\n")
    write_text(src / "c.py", "print('c')\n")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    index = index_meta(bundle)
    a_path = marker_for_path(index, "a.py")
    partial = tmp_path / "edits.py"
    write_text(
        partial,
        f"# {scb.START_FILE_MERGE} {a_path}\n"
        "print('a changed')\n"
        f"# {scb.END_FILE_MERGE} {a_path}\n\n",
    )
    out = tmp_path / "out"
    result = scb.split_source_code(
        str(partial),
        str(out),
        overwrite=True,
        against=str(bundle),
        only_changed=True,
    )
    report = result.report
    assert report["changed"] == [a_path]
    assert report["omitted"] == [p for p in index if p != a_path]
    assert report["new"] == []
    assert report["structural"] == []
    assert report["written"] == [a_path]
    assert read_exact(out / a_path) == "print('a changed')\n"


def test_t8a_truncated_verify_exit_one_no_writes(tmp_path: Path, capsys):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    index = index_meta(bundle)
    a_path = marker_for_path(index, "a.py")
    truncated = tmp_path / "truncated.py"
    lines = bundle_text(bundle).splitlines(keepends=True)
    lines = [line for line in lines if f"END FILE: {a_path}" not in line]
    write_text(truncated, "".join(lines))
    out = tmp_path / "out"

    result = scb.split_source_code(
        str(truncated), str(out), verify=True, against=str(bundle)
    )
    assert result.report["structural"]
    assert any(a_path in item for item in result.report["structural"])
    assert not out.exists()

    with patch.object(
        sys,
        "argv",
        ["source_code_bundler.py", "--split", str(truncated), str(out), "--verify"],
    ):
        assert scb.run_cli() == 1
    captured = capsys.readouterr()
    assert a_path in captured.out
    assert not out.exists()


def test_t8b_strict_mismatch_and_against_changed(tmp_path: Path, capsys):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    index = index_meta(bundle)
    a_path = marker_for_path(index, "a.py")
    modified = tmp_path / "modified.py"
    text = bundle_text(bundle).replace("print('a')", "print('b')", 1)
    write_text(modified, text)
    out = tmp_path / "out"

    result = scb.split_source_code(str(modified), str(out), verify=True, strict=True)
    assert result.report["mismatch"] == [a_path]
    assert result.report["changed"] == [a_path]
    assert not out.exists()

    with patch.object(
        sys,
        "argv",
        [
            "source_code_bundler.py",
            "--split",
            str(modified),
            str(out),
            "--verify",
            "--strict",
        ],
    ):
        assert scb.run_cli() == 1
    capsys.readouterr()

    with patch.object(
        sys,
        "argv",
        [
            "source_code_bundler.py",
            "--split",
            str(modified),
            str(out),
            "--verify",
            "--against",
            str(bundle),
        ],
    ):
        assert scb.run_cli() == 0
    report_out = capsys.readouterr().out
    assert "changed: 1" in report_out
    assert "structural: 0" in report_out


# ---------------------------------------------------------------------------
# T9/T16/T19/T20/T23: delete, error entries, truncation


def test_t9_delete_rules_and_verify(tmp_path: Path):
    out = tmp_path / "out"
    tree = out / "project"
    write_text(tree / "old.py", "print('old')\n")
    write_text(tree / "keep.py", "print('keep')\n")
    (tree / "adir").mkdir(parents=True, exist_ok=True)
    target = tmp_path / "outside.py"
    write_text(target, "outside\n")
    link = tree / "link.py"
    os.symlink(tree / "keep.py", link)

    bundle = tmp_path / "delete.py"
    write_text(
        bundle,
        "\n".join(
            [
                f"# {scb.DELETE_FILE_MERGE} project/old.py",
                f"# {scb.DELETE_FILE_MERGE} ../outside.py",
                f"# {scb.DELETE_FILE_MERGE} project/adir",
                f"# {scb.DELETE_FILE_MERGE} project/link.py",
            ]
        )
        + "\n",
    )
    warnings: list[str] = []
    result = scb.split_source_code(
        str(bundle), str(out), allow_delete=False, warning_callback=warnings.append
    )
    assert (tree / "old.py").exists()
    assert result.report["deleted"] == []
    assert any("not allowed" in warning for warning in warnings)

    result = scb.split_source_code(
        str(bundle), str(out), allow_delete=True, warning_callback=warnings.append
    )
    assert not (tree / "old.py").exists()
    assert target.exists()
    assert (tree / "adir").is_dir()
    assert (tree / "keep.py").exists()
    assert link.is_symlink()
    assert result.report["structural"]
    assert result.report["deleted"] == ["project/old.py"]

    # Verify reports deletion but does not remove.
    write_text(tree / "old.py", "print('old')\n")
    verify_out = tmp_path / "verify_out"
    write_text(verify_out / "project" / "old.py", "print('old')\n")
    verify_bundle = tmp_path / "delete_verify.py"
    write_text(
        verify_bundle,
        f"# {scb.DELETE_FILE_MERGE} project/old.py\n",
    )
    result = scb.split_source_code(
        str(verify_bundle), str(verify_out), allow_delete=True, verify=True
    )
    assert result.report["deleted"] == ["project/old.py"]
    assert (verify_out / "project" / "old.py").exists()


def test_t16_t20_error_entries_never_create_files(tmp_path: Path, capsys):
    # v2.1 error entry produced by merge.
    src = tmp_path / "project"
    write_text(src / "good.py", "print('good')\n")
    write_bytes(src / "blob.py", b"\x00\x01\x02\x03\xff")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    out = tmp_path / "out_v21"
    result = scb.split_source_code(str(bundle), str(out), overwrite=True)
    assert not (out / "project" / "blob.py").exists()
    assert result.report["error_entries"] == ["project/blob.py"]
    assert result.report["structural"] == []
    assert result.files_processed == 1

    # v2.0 bundle: START FILE followed by START ERROR without END FILE.
    old_bundle = tmp_path / "old_bundle.py"
    write_text(
        old_bundle,
        "# [[ SCB ]] FILE INDEX START\n"
        "# project/img.png [Error reading file]\n"
        "# project/ok.py | SIZE: 0.1kb | LINES: 1\n"
        "# [[ SCB ]] FILE INDEX END\n\n"
        "# [[ SCB ]] START FILE: project/img.png\n"
        "# [[ SCB ]] START ERROR: project/img.png\n"
        "# [[ SCB ]] ERROR: Binary content detected: img.png\n"
        "# [[ SCB ]] END ERROR: project/img.png\n\n"
        "# [[ SCB ]] START FILE: project/ok.py\n"
        "print('ok')\n"
        "# [[ SCB ]] END FILE: project/ok.py\n\n",
    )
    old_out = tmp_path / "out_v20"
    result = scb.split_source_code(str(old_bundle), str(old_out), overwrite=True)
    assert not (old_out / "project" / "img.png").exists()
    assert (old_out / "project" / "ok.py").read_bytes() == b"print('ok')\n"
    assert result.report["structural"] == []
    assert "project/img.png" in result.report["error_entries"]

    verify_out = tmp_path / "out_verify"
    with patch.object(
        sys,
        "argv",
        [
            "source_code_bundler.py",
            "--split",
            str(old_bundle),
            str(verify_out),
            "--verify",
        ],
    ):
        assert scb.run_cli() == 0
    capsys.readouterr()
    assert not verify_out.exists()


def test_t23_truncated_block_overwrite_keeps_original(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('original')\n")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    index = index_meta(bundle)
    a_path = marker_for_path(index, "a.py")
    truncated = tmp_path / "truncated.py"
    lines = bundle_text(bundle).splitlines(keepends=True)
    write_text(
        truncated,
        "".join(line for line in lines if f"END FILE: {a_path}" not in line),
    )
    out = tmp_path / "out"
    write_text(out / a_path, "print('original')\n")
    result = scb.split_source_code(
        str(truncated), str(out), overwrite=True, against=str(bundle)
    )
    assert result.report["structural"]
    assert read_exact(out / a_path) == "print('original')\n"


# ---------------------------------------------------------------------------
# T10-T12: line numbers, map/elision, profiles, editable


def test_t10_line_numbers_roundtrip_and_weird_content(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "one.py", "x = 1\n")
    write_text(src / "nine.py", "".join(f"x{i} = {i}\n" for i in range(9)))
    write_text(src / "ten.py", "".join(f"x{i} = {i}\n" for i in range(10)))
    write_text(src / "hundred.py", "".join(f"x{i} = {i}\n" for i in range(100)))
    write_text(src / "thousand.py", "".join(f"x{i} = {i}\n" for i in range(1000)))
    write_text(
        src / "weird.py",
        "def weird():\n   3 | fake gutter\n    # real indented line\n",
    )
    bundle = tmp_path / "numbered.py"
    options = scb.BundleOptions(profile="read", line_numbers=True)
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"], options=options)
    content = bundle_text(bundle)
    assert "profile: read" in content
    assert "line_numbers: on" in content
    assert "editable: no" in content
    assert "   1 | x = 1" in content
    assert "   1 | def weird():" in content
    assert "   2 |    3 | fake gutter" in content
    for line in content.splitlines():
        if scb.START_FILE_MERGE in line or scb.END_FILE_MERGE in line:
            assert not re.match(r"^ *\d+ \| ", line)

    out = tmp_path / "out"
    result = scb.split_source_code(str(bundle), str(out), overwrite=True, force=True)
    assert result.report["structural"] == []
    base = out / src.name
    for name in (
        "one.py",
        "nine.py",
        "ten.py",
        "hundred.py",
        "thousand.py",
        "weird.py",
    ):
        assert (base / name).read_bytes() == (src / name).read_bytes(), name


def test_t10_numbered_bundle_without_gutter_is_refused(tmp_path: Path):
    bundle = tmp_path / "fake_numbered.py"
    write_text(
        bundle,
        "# SOURCE CODE BUNDLER — AGENT READ ME\n"
        "# line_numbers: on\n"
        "# editable: no\n"
        "# [[ SCB ]] START FILE: project/a.py\n"
        "not numbered\n"
        "# [[ SCB ]] END FILE: project/a.py\n",
    )
    out = tmp_path / "out"
    result = scb.split_source_code(str(bundle), str(out), overwrite=True, force=True)
    assert result.report["structural"]
    assert any("no gutter" in item for item in result.report["structural"])
    assert not (out / "project" / "a.py").exists()


def test_t11_map_and_elision_require_force(tmp_path: Path):
    src = tmp_path / "project"
    write_text(
        src / "mod.py",
        "import os\n\n"
        "class Thing:\n"
        '    """Thing docs."""\n'
        "    def method(self, value):\n"
        "        x = value + 1\n"
        "        return x\n\n"
        "def other():\n"
        "    return 42\n",
    )
    long_lines = "".join(f"line_{i} = {i}\n" for i in range(20))
    write_text(src / "long.py", long_lines)

    map_bundle = tmp_path / "map.py"
    scb.merge_source_folder(
        str(src),
        str(map_bundle),
        extensions=[".py"],
        options=scb.BundleOptions(profile="read", line_numbers=False, map_mode=True),
    )
    map_text = bundle_text(map_bundle)
    assert "editable: no" in map_text
    assert "Map: yes" in map_text
    assert "MAP: yes" in map_text
    assert "..." in map_text
    with pytest.raises(ValueError):
        scb.split_source_code(str(map_bundle), str(tmp_path / "out_map"))
    forced = scb.split_source_code(
        str(map_bundle), str(tmp_path / "out_map"), overwrite=True, force=True
    )
    assert forced.report["structural"] == []
    forced_mod = read_exact(tmp_path / "out_map" / "project" / "mod.py")
    assert "class Thing:" in forced_mod
    assert "def method(self, value):" in forced_mod
    assert "x = value + 1" not in forced_mod

    elide_bundle = tmp_path / "elide.py"
    scb.merge_source_folder(
        str(src),
        str(elide_bundle),
        extensions=[".py"],
        options=scb.BundleOptions(profile="read", line_numbers=False, max_file_lines=6),
    )
    elide_text = bundle_text(elide_bundle)
    assert "editable: no" in elide_text
    assert "Elided: yes" in elide_text
    assert "ELIDED: yes" in elide_text
    assert "lines elided by SCB; request the full file" in elide_text
    with pytest.raises(ValueError):
        scb.split_source_code(str(elide_bundle), str(tmp_path / "out_elide"))
    forced = scb.split_source_code(
        str(elide_bundle), str(tmp_path / "out_elide"), overwrite=True, force=True
    )
    assert forced.report["structural"] == []
    restored_long = read_exact(tmp_path / "out_elide" / "project" / "long.py")
    assert "lines elided by SCB" in restored_long


def test_t12_read_profile_without_lossy_flags_is_editable(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    bundle = tmp_path / "read_plain.py"
    scb.merge_source_folder(
        str(src),
        str(bundle),
        extensions=[".py"],
        options=scb.BundleOptions(profile="read", line_numbers=False),
    )
    content = bundle_text(bundle)
    assert "profile: read" in content
    assert "editable: yes" in content
    assert "line_numbers: off" in content
    out = tmp_path / "out"
    result = scb.split_source_code(str(bundle), str(out), overwrite=True)
    assert result.report["structural"] == []
    assert read_exact(out / "project" / "a.py") == "print('a')\n"


@pytest.mark.parametrize(
    "flag", [["--map"], ["--max-file-lines", "10"], ["--line-numbers"]]
)
def test_t12_cli_edit_profile_rejects_lossy_flags(tmp_path: Path, capsys, flag):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    out = tmp_path / "bundle.py"
    args = ["source_code_bundler.py", "--merge", str(src), str(out)] + flag
    with patch.object(sys, "argv", args):
        assert scb.run_cli() == 1
    captured = capsys.readouterr()
    assert "--profile read" in captured.out
    assert not out.exists()


def test_t12_cli_read_profile_no_line_numbers(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    out = tmp_path / "bundle.py"
    with patch.object(
        sys,
        "argv",
        [
            "source_code_bundler.py",
            "--merge",
            str(src),
            str(out),
            "--profile",
            "read",
            "--no-line-numbers",
        ],
    ):
        assert scb.run_cli() == 0
    text = bundle_text(out)
    assert "profile: read" in text
    assert "line_numbers: off" in text
    assert "editable: yes" in text
    restored = tmp_path / "out"
    with patch.object(
        sys,
        "argv",
        [
            "source_code_bundler.py",
            "--split",
            str(out),
            str(restored),
            "--overwrite",
        ],
    ):
        assert scb.run_cli() == 0
    assert read_exact(restored / "project" / "a.py") == "print('a')\n"


# ---------------------------------------------------------------------------
# T13-T14: v2.0 bundles, token modes


def test_t13_v20_bundle_still_splits(tmp_path: Path):
    bundle = tmp_path / "v20.py"
    write_text(
        bundle,
        "# ==============================================================================\n"
        "# SOURCE CODE BUNDLER — AGENT READ ME\n"
        "# ==============================================================================\n"
        "# [[ SCB ]] FILE INDEX START\n"
        "# Total Files: 2\n"
        "#\n"
        "# ./src/legacy.py | SIZE: 0.1kb | LINES: 2\n"
        "# ./src/other.py | SIZE: 0.1kb | LINES: 1\n"
        "# [[ SCB ]] FILE INDEX END\n\n"
        "# [[ SCB ]] START FILE: ./src/legacy.py\n"
        "print('legacy')\n"
        "# [[ SCB ]] END FILE: ./src/legacy.py\n\n"
        "# [[ SCB ]] START FILE: ./src/other.py\n"
        "print('other')\n"
        "# [[ SCB ]] END FILE: ./src/other.py\n\n",
    )
    out = tmp_path / "out"
    result = scb.split_source_code(str(bundle), str(out), overwrite=True)
    assert result.report["structural"] == []
    assert read_exact(out / "src" / "legacy.py") == "print('legacy')\n"
    assert read_exact(out / "src" / "other.py") == "print('other')\n"


def test_t14_tiktoken_fallback_and_none(tmp_path: Path, monkeypatch):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    monkeypatch.setattr(scb, "_TOKEN_ENCODER", None)
    monkeypatch.setattr(scb, "_TOKEN_ENCODER_LOADED", True)
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(
        str(src),
        str(bundle),
        extensions=[".py"],
        options=scb.BundleOptions(token_mode="tiktoken"),
    )
    text = bundle_text(bundle)
    assert "Token Method: heuristic (content only; markers excluded)" in text

    none_bundle = tmp_path / "none.py"
    scb.merge_source_folder(
        str(src),
        str(none_bundle),
        extensions=[".py"],
        options=scb.BundleOptions(token_mode="none"),
    )
    none_text = bundle_text(none_bundle)
    assert "Total Content Tokens (est): 0" in none_text
    assert "Token Method: none (content only; markers excluded)" in none_text
    assert index_meta(none_bundle)["project/a.py"]["TOKENS"] == "0"


# ---------------------------------------------------------------------------
# T17-T18/T21-T22/T24: CLI validation, only-changed, buffered safety


def test_t17_against_requires_overwrite_or_verify(tmp_path: Path, capsys):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    partial = tmp_path / "partial.py"
    write_text(
        partial,
        "# [[ SCB ]] START FILE: project/a.py\nprint('new')\n"
        "# [[ SCB ]] END FILE: project/a.py\n",
    )
    out = tmp_path / "out"
    with patch.object(
        sys,
        "argv",
        [
            "source_code_bundler.py",
            "--split",
            str(partial),
            str(out),
            "--against",
            str(bundle),
        ],
    ):
        assert scb.run_cli() == 1
    assert "add --overwrite" in capsys.readouterr().out
    assert not out.exists()

    with patch.object(
        sys,
        "argv",
        [
            "source_code_bundler.py",
            "--split",
            str(partial),
            str(out),
            "--against",
            str(bundle),
            "--verify",
        ],
    ):
        assert scb.run_cli() == 0
    capsys.readouterr()
    assert not out.exists()


def test_t18_only_changed_exact_bytes(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "x = 1\n")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    out = tmp_path / "out"
    target = out / "project" / "a.py"
    write_text(target, "x = 1\n")
    mtime = target.stat().st_mtime_ns
    result = scb.split_source_code(
        str(bundle), str(out), overwrite=True, only_changed=True
    )
    assert result.report["skipped"] == ["project/a.py"]
    assert result.report["written"] == []
    assert result.files_processed == 0
    assert target.stat().st_mtime_ns == mtime
    assert result.report["structural"] == []

    # Different EOL must be written even when only EOL differs.
    src_crlf = tmp_path / "project_crlf"
    write_text(src_crlf / "a.py", "x = 1\r\n")
    bundle_crlf = tmp_path / "bundle_crlf.py"
    scb.merge_source_folder(str(src_crlf), str(bundle_crlf), extensions=[".py"])
    out_crlf = tmp_path / "out_crlf"
    target_crlf = out_crlf / "project_crlf" / "a.py"
    write_text(target_crlf, "x = 1\n")
    result = scb.split_source_code(
        str(bundle_crlf), str(out_crlf), overwrite=True, only_changed=True
    )
    assert result.report["written"] == ["project_crlf/a.py"]
    assert target_crlf.read_bytes() == b"x = 1\r\n"

    # restore-eol: LF disk file gets CRLF written, then second run skips.
    out_eol = tmp_path / "out_eol"
    target_eol = out_eol / "project_crlf" / "a.py"
    write_text(target_eol, "x = 1\n")
    result = scb.split_source_code(
        str(bundle_crlf),
        str(out_eol),
        overwrite=True,
        only_changed=True,
        restore_eol=True,
    )
    assert result.report["written"] == ["project_crlf/a.py"]
    assert target_eol.read_bytes() == b"x = 1\r\n"
    mtime = target_eol.stat().st_mtime_ns
    result = scb.split_source_code(
        str(bundle_crlf),
        str(out_eol),
        overwrite=True,
        only_changed=True,
        restore_eol=True,
    )
    assert result.report["skipped"] == ["project_crlf/a.py"]
    assert target_eol.stat().st_mtime_ns == mtime


def test_t21_partial_edit_with_only_changed_writes_edit(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('old')\n")
    write_text(src / "b.py", "print('b')\n")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    out = tmp_path / "out"
    shutil.copytree(src, out / "project")
    index = index_meta(bundle)
    a_path = marker_for_path(index, "a.py")
    partial = tmp_path / "edits.py"
    write_text(
        partial,
        f"# {scb.START_FILE_MERGE} {a_path}\n"
        "print('new')\n"
        f"# {scb.END_FILE_MERGE} {a_path}\n\n",
    )
    result = scb.split_source_code(
        str(partial),
        str(out),
        overwrite=True,
        against=str(bundle),
        only_changed=True,
    )
    assert result.report["changed"] == [a_path]
    assert result.report["written"] == [a_path]
    assert read_exact(out / a_path) == "print('new')\n"
    assert read_exact(out / "project" / "b.py") == "print('b')\n"


def test_t22_cp1252_restore_twice_skips_second(tmp_path: Path):
    src = tmp_path / "project"
    write_text(
        src / "legacy.py", "# caf\u00e9\r\nprint('legacy')\r\n", encoding="cp1252"
    )
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    out = tmp_path / "out"
    first = scb.split_source_code(
        str(bundle),
        str(out),
        overwrite=True,
        only_changed=True,
        restore_eol=True,
        restore_encoding=True,
    )
    assert first.report["written"] == ["project/legacy.py"]
    target = out / "project" / "legacy.py"
    assert target.read_bytes() == (src / "legacy.py").read_bytes()
    second = scb.split_source_code(
        str(bundle),
        str(out),
        overwrite=True,
        only_changed=True,
        restore_eol=True,
        restore_encoding=True,
    )
    assert second.report["skipped"] == ["project/legacy.py"]
    assert second.report["written"] == []


def test_t24_no_tmp_left_after_cancel_exception_and_skip(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    write_text(src / "b.py", "print('b')\n")
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    out = tmp_path / "out"

    # Cancellation during split.
    def cancel_check() -> bool:
        return True

    with pytest.raises(scb.OperationCancelled):
        scb.split_source_code(
            str(bundle), str(out), overwrite=True, cancel_check=cancel_check
        )
    assert list(out.rglob("*.tmp")) == []

    # Exception while replacing target.
    out_exc = tmp_path / "out_exc"
    with patch.object(scb.os, "replace", side_effect=OSError("replace failed")):
        result = scb.split_source_code(str(bundle), str(out_exc), overwrite=True)
    assert result.report["structural"]
    assert list(out_exc.rglob("*.tmp")) == []

    # Skip path leaves no temp files.
    out_skip = tmp_path / "out_skip"
    write_text(out_skip / "project" / "a.py", "print('a')\n")
    write_text(out_skip / "project" / "b.py", "print('b')\n")
    result = scb.split_source_code(
        str(bundle), str(out_skip), overwrite=True, only_changed=True
    )
    assert result.report["skipped"]
    assert list(out_skip.rglob("*.tmp")) == []


# ---------------------------------------------------------------------------
# Smart ordering, docs visibility, GUI persistence


def test_smart_ordering_and_include_docs_toggle(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "README.md", "# Readme\n")
    write_text(src / "tests" / "test_a.py", "def test_a():\n    pass\n")
    write_text(src / "main.py", "print('main')\n")
    write_text(src / "lib.py", "print('lib')\n")
    write_text(src / "pyproject.toml", "[project]\nname='p'\n")

    smart_bundle = tmp_path / "smart.py"
    scb.merge_source_folder(
        str(src),
        str(smart_bundle),
        extensions=[".py"],
        options=scb.BundleOptions(order="smart"),
    )
    meta = index_meta(smart_bundle)
    ordered = list(meta)
    assert ordered[0] == "project/README.md"
    assert ordered[1] == "project/pyproject.toml"
    assert ordered.index("project/main.py") < ordered.index("project/lib.py")
    assert ordered[-1] == "project/tests/test_a.py"

    no_docs = tmp_path / "no_docs.py"
    scb.merge_source_folder(
        str(src),
        str(no_docs),
        extensions=[".py"],
        options=scb.BundleOptions(include_docs=False),
    )
    no_docs_text = bundle_text(no_docs)
    assert "README.md" not in no_docs_text
    assert "pyproject.toml" not in no_docs_text
    assert "main.py" in no_docs_text


def test_load_bundle_options_sanitizes_and_defaults():
    assert scb._load_bundle_options(None) == scb.BundleOptions()
    loaded = scb._load_bundle_options(
        {
            "profile": "read",
            "line_numbers": True,
            "include_hashes": False,
            "include_docs": False,
            "token_mode": "none",
            "order": "smart",
            "map_mode": True,
            "max_file_lines": 25,
        }
    )
    assert loaded == scb.BundleOptions(
        profile="read",
        line_numbers=True,
        include_hashes=False,
        include_docs=False,
        token_mode="none",
        order="smart",
        map_mode=True,
        max_file_lines=25,
    )
    edit_loaded = scb._load_bundle_options(
        {
            "profile": "edit",
            "line_numbers": True,
            "map_mode": True,
            "max_file_lines": 25,
            "order": "bogus",
            "token_mode": "bogus",
        }
    )
    assert edit_loaded.profile == "edit"
    assert edit_loaded.line_numbers is False
    assert edit_loaded.map_mode is False
    assert edit_loaded.max_file_lines is None
    assert edit_loaded.order == "path"
    assert edit_loaded.token_mode == "heuristic"


def test_gui_llm_options_and_persistence(tmp_path: Path):
    try:
        import tkinter as tk
    except ImportError:
        pytest.skip("Tk is not available")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk is not available")
    root.withdraw()
    try:
        app = scb.BundlerGUI(root, {})
        assert app.bundle_options == scb.BundleOptions()

        dialog = scb.OptionsDialog(app)
        dialog.on_profile_change("read")
        dialog.local_line_numbers_var.set(False)
        dialog.local_map_mode_var.set(True)
        dialog.local_include_hashes_var.set(False)
        dialog.local_include_docs_var.set(False)
        dialog.local_token_mode_var.set("none")
        dialog.local_order_var.set("smart")
        dialog.local_max_file_lines_var.set("42")
        dialog.apply()
        dialog.cancel()
        assert app.bundle_options == scb.BundleOptions(
            profile="read",
            line_numbers=False,
            include_hashes=False,
            include_docs=False,
            token_mode="none",
            order="smart",
            map_mode=True,
            max_file_lines=42,
        )

        # Project save/open round-trips LLM and split options.
        app.operation_mode.set("split")
        app.on_mode_change()
        app.source_var.set("/path/bundle.py")
        app.dest_var.set("/path/out")
        app.only_changed.set(True)
        app.verify_only.set(True)
        app.allow_delete.set(True)
        app.strict_split.set(True)
        app.restore_eol.set(True)
        app.restore_encoding.set(True)
        app.force_readonly.set(True)
        app.against_bundle_var.set("/path/original.py")
        project_path = tmp_path / "project.json"
        with (
            patch.object(
                scb.filedialog, "asksaveasfilename", return_value=str(project_path)
            ),
            patch.object(scb.GMessageBox, "showinfo"),
        ):
            app.save_project()
        app.bundle_options = scb.BundleOptions()
        app.only_changed.set(False)
        with (
            patch.object(
                scb.filedialog, "askopenfilename", return_value=str(project_path)
            ),
            patch.object(scb.GMessageBox, "showinfo"),
        ):
            app.open_project()
        assert app.bundle_options.map_mode is True
        assert app.bundle_options.max_file_lines == 42
        assert app.only_changed.get() is True
        assert app.verify_only.get() is True
        assert app.allow_delete.get() is True
        assert app.strict_split.get() is True
        assert app.restore_eol.get() is True
        assert app.restore_encoding.get() is True
        assert app.force_readonly.get() is True
        assert app.against_bundle_var.get() == "/path/original.py"
    finally:
        with patch.object(scb, "save_config"), contextlib.suppress(tk.TclError):
            if root.winfo_exists():
                root.destroy()


# ---------------------------------------------------------------------------
# Regression tests for bug fixes


def test_zip_signature_detects_extensionless_archives(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    bundle = tmp_path / "bundle.txt"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    archive = tmp_path / "archive_noext"
    scb.create_zip_archive(archive, bundle, member_name="bundle.txt")

    assert scb.is_zip_archive(archive) is True
    assert scb.zip_requires_password(archive) is False

    out = tmp_path / "out"
    scb.split_source_code(str(archive), str(out), overwrite=True)
    assert read_exact(out / "project" / "a.py") == "print('a')\n"


@pytest.mark.skipif(
    shutil.which("zip") is None or shutil.which("unzip") is None,
    reason="system zip/unzip required for encrypted archives",
)
def test_zip_password_detection_extensionless(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('secret')\n")
    bundle = tmp_path / "bundle.txt"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    archive = tmp_path / "secret_archive"
    scb.create_zip_archive(
        archive, bundle, member_name="bundle.txt", password="secret"
    )

    assert scb.is_zip_archive(archive) is True
    assert scb.zip_requires_password(archive) is True

    out_wrong = tmp_path / "wrong"
    with pytest.raises(ValueError):
        scb.split_source_code(
            str(archive), str(out_wrong), overwrite=True, password="wrong"
        )
    assert not (out_wrong / "project" / "a.py").exists()

    out_ok = tmp_path / "ok"
    scb.split_source_code(str(archive), str(out_ok), overwrite=True, password="secret")
    assert read_exact(out_ok / "project" / "a.py") == "print('secret')\n"


def test_filters_match_bundle_relative_paths_only(tmp_path: Path):
    src = tmp_path / "dist" / "project"
    write_text(src / "keep.py", "print('keep')\n")
    write_text(src / "src" / "main.py", "print('main')\n")
    write_text(src / "node_modules" / "junk.py", "print('junk')\n")

    bundle = tmp_path / "bundle.py"
    filters = [
        {"rule": "dist", "active": True},
        {"rule": "node_modules", "active": True},
    ]
    scb.merge_source_folder(
        str(src), str(bundle), extensions=[".py"], filters=filters
    )
    content = bundle_text(bundle)
    assert "project/keep.py" in content
    assert "project/src/main.py" in content
    assert "project/node_modules/junk.py" not in content

    out = tmp_path / "build" / "out"
    scb.split_source_code(
        str(bundle),
        str(out),
        overwrite=True,
        filters=[{"rule": "build", "active": True}],
    )
    assert read_exact(out / "project" / "keep.py") == "print('keep')\n"
    assert read_exact(out / "project" / "src" / "main.py") == "print('main')\n"

    file_root = tmp_path / "dist" / "app"
    keep_file = file_root / "keep.py"
    dropped_file = file_root / "sub" / "drop.py"
    write_text(keep_file, "print('keep')\n")
    write_text(dropped_file, "print('drop')\n")
    file_bundle = tmp_path / "files_bundle.py"
    scb.merge_source_files(
        [str(keep_file), str(dropped_file)],
        str(file_bundle),
        extensions=[".py"],
        filters=[
            {"rule": "dist", "active": True},
            {"rule": "sub", "active": True},
        ],
    )
    file_content = bundle_text(file_bundle)
    assert "keep.py" in file_content
    assert "drop.py" not in file_content
    assert scb._matches_filter(Path("/tmp/dist/project/a.py"), filters) is False
    assert scb._matches_filter(Path("project/a.py"), filters) is False
    assert scb._matches_filter(Path("node_modules/a.py"), filters) is True

    # A rule matching the merged folder's own name filters the whole tree.
    with pytest.raises(ValueError):
        scb.merge_source_folder(
            str(src),
            str(tmp_path / "none.py"),
            extensions=[".py"],
            filters=[{"rule": "project", "active": True}],
        )


def test_bare_markers_accepted_and_escaped(tmp_path: Path):
    src = tmp_path / "project"
    original = (
        "print('before')\n"
        "[[ SCB ]] START FILE: fake.py\n"
        "print('after')\n"
    )
    write_text(src / "a.py", original)
    bundle = tmp_path / "bundle.py"
    scb.merge_source_folder(str(src), str(bundle), extensions=[".py"])
    content = bundle_text(bundle)
    assert f"{scb.CONTENT_ESCAPE_PREFIX}[[ SCB ]] START FILE: fake.py" in content

    out = tmp_path / "restored"
    scb.split_source_code(str(bundle), str(out), overwrite=True)
    assert read_exact(out / "project" / "a.py") == original

    hand_bundle = tmp_path / "hand_bundle.py"
    write_text(
        hand_bundle,
        "[[ SCB ]] START FILE: project/one.py\n"
        "print('one')\n"
        "[[ SCB ]] END FILE: project/one.py\n\n"
        "[[ SCB ]] START FILE: project/two.py\n"
        "print('two')\n"
        "[[ SCB ]] END FILE: project/two.py\n",
    )
    out_hand = tmp_path / "hand_out"
    result = scb.split_source_code(str(hand_bundle), str(out_hand), overwrite=True)
    assert result.report["structural"] == []
    assert read_exact(out_hand / "project" / "one.py") == "print('one')\n"
    assert read_exact(out_hand / "project" / "two.py") == "print('two')\n"


def test_error_marker_lookalike_preserved_in_block(tmp_path: Path):
    bundle = tmp_path / "bundle.py"
    write_text(
        bundle,
        "# [[ SCB ]] START FILE: project/a.py\n"
        "print('before')\n"
        "# [[ SCB ]] ERROR: note\n"
        "print('after')\n"
        "# [[ SCB ]] END FILE: project/a.py\n",
    )
    out = tmp_path / "out"
    result = scb.split_source_code(str(bundle), str(out), overwrite=True)
    assert result.report["structural"] == []
    assert read_exact(out / "project" / "a.py") == (
        "print('before')\n# [[ SCB ]] ERROR: note\nprint('after')\n"
    )


def test_map_leading_lines_get_sentinel():
    python_map = scb._map_python(
        '"""Module docstring."""\n'
        "# Copyright\n"
        "\n"
        "import os\n"
        "\n"
        "def f():\n"
        "    return os.name\n"
    )
    assert python_map.startswith("...\n")
    assert "import os" in python_map

    c_map = scb._map_content(
        "/* header */\n"
        "#include <stdio.h>\n"
        "#include <stdlib.h>\n"
        "int main(void) { return 0; }\n",
        ".c",
    )
    assert c_map.startswith("...\n")
    assert "#include <stdio.h>" in c_map


def test_cli_zip_member_name_is_stem(tmp_path: Path):
    src = tmp_path / "project"
    write_text(src / "a.py", "print('a')\n")
    output = tmp_path / "x.zip"
    with patch.object(
        sys, "argv", ["source_code_bundler.py", "--merge", str(src), str(output)]
    ):
        assert scb.run_cli() == 0
    with zipfile.ZipFile(output) as archive:
        assert archive.namelist() == ["x"]


def test_config_schema_guards(tmp_path: Path):
    assert scb._dedupe_filter_rules(["x"]) == []
    assert scb._dedupe_filter_rules({"rule": "x"}) == []
    assert scb._dedupe_filter_rules([{"rule": "x"}, "bad", None]) == [
        {"rule": "x", "active": True}
    ]
    assert scb._copy_filter_rules(None) == []
    assert scb._copy_filter_rules(["x"]) == []
    assert scb._copy_filter_rules({"a": 1}) == []
    assert scb._copy_filter_rules([{"rule": "x", "active": False}]) == [
        {"rule": "x", "active": False}
    ]
    assert scb._str_history("abc") == []
    assert scb._str_history(None) == []
    assert scb._str_history([1, "a", 3], limit=2) == ["1", "a"]

    try:
        import tkinter as tk
    except ImportError:
        pytest.skip("Tk is not available")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk is not available")
    root.withdraw()
    try:
        app = scb.BundlerGUI(
            root,
            {
                "extensions": [".py"],
                "filters": ["x"],
                "merge_source_history": 5,
                "recent_projects": {"a": 1},
                "geometry": 123,
            },
        )
        assert app.filter_rules == []
        assert app.merge_source_history == []
        assert app.recent_projects == []
        assert ("All files", "*") in app._build_filetypes()
        app._apply_project_config(
            {
                "extensions": [".py"],
                "filters": ["x"],
                "merge_source_history": 5,
            }
        )
        assert app.filter_rules == []

        dialog = scb.OptionsDialog(app)
        dialog.on_profile_change("read")
        dialog.local_max_file_lines_var.set("1")
        with patch.object(scb.GMessageBox, "showwarning") as warning:
            dialog.apply()
        warning.assert_called_once()
        assert app.bundle_options.max_file_lines is None
        dialog.cancel()
    finally:
        with patch.object(scb, "save_config"), contextlib.suppress(tk.TclError):
            if root.winfo_exists():
                root.destroy()
