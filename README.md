# Source Code Bundler

A versatile Python utility designed to merge multiple source code files into a single file and split them back into their original directory structure. This tool is particularly useful for feeding large codebases into Large Language Models (LLMs) or for simple archiving purposes.

## Features

- **Merge Mode**: Recursively scans a directory and combines source files into a single text file.
- **Split Mode**: Reconstructs the original file and directory structure from a bundled file.
- **Patch Mode**: Applies standard diff/patch files to a target directory.
- **Source Files Mode**: Manage a list of individual files with Add/Remove/Clear actions. GUI mode bypasses extension restrictions and still applies filters; CLI `--source-files` honors `--extensions` when provided.
- **Language Support**: Automatically handles comment syntax for headers in Python (`.py`), Rust (`.rs`), C/C++ (`.c`, `.h`, `.cpp`, `.hpp`), CSS (`.css`), and TOML (`.toml`).
- **GUI Interface**: Styled graphical interface built with Tkinter, including a menu bar, status bar, validation feedback, and background operations with cancellation.
- **CLI Support**: Command-line interface for batch processing and automation.
- **Configurable**: Select which file extensions to include via the Options menu; use the Filters tab to exclude files or directories.
- **Safety**: Checks for path traversal attempts during the split process.
- **Token Estimation**: Provides an estimated token count for the bundled content to help size context for LLMs.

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
5. (Optional) Click **Options** to configure extensions and filters.
6. Click **Merge**. Long operations show progress and can be cancelled with **Cancel**.

### Project Files (Open/Save)

Project actions are available from the **File** menu:

- **Open Project…** (`Ctrl+O`)
- **Save Project…** (`Ctrl+S`)
- **Recent Projects** for quick access to previously saved projects

Project files store:

- Active operation mode and Source Files Mode state
- Current source and destination paths
- Selected file extensions
- Filter rules and their active states
- Overwrite mode preference
- Per-mode source/destination history (up to 10 entries each)

### Options Dialog

- The **Extensions** tab uses standard checkboxes.
- The **Filters** tab provides Add, Edit, Remove, and Toggle buttons; double-clicking a rule also opens the editor.
- Changes are staged locally: use **OK** or **Apply** to commit them, or **Cancel** to discard them.

### Splitting Files (Unbundle)

1. Select **Split Mode**.
2. Click **Browse** next to "Source File" to select a previously bundled file.
3. Click **Select** next to "Output Directory" to choose the destination folder.
4. Click **Split**.
5. (Optional) Enable **Overwrite existing files** to replace conflicting files; otherwise conflicting files are renamed with a numeric suffix.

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
# Merge a directory
python source_code_bundler.py --merge /path/to/source bundle.py

# Merge specific files (Source Files Mode)
python source_code_bundler.py --merge "src/a.py;src/b.py" bundle.py --source-files

# Split a bundle (add --overwrite to replace existing files)
python source_code_bundler.py --split bundle.py /path/to/output --overwrite

# Apply a patch with two leading path components stripped
python source_code_bundler.py --patch changes.patch /path/to/target --strip 2
```

- `--extensions` sets included extensions for directory merges and, with `--source-files`, filters the listed files. Directory merges default to `.py .rs .c .h .cpp .hpp .css .toml`; source-files mode includes all listed files when this option is omitted.
- `--overwrite` is required to replace an existing output file in merge mode and allows overwriting during split. Without `--overwrite`, split conflicts are renamed with a numeric suffix.
- `--quiet` suppresses informational output while preserving exit codes.
- `--version` prints the application version and exits.
- `--help` includes usage examples.
- The CLI returns exit code `0` on success and `1` on operation failures; argparse usage errors exit `2`.
- `--strip` controls the `patch -p` value for patch mode (default `0`).

### Behavior Notes

- Bundles include a commented header describing the format and reminding agents to preserve original file formatting.
- The GUI uses a consistent light theme and enables Windows high-DPI awareness when available.
- GUI merge, split, and patch operations run in the background; merges are atomic and clean up temporary output on cancellation. Split cancellation may leave files already written; patch cancellation terminates the patch process.
- In the GUI, merging replaces an existing output file without prompting; the overwrite option affects Split only, and Split without it renames conflicting files (for example, `file_1.txt`).
- An empty extension selection or no matching files raises an error instead of producing an empty bundle.
- Output files located inside the source directory are excluded from the merge.
- Source directories under hidden ancestors are supported; hidden subdirectories remain excluded.
- Source lines that resemble bundle markers are escaped during merge and restored during split.
- UTF-8, UTF-16, and UTF-32 files with BOMs are supported; bundles are always written as UTF-8 and original encodings/BOMs are not restored on split.
- Split mode rejects paths that escape the output directory through `..` or symlinks.

## Configuration

The application stores preferences in `source_code_bundler.json` next to `source_code_bundler.py`, including window geometry, selected extensions, filter rules, and recent paths.

## License

This project is licensed under the MIT License.
