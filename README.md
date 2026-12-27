# Source Code Bundler

A versatile Python utility designed to merge multiple source code files into a single file and split them back into their original directory structure. This tool is particularly useful for feeding large codebases into Large Language Models (LLMs) or for simple archiving purposes.

## Features

- **Merge Mode**: Recursively scans a directory and combines source files into a single text file.
- **Split Mode**: Reconstructs the original file and directory structure from a bundled file.
- **Patch Mode**: Applies standard diff/patch files to a target directory.
- **Source Files Mode**: Select and merge specific individual files (bypasses extension/filter restrictions).
- **Language Support**: Automatically handles comment syntax for headers in Python (`.py`), Rust (`.rs`), C/C++ (`.c`, `.h`, `.cpp`, `.hpp`), CSS (`.css`), and TOML (`.toml`).
- **GUI Interface**: User-friendly graphical interface built with Tkinter.
- **CLI Support**: Command-line interface for batch processing and automation.
- **Configurable**: Select specific file extensions to include/exclude via the Options menu.
- **Safety**: Checks for path traversal attempts during the split process.
- **Token Estimation**: Provides an estimated token count for the bundled content to help size context for LLMs.

![figure_01.png](docs/images/figure_01.png)

![figure_02.png](docs/images/figure_02.png)

![figure_03.png](docs/images/figure_03.png)

![figure_04.png](docs/images/figure_04.png)

## Requirements

- Python 3.8+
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
2. Click **Browse** next to "Source Directory" to choose the folder containing your source code.
3. Click **Save As** next to "Output File" to choose where to save the bundled text file.
4. (Optional) Click **Options** to filter specific file extensions and manage project settings.

### Project Files (Open/Save)

The Options dialog supports saving and loading project files:

1. Click **Options** to open the configuration dialog.
2. **Save Project**: Saves your current settings (extensions, filters, overwrite mode, and recent paths) to a JSON file.
3. **Open Project**: Loads a previously saved project file and restores all settings.
4. **Apply**: Applies changes made in the Options dialog to the global application state.
5. **Cancel**: Discards changes and closes the Options dialog.

Project files store:
- Active operation mode and Source Files Mode state
- Current source and destination paths
- Selected file extensions
- Filter rules and their active states
- Overwrite mode preference
- Per-mode source/destination history (up to 10 entries each)

This allows you to:
- Save different configurations for different projects
- Share project configurations between machines
- Quickly restore your preferred workspace setup
- Backup your settings before making changes

5. Click **Execute**. The application will display the estimated token count upon completion.

### Splitting Files (Unbundle)

1. Select **Split Mode**.
2. Click **Browse** next to "Source File" to select a previously bundled file.
3. Click **Save As** (which acts as a directory selector in this mode) to choose the destination folder for the extracted files.
4. Click **Execute**.

### Applying Patches

1. Select **Patch Mode**.
2. Click **Browse** next to "Patch File" to select your `.patch` or `.diff` file.
3. Click **Save As** (acts as directory selector) to choose the target directory where the patch should be applied.
4. Click **Execute**.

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

- `--extensions` sets the extension list for directory merges (default: `.py .rs .c .h .cpp .hpp .css .toml`).
- `--overwrite` is required to replace an existing output file in merge mode and allows overwriting during split.
- The CLI returns exit code `0` on success and `1` on operational errors.
- `--strip` controls the `patch -p` value for patch mode (default `0`).

### Behavior Notes

- Bundles include a commented header describing the format and reminding agents to preserve original file formatting.
- An empty extension selection or no matching files raises an error instead of producing an empty bundle.
- Output files located inside the source directory are excluded from the merge.
- Source directories under hidden ancestors are supported; hidden subdirectories remain excluded.
- Source lines that resemble bundle markers are escaped during merge and restored during split.
- UTF-8, UTF-16, and UTF-32 files with BOMs are supported; bundles are always written as UTF-8.
- Split mode rejects paths that escape the output directory through `..` or symlinks.

## Configuration

The application stores preferences in `source_code_bundler.json` next to `source_code_bundler.py`, including window geometry, selected extensions, filter rules, and recent paths.

## License

This project is licensed under the MIT License.