#!/usr/bin/env python3
"""
ai-metadata-cleaner -- remove everything from an image that is not needed
to render it.

The rule
    Keep only the blocks a decoder needs to draw the picture. Discard
    everything else without inspecting its contents: EXIF, GPS, camera
    make/model/serial, MakerNotes, timestamps, XMP, IPTC, Photoshop 8BIM,
    ICC profiles, C2PA/JUMBF content credentials, JPEG/PNG comments,
    Stable Diffusion "parameters"/"prompt"/"workflow" text, thumbnails
    (including JFIF/JFXX thumbnails), and bytes appended after the image data.

    This is a keep-list, not a denylist. Nothing is matched by name or by
    keyword, so there is no list of AI tags to fall out of date.

Engines
    JPEG / PNG / APNG / WebP / GIF  lossless container rebuild, pure Python.
        The compressed pixel data is copied byte-for-byte and only the
        container is rewritten. No re-encode, no quality loss, animation
        frames and timings preserved.
    Everything else (TIFF, AVIF, HEIC, RAW, ...)  ExifTool -all=.

Verification
    The filter is run a second time on its own output. If the second pass
    would drop nothing, the file is clean. For ExifTool-only formats a
    read-back checks that no metadata group survived. If a file cannot be
    cleaned, no output is written and the exit status is non-zero.

Rendering blocks that are kept
    JPEG  quantisation/Huffman/arithmetic tables, frame headers, scan data,
          JFIF (with embedded thumbnail stripped), Adobe APP14 (colour-
          transform signalling, needed for CMYK)
    PNG   IHDR, PLTE, tRNS, IDAT, IEND, gAMA, cHRM, sRGB, bKGD, sBIT,
          cICP, plus APNG acTL, fcTL, fdAT
    WebP  VP8X, VP8, VP8L, ALPH, ANIM, ANMF (VP8X flags recomputed,
          including VP8L alpha)
    GIF   header, colour tables, graphic-control extensions, image
          descriptors, LZW data, NETSCAPE2.0 / ANIMEXTS1.0 loop count,
          trailer
    ICC profiles are dropped unless --keep-icc is given.
    EXIF Orientation is dropped unless --keep-orientation is given (a
    warning is emitted if a non-default Orientation is stripped).

Limits -- read before trusting this
    * Does not remove invisible pixel watermarks (SynthID, Stable
      Diffusion's invisible-watermark, Tree-Ring) or defeat pixel-based
      AI-image classifiers. Those live in the pixels, not the metadata.
    * Instagram/Facebook/LinkedIn re-encode uploads and drop most metadata
      themselves. Cleaning matters when the ORIGINAL file travels: DMs,
      email, cloud links, marketplaces, forums, job applications.
    * Removing C2PA removes a provenance signal. Some platforms and some
      laws expect AI-generated content to be disclosed; stripping the
      manifest does not remove that obligation.

Usage
    ./clean_metadata.py photo.jpg                 # -> photo_clean.jpg
    ./clean_metadata.py photo.jpg --inplace       # overwrite, keeps .bak
    ./clean_metadata.py ~/Pictures -r -o ~/clean  # batch
    ./clean_metadata.py photo.jpg --dry-run       # audit, write nothing
    ./clean_metadata.py photo.jpg --check         # CI/pre-commit check
    ./clean_metadata.py photo.jpg --keep-icc      # keep colour profile

Requires ExifTool only for formats without a local rebuilder.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

__version__ = "1.0.0"

# --------------------------------------------------------------------------
# keep-lists: the only blocks that survive
# --------------------------------------------------------------------------

PNG_KEEP = {
    b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND",
    b"gAMA", b"cHRM", b"sRGB", b"bKGD", b"sBIT", b"cICP",
    b"acTL", b"fcTL", b"fdAT",
}
WEBP_KEEP = {b"VP8X", b"VP8 ", b"VP8L", b"ALPH", b"ANIM", b"ANMF"}
GIF_KEEP_APP = {b"NETSCAPE2.0", b"ANIMEXTS1.0"}

# ExifTool groups that are always metadata, used only for formats without a
# local rebuilder (TIFF/AVIF/HEIC/RAW). Group-level, not tag-level.
METADATA_GROUPS = {
    "EXIF", "ExifIFD", "IFD0", "GPS", "IPTC", "Photoshop", "ICC_Profile",
    "JUMBF", "Jpeg2000", "CBOR", "JSON", "MakerNotes", "IFD1", "Trailer",
    "Adobe", "APP12", "FlashPix", "PrintIM", "Thumbnail", "Interoperability",
    "Canon", "Nikon", "Sony", "Apple", "Samsung", "Olympus", "Panasonic",
    "FujiFilm", "Pentax", "Leica", "Sigma", "Casio", "Minolta", "Kodak",
    "Ricoh", "GoPro", "DJI", "FLIR", "PhaseOne",
}

# Structural IFD0 tags that TIFF/RAW files require to render and ExifTool
# intentionally keeps even after -all=.
STRUCTURAL_IFD0_TAGS = {
    "ImageWidth", "ImageHeight", "BitsPerSample", "Compression",
    "PhotometricInterpretation", "StripOffsets", "SamplesPerPixel",
    "RowsPerStrip", "StripByteCounts", "PlanarConfiguration",
    "TileWidth", "TileLength", "TileOffsets", "TileByteCounts",
    "SubfileType", "ExtraSamples", "SampleFormat", "Predictor",
    "XResolution", "YResolution", "ResolutionUnit", "ColorMap",
    "YCbCrSubSampling", "YCbCrPositioning", "ReferenceBlackWhite",
    "CFARepeatPatternDim", "CFAPattern2", "DNGVersion",
    "DNGBackwardVersion", "DefaultCropOrigin", "DefaultCropSize",
    "ActiveArea", "ColorMatrix1", "ColorMatrix2", "AsShotNeutral",
    "BlackLevel", "WhiteLevel", "LinearizationTable",
}

IMAGE_EXTS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".apng", ".webp", ".gif",
    ".tif", ".tiff", ".avif", ".heic", ".heif", ".bmp", ".jp2", ".jxl",
    ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2", ".psd",
}

FMT_DEFAULT_EXT = {
    "TIFF": ".tif",
    "BMP": ".bmp",
    "PSD": ".psd",
    "AVIF": ".avif",
    "HEIF": ".heic",
    "CR3": ".cr3",
    "JXL": ".jxl",
    "JP2": ".jp2",
}


def label(raw: bytes, limit: int = 40) -> str:
    """Printable rendering of a binary signature (never leak control bytes)."""
    txt = raw[:limit].decode("latin1", "replace")
    return "".join(c if 32 <= ord(c) < 127 else "." for c in txt).strip().rstrip(".")


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


# --------------------------------------------------------------------------
# JPEG EXIF orientation helpers (pure Python, zero dependencies)
# --------------------------------------------------------------------------

def _extract_exif_orientation(payload: bytes) -> int | None:
    """Extract EXIF Orientation (1..8) from an APP1 Exif payload, or None."""
    if not payload.startswith(b"Exif\x00\x00") or len(payload) < 14:
        return None
    tiff = payload[6:]
    if tiff[:2] == b"II":
        endian = "<"
    elif tiff[:2] == b"MM":
        endian = ">"
    else:
        return None
    if struct.unpack(endian + "H", tiff[2:4])[0] != 42:
        return None
    ifd_off = struct.unpack(endian + "I", tiff[4:8])[0]
    if ifd_off + 2 > len(tiff):
        return None
    num_entries = struct.unpack(endian + "H", tiff[ifd_off:ifd_off + 2])[0]
    pos = ifd_off + 2
    for _ in range(num_entries):
        if pos + 12 > len(tiff):
            break
        tag, typ, count = struct.unpack(endian + "HHI", tiff[pos:pos + 8])
        if tag == 0x0112 and typ == 3 and count == 1:
            val = struct.unpack(endian + "H", tiff[pos + 8:pos + 10])[0]
            if 1 <= val <= 8:
                return val
        pos += 12
    return None


def _build_minimal_orientation_app1(orientation: int) -> bytes:
    """Build a minimal 36-byte APP1 Exif segment containing only Orientation."""
    payload = (
        b"Exif\x00\x00"
        b"MM\x00\x2a\x00\x00\x00\x08"
        b"\x00\x01"
        + struct.pack(">HHIHH", 0x0112, 3, 1, orientation, 0)
        + b"\x00\x00\x00\x00"
    )
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


# --------------------------------------------------------------------------
# container walkers
# --------------------------------------------------------------------------

def jpeg_segments(data: bytes):
    """Yield (offset, marker, header_len, total_len) per JPEG segment."""
    i, n = 2, len(data)
    while i < n - 1:
        if data[i] != 0xFF:
            i += 1
            continue
        j = i
        while j < n and data[j] == 0xFF:
            j += 1
        if j >= n:
            break
        marker = data[j]
        if marker == 0xD9:
            yield i, marker, j + 1 - i, j + 1 - i
            return
        if marker in (0x00, 0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            i = j + 1
            continue
        if j + 2 >= n:
            raise ValueError("corrupt JPEG: truncated segment header")
        ln = struct.unpack(">H", data[j + 1:j + 3])[0]
        if ln < 2:
            raise ValueError(f"corrupt JPEG: invalid segment length {ln} for marker 0x{marker:02X}")
        seg_end = j + 1 + ln
        if seg_end > n:
            raise ValueError(f"corrupt JPEG: truncated segment 0x{marker:02X}")
        if marker == 0xDA:                      # SOS: entropy data follows
            k = seg_end
            while k < n:
                if data[k] == 0xFF:
                    if k + 1 >= n:
                        k += 1
                        break
                    nxt = data[k + 1]
                    if nxt == 0xFF:
                        k += 1
                        continue
                    if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:
                        k += 2
                        continue
                    break
                k += 1
            yield i, marker, seg_end - i, k - i
            i = k
            continue
        yield i, marker, j + 3 - i, seg_end - i
        i = seg_end


def png_chunks(data: bytes):
    i, n = 8, len(data)
    while i + 8 <= n:
        ln = struct.unpack(">I", data[i:i + 4])[0]
        typ = data[i + 4:i + 8]
        if ln > n - i - 12:
            raise ValueError(f"corrupt PNG: truncated chunk {label(typ, 4)}")
        yield i, typ, data[i + 8:i + 8 + ln], 12 + ln
        i += 12 + ln
        if typ == b"IEND":
            break


def riff_chunks(data: bytes, limit: int | None = None):
    n = len(data) if limit is None else min(len(data), limit)
    i = 12
    while i + 8 <= n:
        typ = data[i:i + 4]
        ln = struct.unpack("<I", data[i + 4:i + 8])[0]
        if ln > n - i - 8:
            raise ValueError(f"corrupt WebP: truncated chunk {label(typ, 4)}")
        padded = 8 + ln + (ln & 1)
        yield i, typ, data[i + 8:i + 8 + ln], min(padded, n - i)
        i += padded


def gif_blocks(data: bytes):
    """Yield (offset, kind, identifier, total_len, payload) across a GIF."""
    n = len(data)
    if n < 13:
        raise ValueError("corrupt GIF: truncated header")
    i = 13
    if data[10] & 0x80:
        i += 3 * (2 ** ((data[10] & 7) + 1))
    if i > n:
        raise ValueError("corrupt GIF: truncated global colour table")
    yield 0, "header", b"", i, data[:i]
    while i < n:
        b, start = data[i], i
        if b == 0x21:
            if i + 1 >= n:
                raise ValueError("corrupt GIF: truncated extension")
            kind, j, ident, buf = data[i + 1], i + 2, b"", b""
            if kind == 0xFF and j < n:
                sz = data[j]
                if j + 1 + sz > n:
                    raise ValueError("corrupt GIF: truncated application extension")
                ident = data[j + 1:j + 1 + sz]
                j += 1 + sz
            while j < n and data[j]:
                sz = data[j]
                if j + 1 + sz > n:
                    raise ValueError("corrupt GIF: truncated extension sub-block")
                if kind in (0xFF, 0xFE, 0x01):
                    buf += data[j + 1:j + 1 + sz]
                j += 1 + sz
            if j < n and data[j] == 0:
                j += 1
            yield start, f"ext_{kind:02X}", ident, j - start, buf
            i = j
        elif b == 0x2C:
            if i + 10 > n:
                raise ValueError("corrupt GIF: truncated image descriptor")
            j = i + 10
            if data[i + 9] & 0x80:
                j += 3 * (2 ** ((data[i + 9] & 7) + 1))
            if j >= n:
                raise ValueError("corrupt GIF: truncated local colour table")
            j += 1  # LZW minimum code size
            while j < n and data[j]:
                sz = data[j]
                if j + 1 + sz > n:
                    raise ValueError("corrupt GIF: truncated image data sub-block")
                j += 1 + sz
            if j < n and data[j] == 0:
                j += 1
            yield start, "image", b"", j - start, data[start:j]
            i = j
        elif b == 0x3B:
            yield start, "trailer", b"", 1, data[start:start + 1]
            if start + 1 < n:
                yield start + 1, "after_trailer", b"", n - start - 1, data[start + 1:]
            return
        else:
            # Consume contiguous stray bytes until the next valid introducer
            j = i + 1
            while j < n and data[j] not in (0x21, 0x2C, 0x3B):
                j += 1
            yield start, "stray", b"", j - start, data[start:j]
            i = j


# --------------------------------------------------------------------------
# filters: copy render-essential blocks, report everything discarded
# --------------------------------------------------------------------------

def filter_jpeg(data: bytes, keep_icc: bool = False,
                keep_orientation: bool = False) -> tuple[bytes, list, list[str]]:
    out, dropped, warnings, end = bytearray(b"\xff\xd8"), [], [], 0
    has_sof = has_sos = False
    found_orientation: int | None = None
    kept_minimal_orientation = False

    for off, marker, hlen, total in jpeg_segments(data):
        seg = data[off:off + total]
        payload = seg[hlen:]
        end = max(end, off + total)
        if marker == 0xDA:                                   # scan data
            has_sos = True
            out += seg
            continue
        if marker == 0xD9:
            out += b"\xff\xd9"
            continue
        if 0xC0 <= marker <= 0xCF or marker in (0xDB, 0xDC, 0xDD, 0xDE, 0xDF):
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                has_sof = True
            out += seg
            continue
        if marker == 0xE0 and payload[:5] == b"JFIF\x00":
            # Strip any embedded RGB thumbnail from JFIF APP0
            if len(payload) > 14 or (len(payload) >= 14 and payload[12:14] != b"\x00\x00"):
                clean_payload = payload[:12] + b"\x00\x00"
                out += b"\xff\xe0" + struct.pack(">H", len(clean_payload) + 2) + clean_payload
                thumb_bytes = max(0, len(payload) - 14)
                dropped.append(("APP0(JFIF thumbnail)", thumb_bytes))
            else:
                out += seg
            continue
        if marker == 0xEE and payload[:5] == b"Adobe":       # APP14 Adobe
            out += seg
            continue
        if keep_icc and marker == 0xE2 and payload[:12] == b"ICC_PROFILE\x00":
            out += seg
            continue
        if marker == 0xE1 and payload[:6] == b"Exif\x00\x00":
            orient = _extract_exif_orientation(payload)
            if orient is not None and orient != 1:
                if keep_orientation and seg == _build_minimal_orientation_app1(orient):
                    out += seg
                    kept_minimal_orientation = True
                    found_orientation = orient
                    continue
                if found_orientation is None:
                    found_orientation = orient

        name = {0xFE: "COM"}.get(
            marker,
            f"APP{marker - 0xE0}" if 0xE0 <= marker <= 0xEF else f"SEG_{marker:02X}",
        )
        sig = label(payload.split(b"\x00")[0])
        dropped.append((f"{name}({sig})" if sig else name, total))

    if not has_sof or not has_sos:
        raise ValueError("corrupt JPEG: missing frame header (SOF) or scan data (SOS)")

    if found_orientation is not None and found_orientation != 1:
        if keep_orientation and not kept_minimal_orientation:
            # Insert minimal 1-tag Orientation APP1 right after SOI
            minimal = _build_minimal_orientation_app1(found_orientation)
            out[2:2] = minimal
        elif not keep_orientation:
            warnings.append(
                f"EXIF Orientation={found_orientation} was stripped; image may appear "
                "rotated (use --keep-orientation to preserve)"
            )

    if end and end < len(data):
        dropped.append(("TRAILER(after EOI)", len(data) - end))
    if not out.endswith(b"\xff\xd9"):
        out += b"\xff\xd9"
    return bytes(out), dropped, warnings


def filter_png(data: bytes, keep_icc: bool = False,
               keep_orientation: bool = False) -> tuple[bytes, list, list[str]]:
    out, dropped, end = bytearray(data[:8]), [], 8
    has_ihdr = has_idat = False
    for off, typ, payload, total in png_chunks(data):
        end = off + total
        if typ == b"IHDR":
            has_ihdr = True
        elif typ == b"IDAT":
            has_idat = True
        if typ in PNG_KEEP or (keep_icc and typ == b"iCCP"):
            out += data[off:off + total]
        else:
            dropped.append((label(typ, 4) or repr(typ), total))
    if not has_ihdr or not has_idat:
        raise ValueError("corrupt PNG: missing IHDR or IDAT chunk")
    if end < len(data):
        dropped.append(("AFTER_IEND", len(data) - end))
    if not out.endswith(b"IEND\xae\x42\x60\x82"):
        out += struct.pack(">I", 0) + b"IEND" + struct.pack(">I", 0xAE426082)
    return bytes(out), dropped, []


def _vp8l_has_alpha(payload: bytes) -> bool:
    """Check the alpha_is_used bit (bit 28) in a VP8L bitstream header."""
    return len(payload) >= 5 and payload[0] == 0x2F and bool(payload[4] & 0x10)


def webp_flags(chunks: list, keep_icc: bool) -> int:
    """Recompute the VP8X flag byte from the chunks actually kept.

    Flags are numbered from the MSB (WebP spec Rsv|I|L|E|X|A|R):
    ICCP=0x20, ALPHA=0x10, EXIF=0x08, XMP=0x04, ANIM=0x02. Clearing ANIM
    on an animated file or ALPHA on a VP8L/ALPH image breaks decoders.
    """
    flags = 0
    alpha = anim = False
    for typ, payload in chunks:
        if typ == b"ICCP" and keep_icc:
            flags |= 0x20
        elif typ == b"ALPH":
            alpha = True
        elif typ == b"VP8L" and _vp8l_has_alpha(payload):
            alpha = True
        elif typ in (b"ANIM", b"ANMF"):
            anim = True
            if typ == b"ANMF":
                i = 16                        # frame header, then sub-chunks
                while i + 8 <= len(payload):
                    st = payload[i:i + 4]
                    ln = struct.unpack("<I", payload[i + 4:i + 8])[0]
                    sub = payload[i + 8:i + 8 + ln]
                    if st == b"ALPH" or (st == b"VP8L" and _vp8l_has_alpha(sub)):
                        alpha = True
                    i += 8 + ln + (ln & 1)
    if alpha:
        flags |= 0x10
    if anim:
        flags |= 0x02
    return flags


def filter_webp(data: bytes, keep_icc: bool = False,
                keep_orientation: bool = False) -> tuple[bytes, list, list[str]]:
    if len(data) < 12:
        raise ValueError("corrupt WebP: truncated RIFF header")
    riff_size = struct.unpack("<I", data[4:8])[0]
    riff_end = min(len(data), 8 + riff_size)
    kept, dropped = [], []
    has_image = False
    for off, typ, payload, total in riff_chunks(data, limit=riff_end):
        if typ in WEBP_KEEP or (keep_icc and typ == b"ICCP"):
            if typ in (b"VP8 ", b"VP8L", b"ANMF"):
                has_image = True
            kept.append((typ, payload))
        else:
            dropped.append((label(typ, 4) or repr(typ), total))
    if not has_image:
        raise ValueError("corrupt WebP: no VP8, VP8L, or ANMF image chunk found")
    if len(data) > riff_end:
        dropped.append(("AFTER_RIFF", len(data) - riff_end))
    flags = webp_flags(kept, keep_icc)
    body = bytearray()
    for typ, payload in kept:
        if typ == b"VP8X" and payload:
            payload = bytes([flags]) + payload[1:]
        body += typ + struct.pack("<I", len(payload)) + payload
        if len(payload) & 1:
            body += b"\x00"
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + bytes(body), dropped, []


def filter_gif(data: bytes, keep_icc: bool = False,
               keep_orientation: bool = False) -> tuple[bytes, list, list[str]]:
    out, dropped = bytearray(), []
    has_image = False
    for off, kind, ident, total, payload in gif_blocks(data):
        if kind in ("header", "image", "trailer", "ext_F9"):
            if kind == "image":
                has_image = True
            out += data[off:off + total]
        elif kind == "ext_FF" and ident in GIF_KEEP_APP:
            out += data[off:off + total]
        else:
            name = {
                "ext_FE": "CommentExt",
                "ext_01": "PlainTextExt",
                "after_trailer": "AFTER_TRAILER",
                "stray": "STRAY_BYTES",
            }.get(kind, kind)
            if kind == "ext_FF":
                name = f"AppExt({label(ident, 16)})"
            dropped.append((name, total))
    if not has_image:
        raise ValueError("corrupt GIF: no image block found")
    if not out.endswith(b"\x3b"):
        out += b"\x3b"
    return bytes(out), dropped, []


FILTERS = {
    "JPEG": filter_jpeg,
    "PNG": filter_png,
    "WEBP": filter_webp,
    "GIF": filter_gif,
}


def sniff_format(data: bytes) -> str | None:
    """Identify an image by magic bytes, never by file extension."""
    if data[:3] == b"\xff\xd8\xff":
        return "JPEG"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "PNG"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    if data[:4] in (b"II\x2a\x00", b"MM\x00\x2a", b"II\x2b\x00", b"MM\x00\x2b"):
        return "TIFF"
    if data[:2] == b"BM":
        return "BMP"
    if data[:4] == b"8BPS":
        return "PSD"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"avif", b"avis"):
            return "AVIF"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis",
                     b"hevm", b"hevs", b"mif1", b"msf1"):
            return "HEIF"
        if brand == b"crx ":
            return "CR3"
        # Non-image ISO-BMFF (e.g., MP4, MOV, M4A) must not be treated as images
        return None
    if data[:12] == b"\x00\x00\x00\x0cJXL \r\n\x87\n" or data[:2] == b"\xff\x0a":
        return "JXL"
    if data[:12] == b"\x00\x00\x00\x0cjP  \r\n\x87\n":
        return "JP2"
    return None


def sniff_file(path: Path) -> str | None:
    """Read only the first 64 bytes of a file to identify its container."""
    try:
        with path.open("rb") as fh:
            return sniff_format(fh.read(64))
    except OSError:
        return None


# --------------------------------------------------------------------------
# ExifTool, for formats without a local rebuilder
# --------------------------------------------------------------------------

def find_exiftool() -> str | None:
    return shutil.which("exiftool")


def exiftool_version(exe: str) -> str:
    try:
        return subprocess.run(
            [exe, "-ver"], capture_output=True, text=True,
            timeout=60, check=True,
        ).stdout.strip()
    except Exception:
        return "?"


def exiftool_strip(exe: str, target: Path, keep_icc: bool,
                   keep_orientation: bool = False,
                   extra_delete_tags: list[str] | None = None) -> tuple[int, str]:
    cmd = [exe, "-overwrite_original", "-m", "-all="]
    if keep_icc or keep_orientation:
        cmd += ["-tagsFromFile", "@"]
        if keep_icc:
            cmd.append("-ICC_Profile")
        if keep_orientation:
            cmd.append("-Orientation")
    cmd += [
        "-JUMBF:all=", "-XMP:all=", "-IPTC:all=", "-Photoshop:all=",
        "-APP12:all=", "-IFD1:all=", "-Trailer:all=",
    ]
    for tag in (extra_delete_tags or []):
        cmd.append(f"-{tag}=")
    cmd.append(str(target))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 1, "exiftool timed out"


def exiftool_metadata_groups(
    exe: str, target: Path, keep_icc: bool = False,
    keep_orientation: bool = False,
) -> tuple[list[str], list[str]]:
    """Return (surviving metadata tags, all remaining structural tags)."""
    try:
        p = subprocess.run(
            [exe, "-j", "-a", "-G1", "-s", str(target)],
            capture_output=True, text=True, timeout=300,
        )
        if p.returncode != 0 or not p.stdout.strip():
            return [f"read-back failed (exit {p.returncode}): {p.stderr.strip()}"], []
        rec = (json.loads(p.stdout) or [{}])[0]
    except Exception as exc:
        return [f"read-back failed: {exc}"], []
    bad, other = [], []
    for key in rec:
        if ":" not in key:
            continue
        group, name = key.split(":", 1)
        if group in ("System", "File", "ExifTool", "Composite"):
            continue
        if keep_icc and (group == "ICC_Profile" or group.startswith("ICC")):
            other.append(key)
            continue
        if keep_orientation and name == "Orientation" and group in ("IFD0", "EXIF"):
            other.append(key)
            continue
        if group == "IFD0" and name in STRUCTURAL_IFD0_TAGS:
            other.append(key)
            continue
        if group.startswith(("XMP", "ICC")) or group in METADATA_GROUPS:
            bad.append(key)
        else:
            other.append(key)
    return bad, other


# --------------------------------------------------------------------------
# pipeline
# --------------------------------------------------------------------------

@dataclass
class Result:
    path: str
    container: str = "?"
    status: str = "pending"     # clean | dry-run | failed | skipped
    engine: str = ""
    size_before: int = 0
    size_after: int = 0
    dropped: list = field(default_factory=list)
    kept_notes: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    output: str = ""
    error: str = ""

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def publish_bytes(data: bytes, target: Path, backup: bool, scrub: bool,
                  res: Result, origin: Path) -> None:
    """Write atomically: unique temp file in the target directory, then rename.

    If target is a symlink (e.g. --inplace on a symlink), update the symlink's
    resolved target so the symlink itself is preserved.
    """
    orig_stat = origin.stat()
    write_target = target.resolve(strict=True) if target.is_symlink() else target
    write_target.parent.mkdir(parents=True, exist_ok=True)
    if backup and write_target.exists():
        bak = write_target.with_name(write_target.name + ".bak")
        if not bak.exists():
            shutil.copy2(write_target, bak)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{write_target.name}.", suffix=".tmp-aimc", dir=str(write_target.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        try:
            os.chmod(tmp, orig_stat.st_mode & 0o7777)
        except OSError:
            pass
        os.replace(tmp, write_target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    res.output = str(target)
    # A freshly written file always has mtime=now, so preserving the original
    # timestamps means restoring the pre-replace stat explicitly.
    if scrub:
        os.utime(write_target, None)
    else:
        os.utime(write_target, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))


def clean_one(path: Path, exe: str | None, args, dest: Path) -> Result:
    res = Result(path=str(path))
    try:
        res.size_before = path.stat().st_size
        data = path.read_bytes()
    except OSError as exc:
        res.status, res.error = "failed", f"cannot read: {exc}"
        return res

    fmt = sniff_format(data)
    res.container = fmt or "UNKNOWN"
    if fmt is None:
        res.status = "skipped"
        res.error = "not a recognised image; left untouched"
        res.size_after = res.size_before
        return res

    keep_orientation = getattr(args, "keep_orientation", False)
    dry_run = args.dry_run or getattr(args, "check", False)

    # ---- lossless rebuild: the keep-list is the whole policy ----
    if fmt in FILTERS:
        res.engine = "lossless container rebuild"
        try:
            new, dropped, warnings = FILTERS[fmt](data, args.keep_icc, keep_orientation)
        except ValueError as exc:
            res.status, res.error = "failed", str(exc)
            return res
        res.dropped = dropped
        res.warnings += warnings
        res.size_after = len(new)
        if args.keep_icc:
            res.kept_notes.append("ICC colour profile kept")
        if keep_orientation and fmt == "JPEG":
            res.kept_notes.append("EXIF Orientation kept (if present)")

        # Verify by re-filtering: a clean file yields nothing on a 2nd pass.
        _, again, _ = FILTERS[fmt](new, args.keep_icc, keep_orientation)
        if again:
            res.status = "failed"
            res.error = (
                f"rebuild left {len(again)} block(s) behind; output NOT written"
            )
            res.warnings += [f"{n} ({human(s)})" for n, s in again[:8]]
            return res

        if dry_run:
            res.status = "dry-run"
            return res
        if args.inplace and not dropped and new == data:
            res.output = str(path)
            res.status = "clean"
            return res
        publish_bytes(
            new, path if args.inplace else dest,
            args.inplace and not args.no_backup,
            not args.preserve_timestamps, res, path,
        )
        res.status = "clean"
        return res

    # ---- ExifTool, for containers we do not rebuild locally ----
    if exe is None:
        res.status = "failed"
        res.error = (
            f"{fmt} needs ExifTool, which is not on PATH "
            "(apt install libimage-exiftool-perl / brew install exiftool)"
        )
        return res
    res.engine = "exiftool -all="
    bad_before, _ = exiftool_metadata_groups(
        exe, path, keep_icc=args.keep_icc, keep_orientation=keep_orientation
    )
    res.dropped = [(g, 0) for g in bad_before]

    if dry_run:
        res.status, res.size_after = "dry-run", res.size_before
        return res
    if args.inplace and not bad_before:
        res.size_after = res.size_before
        res.output = str(path)
        res.status = "clean"
        return res

    target_path = path.resolve(strict=True) if (args.inplace and path.is_symlink()) else (path if args.inplace else dest)
    target_dir = target_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="aimc-", dir=str(target_dir)))
    try:
        suffix = path.suffix.lower() if path.suffix.lower() in IMAGE_EXTS else FMT_DEFAULT_EXT.get(fmt, "")
        work = work_dir / ("work" + suffix)
        shutil.copy2(path, work)
        ifd0_bad = [t for t in bad_before if t.startswith("IFD0:")]
        rc, msg = exiftool_strip(
            exe, work, args.keep_icc, keep_orientation, extra_delete_tags=ifd0_bad
        )
        res.warnings += [
            ln.strip() for ln in msg.splitlines()
            if "Warning" in ln or "Error" in ln
        ]
        if rc != 0:
            res.status = "failed"
            res.error = msg or f"exiftool exited with status {rc}; output NOT written"
            return res
        bad, other = exiftool_metadata_groups(
            exe, work, keep_icc=args.keep_icc, keep_orientation=keep_orientation
        )
        res.size_after = work.stat().st_size
        if bad:
            res.status = "failed"
            res.error = f"{len(bad)} metadata tag(s) survived; output NOT written"
            res.warnings += bad[:8]
            return res
        if args.keep_icc:
            res.kept_notes.append("ICC colour profile kept")
        if keep_orientation:
            res.kept_notes.append("EXIF Orientation kept (if present)")
        if other:
            groups = ", ".join(sorted({k.split(":")[0] for k in other}))
            res.kept_notes.append(f"{len(other)} structural tag(s) kept ({groups})")
        publish_bytes(
            work.read_bytes(), path if args.inplace else dest,
            args.inplace and not args.no_backup,
            not args.preserve_timestamps, res, path,
        )
        res.status = "clean"
        return res
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def default_dest(src: Path, args, root: Path | None, total_inputs: int = 1) -> Path:
    if args.inplace:
        return src
    if args.output:
        out = Path(args.output).expanduser()
        if (
            total_inputs == 1
            and not args.recursive
            and not out.is_dir()
            and out.suffix.lower() in IMAGE_EXTS
        ):
            return out
        rel: Path | str = src.name
        if root is not None:
            try:
                rel = src.relative_to(root)
            except ValueError:
                pass
        return out / rel
    return src.with_name(f"{src.stem}_clean{src.suffix}")


def collect(paths: list[str], recursive: bool) -> tuple[list[tuple[Path, Path | None]], list[str]]:
    found: list[tuple[Path, Path | None]] = []
    missing: list[str] = []
    for p in paths:
        path = Path(p).expanduser()
        if path.is_dir():
            if not recursive:
                print(f"skip directory (use --recursive): {path}", file=sys.stderr)
                continue
            found += [
                (f, path) for f in sorted(path.rglob("*"))
                if f.is_file() and f.suffix.lower() in IMAGE_EXTS
            ]
        elif path.is_file():
            found.append((path, None))
        else:
            print(f"skip missing path: {path}", file=sys.stderr)
            missing.append(str(path))
    return found, missing


def print_result(res: Result, verbose: bool) -> None:
    icon = {
        "clean": "OK  ",
        "dry-run": "AUDIT",
        "failed": "FAIL",
        "skipped": "SKIP",
    }.get(res.status, "?")
    delta = (
        f"{human(res.size_before)} -> {human(res.size_after)}"
        if res.size_after else ""
    )
    print(f"[{icon}] {res.path}  ({res.container}) {delta}")
    if res.engine:
        print(f"        engine: {res.engine}")
    if res.dropped:
        items = res.dropped if verbose else res.dropped[:8]
        shown = "; ".join(f"{n} ({human(s)})" if s else n for n, s in items)
        suffix = "" if verbose or len(res.dropped) <= 8 else f" ... (+{len(res.dropped) - 8} more)"
        print(f"        removed: {shown}{suffix}")
        total = sum(s for _, s in res.dropped)
        if total:
            print(f"        {len(res.dropped)} block(s), {human(total)} of metadata discarded")
    elif res.status in ("clean", "dry-run"):
        print("        already clean (0 metadata blocks)")
    for note in res.kept_notes:
        print(f"        kept: {note}")
    if res.status == "dry-run":
        print("        audit only; nothing written")
    if res.error:
        print(f"        error: {res.error}")
    warn_items = res.warnings if verbose else res.warnings[:4]
    for w in warn_items:
        print(f"        note: {w}")
    if res.output and res.status == "clean":
        print(f"        output: {res.output}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="clean_metadata.py",
        description="Remove everything from an image that is not needed to render it.",
        epilog=(
            "Does NOT remove invisible pixel watermarks or defeat pixel-based AI "
            "detectors. JPEG/PNG/WebP/GIF are rebuilt losslessly without ExifTool.\n\n"
            "Exit codes:\n"
            "  0  all files clean (or --check found no metadata)\n"
            "  1  one or more files failed\n"
            "  2  invalid usage or no input files found\n"
            "  3  --check found metadata that would be removed"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("paths", nargs="+", help="image file(s) or directory(ies)")
    ap.add_argument("-o", "--output", help="output file (single input) or directory")
    ap.add_argument(
        "--inplace", action="store_true",
        help="overwrite the original (keeps .bak unless --no-backup)",
    )
    ap.add_argument("--no-backup", action="store_true", help="with --inplace, skip .bak")
    ap.add_argument("-r", "--recursive", action="store_true", help="walk directories")
    ap.add_argument(
        "--keep-icc", action="store_true",
        help="keep the ICC colour profile (affects rendered colours)",
    )
    ap.add_argument(
        "--keep-orientation", action="store_true",
        help="preserve EXIF Orientation (1 tag only) so rotated photos stay upright",
    )
    ap.add_argument(
        "--preserve-timestamps", action="store_true",
        help="keep the original filesystem mtime (default: reset to now)",
    )
    ap.add_argument("--dry-run", action="store_true", help="audit only, write nothing")
    ap.add_argument(
        "--check", action="store_true",
        help="audit only and exit 3 if any file contains removable metadata (for CI/hooks)",
    )
    ap.add_argument(
        "-j", "--jobs", type=int, default=1, metavar="N",
        help="number of parallel workers (default: 1)",
    )
    ap.add_argument(
        "--json", metavar="FILE",
        help="write a machine-readable JSON report (use '-' for stdout)",
    )
    ap.add_argument("-v", "--verbose", action="store_true", help="show all dropped blocks and warnings")
    ap.add_argument("-q", "--quiet", action="store_true", help="only failures + summary")
    ap.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.inplace and args.output:
        ap.error("--inplace and --output cannot be used together")
    if args.jobs < 1:
        ap.error("--jobs must be >= 1")

    json_stdout = args.json == "-"
    if json_stdout:
        args.quiet = True

    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    exe = find_exiftool()
    targets, missing = collect(args.paths, args.recursive)
    if not targets:
        print("no image files found", file=sys.stderr)
        return 2

    if args.output and len(targets) > 1:
        out = Path(args.output).expanduser()
        if not out.is_dir() and out.suffix.lower() in IMAGE_EXTS:
            ap.error(f"--output '{args.output}' looks like a single file, but {len(targets)} inputs were given")

    needs_exif = any(
        (fmt := sniff_file(p)) is not None and fmt not in FILTERS
        for p, _ in targets
    )
    if not args.quiet:
        engines = "lossless rebuild (JPEG/PNG/WebP/GIF)"
        if needs_exif:
            engines += f" + ExifTool {exiftool_version(exe)}" if exe else " + ExifTool MISSING"
        print(f"engine: {engines}")
        if needs_exif and exe is None:
            print(
                "error: ExifTool is required for some of these files but is not on PATH.",
                file=sys.stderr,
            )

    def _run_one(item: tuple[Path, Path | None]) -> Result:
        src, root = item
        dest = default_dest(src, args, root, total_inputs=len(targets))
        if not args.inplace and dest.resolve() == src.resolve():
            dest = src.with_name(f"{src.stem}_clean{src.suffix}")
        try:
            return clean_one(src, exe, args, dest)
        except Exception as exc:
            return Result(path=str(src), status="failed", error=f"{type(exc).__name__}: {exc}")

    results: list[Result] = []
    if args.jobs > 1 and len(targets) > 1:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            for res in pool.map(_run_one, targets):
                results.append(res)
                if not json_stdout and (not args.quiet or res.status in ("failed", "skipped")):
                    print_result(res, args.verbose)
    else:
        for item in targets:
            res = _run_one(item)
            results.append(res)
            if not json_stdout and (not args.quiet or res.status in ("failed", "skipped")):
                print_result(res, args.verbose)

    ok = sum(r.status == "clean" for r in results)
    dry = sum(r.status == "dry-run" for r in results)
    skip = sum(r.status == "skipped" for r in results)
    bad = sum(r.status == "failed" for r in results)
    dirty = sum(bool(r.dropped) for r in results if r.status in ("dry-run", "clean"))

    if not json_stdout:
        print(
            f"\n{ok} cleaned, {dry} audited, {skip} skipped, {bad} failed, "
            f"{len(results)} total"
        )
        if bad:
            print("Failed files were left untouched.", file=sys.stderr)

    if args.json:
        payload = json.dumps({"results": [r.to_dict() for r in results]}, indent=2)
        if json_stdout:
            print(payload)
        else:
            out_json = Path(args.json).expanduser()
            out_json.parent.mkdir(parents=True, exist_ok=True)
            out_json.write_text(payload + "\n", encoding="utf-8")
            if not args.quiet:
                print(f"report: {args.json}")

    if bad or missing:
        return 1
    if args.check and dirty:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
