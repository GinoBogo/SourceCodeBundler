# Source Code Bundler

A versatile Python utility designed to merge multiple source code files into a single file and split them back into their original directory structure. This tool is particularly useful for feeding large codebases into Large Language Models (LLMs) or for simple archiving purposes.

## Features

- **Merge Mode**: Recursively scans a directory (or a selected file list) and writes a self-describing bundle with a file index, hashes, token estimates, encodings and EOL metadata.
- **Split Mode**: Reconstructs files from a bundle or a partial LLM return. Supports reconciliation (`--against`), exact-byte skip (`--only-changed`), dry verification (`--verify`) and safe deletion (`--allow-delete`).
- **Patch Mode**: Applies standard diff/patch files to a target directory.
- **LLM Profiles**: `edit` (default, lossless round-tripping) and `read` (line numbers, map/skeleton and elision for reading large repos).
- **LLM Metadata**: SHA256 index hashes, token estimates, original encoding/EOL tags, Path Base guidance, and a partial-return protocol in the header.
- **Source Files Mode**: Manage a list of individual files with Add/Remove/Clear actions. GUI mode bypasses extension restrictions and still applies filters; CLI `--source-files` honors `--extensions` when provided.
- **Language Support**: Handles comment syntax for Python, shell, TOML, YAML, C/C++, JS/TS, Go, Java, C#, Ruby, PHP, CSS, SQL, HTML/XML, Markdown and plain text.
- **Docs and Manifests**: README, license, changelog, requirements and common manifests are included by default even when an extension filter is active (`README*`, `*.md`, `pyproject.toml`, `package.json`, `go.mod`, `Makefile`, `.gitignore`, etc.). Disable with `--no-include-docs` or the GUI LLM options.
- **GUI Interface**: Styled Tkinter interface with menu bar, status bar, validation feedback, background operations with cancellation, and persistent LLM/split options.
- **CLI Support**: Command-line interface for batch processing and automation.
- **Safety**: Path traversal and symlink escapes are rejected; split writes are buffered and incomplete blocks are discarded rather than truncating existing files.

<p align="center">
  <img src="docs/images/figure_01.png" alt="Merge mode main window">
</p>

<p align="center">
  <img src="docs/images/figure_02.png" alt="Source Files Mode">
</p>

<p align="center">
  <img src="docs/images/figure_03.png" alt="Options dialog">
</p>

<p align="center">
  <img src="docs/images/figure_04.png" alt="Split mode">
</p>

<p align="center">
  <img src="docs/images/figure_05.png" alt="Patch mode">
</p>

## Requirements

- Python 3.9+
- Tkinter (required for GUI mode only)
- System `patch` command (required for Patch Mode)
- Optional: `tiktoken` for token estimates (`pip install tiktoken`; first use may download its encoding table, or set `TIKTOKEN_CACHE_DIR` for offline use). If unavailable, SCB falls back to a heuristic and records the method actually used.

## Installation

1. Clone the repository or download the script.
2. Ensure the script has execution permissions (optional on Linux/macOS):
    ```bash
    chmod +x source_code_bundler.py
    ```

## Usage

Run the script without arguments to launch the Graphical User Interface (GUI):

```bash
./source_code_bundler.py
# or
python source_code_bundler.py
```

### Merging Files (Bundle)

1. Select **Merge Mode**.
2. For a directory merge, click **Browse** next to "Source Directory" to choose the folder.
3. For individual files, enable **Source Files Mode** and use **Add**, **Remove**, and **Clear** to manage the list.
4. Click **Select** next to "Output File" to choose the output bundle path.
5. (Optional) Click **Options** to configure extensions, filters, and the **LLM** tab (profile, hashes, docs, token mode, ordering, line numbers, map, max file lines).
6. Click **Merge**. Long operations show progress and can be cancelled with **Cancel**. If the output file exists, the GUI asks before overwriting it.

### Project Files (Open/Save)

Project actions are available from the **File** menu:

- **Open Project…** (`Ctrl+O`)
- **Save Project…** (`Ctrl+S`)
- **Recent Projects** for quick access to previously saved projects

Project files store:

- Active operation mode and Source Files Mode state
- Current source and destination paths
- Selected file extensions and filter rules
- Overwrite mode preference
- LLM bundle options and split flags (`bundle_options`, `allow_delete`, `only_changed`, `verify_only`, `strict_split`, `restore_eol`, `restore_encoding`, `force_readonly`, `against_bundle`)
- Per-mode source/destination history (up to 10 entries each)

