# ai-metadata-cleaner

Remove everything from an image that is not needed to render it.

## How it works

This tool uses a **keep-list, not a denylist**. Instead of matching known tag names (`EXIF`, `parameters`, `C2PA`, etc.) that fall out of date as new AI tools appear, it copies only the container blocks a decoder needs to draw the pixels and drops everything else:

- EXIF, GPS, camera make/model/serial, MakerNotes, timestamps
- XMP, IPTC, Photoshop 8BIM, ICC colour profiles (optional `--keep-icc`)
- C2PA / JUMBF content credentials
- JPEG/PNG comments and Stable Diffusion `parameters` / `prompt` / `workflow` chunks
- Embedded thumbnails (including JFIF and JFXX thumbnails)
- Trailing bytes appended after the image trailer (`EOI`, `IEND`, `RIFF`, GIF trailer)

### Engines

| Formats | Engine | Notes |
| --- | --- | --- |
| **JPEG, PNG, APNG, WebP, GIF** | Pure Python lossless container rebuild | Compressed pixel data is copied byte-for-byte. Zero quality loss, no re-encoding, animation frames and timings preserved, zero external dependencies. |
| **TIFF, AVIF, HEIC/HEIF, JXL, JP2, PSD, RAW (DNG/CR2/CR3/NEF/ARW/...)** | ExifTool (`-all=`) | Requires `exiftool` on `PATH`. |

### Verification

Every file is verified before anything is written:

- **Local rebuilders:** the filter runs a second time on its own output. If the second pass would drop anything, the file fails and no output is written.
- **ExifTool formats:** a read-back scan verifies no metadata groups survived. If anything remains (or ExifTool exits non-zero), no output is written and the exit code is non-zero.

## Limits

Read before relying on this tool:

- **Does not remove invisible pixel watermarks** (SynthID, Stable Diffusion `invisible-watermark`, Tree-Ring) or defeat pixel-based AI classifiers. Those live in the pixels, not the container metadata.
- **Social platforms already re-encode uploads** (Instagram, Facebook, LinkedIn). Cleaning matters when the original file travels directly: DMs, email, cloud links, marketplaces, forums, or portfolios.
- **Removing C2PA removes a provenance signal.** Some platforms and jurisdictions require AI-generated content to be disclosed; stripping metadata does not remove that obligation.

## Installation

Requires Python 3.10+. No third-party Python packages are required.

Run directly as a standalone script:

```bash
chmod +x clean_metadata.py
./clean_metadata.py photo.jpg
```

Or install as a CLI command with `pipx` or `pip`:

```bash
pipx install .
# or
pip install .
```

Optional — install ExifTool only if you need TIFF, AVIF, HEIC, PSD, or RAW support:

```bash
# Debian / Ubuntu
sudo apt install libimage-exiftool-perl

# macOS
brew install exiftool
```

## Usage

```bash
# Clean a single image (-> photo_clean.jpg)
ai-metadata-cleaner photo.jpg

# Overwrite in place (saves photo.jpg.bak unless --no-backup is passed)
ai-metadata-cleaner photo.jpg --inplace

# Clean a directory recursively into an output directory using 4 workers
ai-metadata-cleaner ~/Pictures -r -o ~/clean -j 4

# Audit only, write nothing
ai-metadata-cleaner photo.jpg --dry-run

# CI / pre-commit check (exits 3 if any file contains removable metadata)
ai-metadata-cleaner assets/ -r --check

# Keep colour profile and EXIF Orientation (1 tag only)
ai-metadata-cleaner photo.jpg --keep-icc --keep-orientation

# Machine-readable JSON report to stdout (pipeable to jq)
ai-metadata-cleaner photo.jpg --dry-run --json -
```

## Options

| Flag | Description |
| --- | --- |
| `-o, --output PATH` | Output file (for a single input) or output directory. Cannot be combined with `--inplace`. |
| `--inplace` | Overwrite the original file atomically (creates `.bak` unless `--no-backup`). |
| `--no-backup` | Skip `.bak` creation when using `--inplace`. |
| `-r, --recursive` | Recursively scan directories for supported image extensions. |
| `--keep-icc` | Keep the ICC colour profile (affects rendered colours on wide-gamut images). |
| `--keep-orientation` | Preserve EXIF Orientation (a single 1-tag IFD0 entry for JPEGs) so rotated photos stay upright. |
| `--preserve-timestamps` | Keep the original filesystem mtime (default resets mtime to now). |
| `--dry-run` | Audit only; write nothing. |
| `--check` | Audit only; exit `3` if any file contains removable metadata. |
| `-j, --jobs N` | Number of parallel workers (default: `1`). |
| `--json FILE` | Write a JSON report to `FILE`, or `-` for stdout. |
| `-v, --verbose` | Show all dropped blocks and warnings without truncation. |
| `-q, --quiet` | Only print failures, skipped files, and the summary line. |
| `-V, --version` | Print version and exit. |

## Pre-commit hook

Add to `.pre-commit-config.yaml` to block or clean staged images automatically:

```yaml
repos:
  - repo: https://github.com/mubaid/ai-metadata-cleaner
    rev: main
    hooks:
      - id: ai-metadata-check   # fail commit if metadata is found
      # - id: ai-metadata-clean # or strip metadata in place
```

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | All files cleaned (or `--check` found no removable metadata). |
| `1` | One or more files failed or an input path was missing. |
| `2` | Invalid CLI usage or no image files found. |
| `3` | `--check` detected metadata that would be removed. |

## Development

```bash
pip install -e ".[dev]"
pytest
```

## License

MIT — see [LICENSE](LICENSE).