### Options Dialog

- The **Extensions** tab uses standard checkboxes.
- The **Filters** tab provides Add, Edit, Remove, and Toggle buttons; double-clicking a rule also opens the editor. Suggested exclusions: `*.lock`, `node_modules`, `dist`, `build`, `.venv`, `__pycache__` (not applied automatically).
- Filter rules match the file basename or any component of the bundle-relative path (the path shown in bundle markers and the index), never ancestors of the source or output location. A rule equal to the merged folder's own name matches the whole tree, consistently for merge and split.
- The **LLM** tab configures the bundle profile, index hashes, docs inclusion, line-number gutter, token mode, ordering, map mode and max file lines. Map and elision controls are available only in the `read` profile.
- Changes are staged locally: use **OK** or **Apply** to commit them, or **Cancel** to discard them.

### Splitting Files (Unbundle)

1. Select **Split Mode**.
2. Click **Browse** next to "Source File" to select a previously bundled file or a partial LLM return.
3. Click **Select** next to "Output Directory" to choose the destination folder.
4. (Optional) Set **Against Bundle** to the original bundle to reconcile changed/identical/new/omitted files. With **Against** you must enable **Overwrite** or **Verify only**.
5. (Optional) Use **Only changed** to skip files whose would-be bytes already match disk, **Verify only** to check without writing, **Allow delete** for `DELETE FILE` markers, **Restore EOL**/**Restore encoding**, **Force read-only** for non-editable bundles, and **Strict hashes** to fail on returned-index hash mismatches.
6. Click **Split**. Files with identical bytes are reported as `skipped` and skipped when `Only changed` is active.

### Applying Edit Blocks

1. Select **Edit Mode**.
2. Choose the bundle containing `EDIT FILE` / `SEARCH` / `REPLACE` / `END EDIT` blocks and the target directory.
3. **Dry run (preview only)** is enabled by default; disable it to write changes.
4. Click **Apply Edits**. Matching is exact and case-sensitive; ambiguous matches fail unless **Allow multiple matches** is enabled.

### Applying Patches

1. Select **Patch Mode**.
2. Click **Browse** next to "Patch File" to select your `.patch` or `.diff` file.
3. Click **Select** next to "Target Directory" to choose where the patch should be applied.
4. Click **Patch**.

### Keyboard Shortcuts

- `Ctrl+O`: Open Project
- `Ctrl+S`: Save Project
- `F5`: Run the current operation
- `Esc`: Cancel a running operation
- `Ctrl+Q`: Exit

### Command-Line Interface (CLI)

For non-interactive use, pass an operation argument:

```bash
# Merge a directory with the default edit profile
python source_code_bundler.py --merge /path/to/source bundle.py

# Merge only changed/selected edits from a partial bundle into an existing tree
python source_code_bundler.py --split edits.py /path/to/output \
    --against bundle.py --overwrite --only-changed --allow-delete

# Read-only reconciliation / verification (creates nothing)
python source_code_bundler.py --split edits.py /path/to/output \
    --against bundle.py --verify

# Merge a reading map with line numbers/elision (read profile)
python source_code_bundler.py --merge /path/to/source map.py \
    --profile read --map --max-file-lines 200

# Merge specific files (Source Files Mode)
python source_code_bundler.py --merge "src/a.py;src/b.py" bundle.py --source-files

# Split a bundle (add --overwrite to replace existing files)
python source_code_bundler.py --split bundle.py /path/to/output --overwrite

# Apply a patch with two leading path components stripped
python source_code_bundler.py --patch changes.patch /path/to/target --strip 2
```

- `--extensions` sets included extensions for directory merges and, with `--source-files`, filters the listed files. Directory merges default to `.py .rs .c .h .cpp .hpp .css .toml .js .jsx .ts .tsx .go .java .cs .rb .php .sh .sql .html .md .txt .json .yaml .yml .ini .cfg`; source-files mode includes all listed files when this option is omitted.
- `--include-docs` / `--no-include-docs` toggles inclusion of context files (`README*`, `LICENSE*`, `CHANGELOG*`, `CONTRIBUTING*`, manifests, `Makefile`, `Dockerfile`, `.gitignore`, `.editorconfig`, `*.md`) regardless of extension. Secrets such as `.env` are never auto-included.
- `--overwrite` is required to replace an existing output file in merge mode, allows overwriting during split, and is required with `--against` unless `--verify` is used. Without `--overwrite`, split conflicts are renamed with a numeric suffix.
- `--profile edit` (default) forbids `--line-numbers`, `--map`, and `--max-file-lines`, which break round-tripping. `--profile read` permits them and enables line numbering by default unless `--no-line-numbers` is passed.
- `--hashes` / `--no-hashes` toggles SHA256 fields in the file index.
- `--tokens {heuristic,tiktoken,none}` selects token estimation; the index records the actual method used.
- `--order {path,smart}` selects alphabetical order (default) or smart ordering (docs/manifests, entry points, source, tests).
- Split-only options: `--against ORIGINAL_BUNDLE`, `--only-changed`, `--verify`, `--strict`, `--allow-delete`, `--restore-eol`, `--restore-encoding`, `--line-numbers/--no-line-numbers`, `--force`.
- `--only-changed` skips a file only when the exact bytes that would be written equal the bytes already on disk. It does not consult the index and works with or without `--against`.
- `--verify` performs no writes and creates no output directories; it exits `1` if structural problems (unclosed/mismatched blocks, unsafe paths, numbering mismatch) are reported.
- `--strict` additionally exits `1` when a returned bundle's own index hash disagrees with a block; `--against` reports legitimate changes without failing.
- Split refuses bundles with `editable: no` (numbered, mapped, or elided) unless `--force` is passed.
- `--quiet` suppresses informational output while preserving exit codes.
- `--version` prints the application version and exits.
- `--help` includes usage examples.
- The CLI returns exit code `0` on success and `1` on operation failures; argparse usage errors exit `2`.
- `--strip` controls the `patch -p` value for patch mode (default `0`).
- `--zip` writes merge output as a ZIP archive (or reads a ZIP archive during split); add `--password` (or set `SCB_ZIP_PASSWORD`) for optional password protection. Unencrypted ZIP support uses only the Python standard library; password protection requires system `zip`/`unzip`. ZIP inputs are also detected by signature even without a `.zip` extension.

### Bundle Format (v2.1)

- Header metadata records `format`, `version`, `profile`, derived `editable`, and `line_numbers`.
- The FILE INDEX lists per-file `SIZE | LINES | TOKENS | SHA256 | ENC | EOL` plus optional `MAP`/`ELIDED` markers, and records total token count/method, error count, Path Base, and any lossy-mode notices.
- Hashes describe the canonical file text (LF-normalized, guaranteed final newline). Line-ending or encoding differences are tracked separately via `EOL`/`ENC`.
- Return protocol asks an agent for only changed/new complete FILE BLOCKS and `DELETE FILE` markers for removals.
- `[[ SCB-ESCAPE ]]` protects marker-like source lines; split strips that prefix tolerantly.
- v2.1 split still reads v2.0 bundles (including old error entries, which no longer create spurious output files). Default v2.1 edit-profile bundles remain readable by the v2.0 parser; read-profile bundles are marked non-editable.

### Behavior Notes

- The GUI uses a consistent light theme and enables Windows high-DPI awareness when available.
- GUI merge, split, and patch operations run in the background; merges are atomic and clean up temporary output on cancellation.
- Split writes are buffered per block and committed atomically only at a matching `END FILE` marker. Truncated/unclosed/mismatched blocks are discarded with a structural report, so existing files survive truncation. Skipped and error blocks create nothing and consume no duplicate-name suffixes.
- Split rejects symlink path components for writes and deletes; path containment is checked before symlink probing. Directory and special-file deletions are refused; only regular files can be deleted with `--allow-delete`.
- An empty extension selection or no matching files raises an error instead of producing an empty bundle.
- Output files located inside the source directory are excluded from the merge.
- Source directories under hidden ancestors are supported; hidden subdirectories remain excluded, while root context files like `.gitignore`/`.editorconfig` are included when docs are enabled.
- UTF-8, cp1252, latin-1, and BOM-detected UTF-16/UTF-32 files are readable; bundles are always UTF-8. Use `--restore-encoding` and `--restore-eol` on split to restore original encodings/BOMs and line-ending styles where possible. Unencodable restored text falls back to UTF-8 with a warning.
- Token estimation uses `cl100k_base` only when `--tokens tiktoken` is requested and `tiktoken` is installed; otherwise the heuristic is used and the index shows `Token Method: heuristic`.

## Configuration

The application stores preferences in `source_code_bundler.json` next to `source_code_bundler.py`, including window geometry, selected extensions, filter rules, recent paths, LLM bundle options, and split/edit flags.

## License

This project is licensed under the MIT License.
