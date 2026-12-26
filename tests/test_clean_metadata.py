from __future__ import annotations

import json
import os
import shutil
import struct
import zlib
from pathlib import Path

import pytest

import clean_metadata as cm


# --------------------------------------------------------------------------
# Synthetic binary image builders (zero external dependencies)
# --------------------------------------------------------------------------

def make_jpeg(
    extra_segments: list[bytes] | None = None,
    trailer: bytes = b"",
    eoi: bytes = b"\xff\xd9",
) -> bytes:
    """Build a minimal structurally valid JPEG with optional metadata segments."""
    soi = b"\xff\xd8"
    # Minimal 1x1 grayscale SOF0
    sof0_payload = struct.pack(">BHHB", 8, 1, 1, 1) + b"\x01\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    # Minimal SOS + 2 bytes of entropy-coded data
    sos_payload = b"\x01\x01\x00\x00\x3f\x00"
    sos = b"\xff\xda" + struct.pack(">H", len(sos_payload) + 2) + sos_payload + b"\xab\xcd"
    parts = [soi] + (extra_segments or []) + [sof0, sos, eoi, trailer]
    return b"".join(parts)


def make_jpeg_seg(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def make_exif_app1(orientation: int = 1, extra_camera: bool = True) -> bytes:
    """Build a realistic EXIF APP1 segment with Orientation and optional Make."""
    entries = []
    if extra_camera:
        # Tag 0x010F (Make), ASCII, count=6, offset to string at end
        entries.append((0x010F, 2, 6, None, b"Canon\x00"))
    entries.append((0x0112, 3, 1, orientation, b""))

    ifd_offset = 8
    header = b"MM\x00\x2a" + struct.pack(">I", ifd_offset)
    ifd_size = 2 + 12 * len(entries) + 4
    data_offset = ifd_offset + ifd_size
    ifd = bytearray(struct.pack(">H", len(entries)))
    extra_data = bytearray()
    for tag, typ, count, short_val, raw in entries:
        if raw:
            ifd += struct.pack(">HHII", tag, typ, count, data_offset + len(extra_data))
            extra_data += raw
        else:
            ifd += struct.pack(">HHIHH", tag, typ, count, short_val, 0)
    ifd += b"\x00\x00\x00\x00"
    payload = b"Exif\x00\x00" + header + bytes(ifd) + bytes(extra_data)
    return make_jpeg_seg(0xE1, payload)


def make_png_chunk(typ: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(typ + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + typ + payload + struct.pack(">I", crc)


def make_png(extra_chunks: list[tuple[bytes, bytes]] | None = None, trailer: bytes = b"") -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = make_png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    idat = make_png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
    iend = make_png_chunk(b"IEND", b"")
    extras = b"".join(make_png_chunk(t, p) for t, p in (extra_chunks or []))
    return sig + ihdr + extras + idat + iend + trailer


def make_riff_chunk(typ: bytes, payload: bytes) -> bytes:
    pad = b"\x00" if (len(payload) & 1) else b""
    return typ + struct.pack("<I", len(payload)) + payload + pad


def make_webp(chunks: list[tuple[bytes, bytes]], trailer: bytes = b"") -> bytes:
    body = b"".join(make_riff_chunk(t, p) for t, p in chunks)
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body + trailer


def make_gif(extra_blocks: list[bytes] | None = None, trailer_junk: bytes = b"") -> bytes:
    # GIF89a 1x1 with 2-color global color table
    header = b"GIF89a" + struct.pack("<HHBBB", 1, 1, 0x80, 0, 0) + (b"\x00\x00\x00\xff\xff\xff")
    # Minimal 1x1 image descriptor + LZW min code size 2 + 1 sub-block + terminator
    image = b"\x2c" + struct.pack("<HHHHB", 0, 0, 1, 1, 0) + b"\x02\x02\x44\x01\x00"
    return header + b"".join(extra_blocks or []) + image + b"\x3b" + trailer_junk


def make_tiff_with_exif_and_icc(path: Path, exe: str) -> None:
    """Create a minimal valid 1x1 TIFF and inject EXIF + ICC via ExifTool."""
    # Minimal uncompressed 1x1 grayscale TIFF (little-endian)
    # Header (8 bytes) + IFD0 (2 + 10*12 + 4 = 126 bytes) + pixel (1 byte)
    pixel_offset = 8 + 2 + 10 * 12 + 4
    entries = [
        (256, 4, 1, 1),              # ImageWidth = 1
        (257, 4, 1, 1),              # ImageHeight = 1
        (258, 3, 1, 8),              # BitsPerSample = 8
        (259, 3, 1, 1),              # Compression = None
        (262, 3, 1, 1),              # PhotometricInterpretation = BlackIsZero
        (273, 4, 1, pixel_offset),   # StripOffsets
        (277, 3, 1, 1),              # SamplesPerPixel = 1
        (278, 4, 1, 1),              # RowsPerStrip = 1
        (279, 4, 1, 1),              # StripByteCounts = 1
        (274, 3, 1, 6),              # Orientation = 6 (Rotate 90 CW)
    ]
    entries.sort(key=lambda e: e[0])
    out = bytearray(b"II\x2a\x00" + struct.pack("<I", 8))
    out += struct.pack("<H", len(entries))
    for tag, typ, count, val in entries:
        out += struct.pack("<HHII", tag, typ, count, val)
    out += struct.pack("<I", 0)
    out += b"\x80"
    path.write_bytes(bytes(out))

    # Inject Artist (EXIF) and XMP Description with ExifTool
    import subprocess
    subprocess.run(
        [exe, "-overwrite_original", "-Artist=SecretPhotographer", "-XMP:Description=AI Prompt", str(path)],
        check=True,
        capture_output=True,
    )


# --------------------------------------------------------------------------
# Format sniffing tests
# --------------------------------------------------------------------------

def test_sniff_format_rejects_mp4_and_mov():
    mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00"
    mov = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00"
    avif = b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00"
    heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00"
    cr3 = b"\x00\x00\x00\x18ftypcrx \x00\x00\x00\x00"

    assert cm.sniff_format(mp4) is None
    assert cm.sniff_format(mov) is None
    assert cm.sniff_format(avif) == "AVIF"
    assert cm.sniff_format(heic) == "HEIF"
    assert cm.sniff_format(cr3) == "CR3"


# --------------------------------------------------------------------------
# JPEG tests
# --------------------------------------------------------------------------

def test_jpeg_strips_exif_xmp_com_jfxx_jfif_thumbnail_and_trailer():
    # JFIF with 1x1 RGB thumbnail (3 bytes)
    jfif_with_thumb = make_jpeg_seg(
        0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x01\x01\xaa\xbb\xcc"
    )
    jfxx = make_jpeg_seg(0xE0, b"JFXX\x00\x10\xff\xd8\xff\xd9")
    exif = make_exif_app1(orientation=1)
    xmp = make_jpeg_seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<xmp/>")
    com = make_jpeg_seg(0xFE, b"Generated by Stable Diffusion")
    icc = make_jpeg_seg(0xE2, b"ICC_PROFILE\x00\x01\x01fakeicc")
    adobe = make_jpeg_seg(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x00")
    bogus_app14 = make_jpeg_seg(0xEE, b"NotAdobeMetadata")

    raw = make_jpeg(
        extra_segments=[jfif_with_thumb, jfxx, exif, xmp, com, icc, adobe, bogus_app14],
        trailer=b"HIDDEN_TRAILER_BYTES",
    )
    cleaned, dropped, warnings = cm.filter_jpeg(raw, keep_icc=False)
    names = [n for n, _ in dropped]

    assert "APP0(JFIF thumbnail)" in names
    assert any("JFXX" in n for n in names)
    assert any("Exif" in n for n in names)
    assert any("COM" in n for n in names)
    assert any("ICC_PROFILE" in n for n in names)
    assert any("NotAdobeMetadata" in n for n in names)
    assert "TRAILER(after EOI)" in names
    assert b"Adobe\x00\x64" in cleaned
    assert b"HIDDEN_TRAILER_BYTES" not in cleaned
    assert b"\xaa\xbb\xcc" not in cleaned
    assert not warnings

    # 2nd pass must be completely clean (idempotent)
    cleaned2, dropped2, _ = cm.filter_jpeg(cleaned, keep_icc=False)
    assert dropped2 == []
    assert cleaned2 == cleaned


def test_jpeg_fill_bytes_before_eoi_not_misreported_as_trailer():
    raw = make_jpeg(eoi=b"\xff\xff\xff\xd9")
    cleaned, dropped, _ = cm.filter_jpeg(raw)
    assert dropped == []
    assert cleaned.endswith(b"\xff\xd9")


def test_jpeg_orientation_warning_and_keep_orientation():
    exif_rot = make_exif_app1(orientation=6, extra_camera=True)
    raw = make_jpeg(extra_segments=[exif_rot])

    # Default: strips EXIF and warns about Orientation=6
    cleaned, dropped, warnings = cm.filter_jpeg(raw, keep_orientation=False)
    assert any("Orientation=6" in w for w in warnings)
    assert b"Canon" not in cleaned

    # With --keep-orientation: strips Canon, preserves ONLY Orientation=6, idempotent
    cleaned_rot, dropped_rot, warnings_rot = cm.filter_jpeg(raw, keep_orientation=True)
    assert not warnings_rot
    assert b"Canon" not in cleaned_rot
    assert b"Exif\x00\x00" in cleaned_rot
    # Verify idempotency on second pass
    cleaned_rot2, dropped_rot2, _ = cm.filter_jpeg(cleaned_rot, keep_orientation=True)
    assert dropped_rot2 == []
    assert cleaned_rot2 == cleaned_rot


def test_jpeg_rejects_corrupt_segment_length():
    # Segment length 1 (< 2) would infinite-loop without validation
    bad = b"\xff\xd8\xff\xe1\x00\x01\xff\xd9"
    with pytest.raises(ValueError, match="invalid segment length"):
        cm.filter_jpeg(bad)


def test_jpeg_rejects_missing_sos():
    bad = b"\xff\xd8\xff\xd9"
    with pytest.raises(ValueError, match="missing frame header"):
        cm.filter_jpeg(bad)


# --------------------------------------------------------------------------
# PNG & APNG tests
# --------------------------------------------------------------------------

def test_png_strips_text_exif_icc_trailer_and_preserves_apng():
    raw = make_png(
        extra_chunks=[
            (b"tEXt", b"parameters\x00a cat on a skateboard, steps: 20"),
            (b"iTXt", b"XML:com.adobe.xmp\x00\x00\x00\x00\x00<xmp/>"),
            (b"eXIf", b"MM\x00\x2a\x00\x00\x00\x08"),
            (b"iCCP", b"sRGB\x00\x00\x78\x9c\x03\x00\x00\x00\x00\x01"),
            (b"cICP", b"\x01\x0d\x00\x01"),
            (b"acTL", struct.pack(">II", 2, 0)),
            (b"fcTL", b"\x00" * 26),
            (b"fdAT", b"\x00\x00\x00\x01\xaa\xbb"),
        ],
        trailer=b"SECRET_AFTER_IEND",
    )
    cleaned, dropped, _ = cm.filter_png(raw, keep_icc=False)
    names = [n for n, _ in dropped]
    assert set(names) == {"tEXt", "iTXt", "eXIf", "iCCP", "AFTER_IEND"}
    assert b"acTL" in cleaned
    assert b"fcTL" in cleaned
    assert b"fdAT" in cleaned
    assert b"cICP" in cleaned
    assert b"SECRET_AFTER_IEND" not in cleaned

    # Idempotent
    _, dropped2, _ = cm.filter_png(cleaned, keep_icc=False)
    assert dropped2 == []

    # With keep_icc=True, iCCP survives
    cleaned_icc, dropped_icc, _ = cm.filter_png(raw, keep_icc=True)
    assert b"iCCP" in cleaned_icc
    assert "iCCP" not in [n for n, _ in dropped_icc]


def test_png_rejects_corrupt_missing_idat():
    bad = b"\x89PNG\r\n\x1a\n" + make_png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + make_png_chunk(b"IEND", b"")
    with pytest.raises(ValueError, match="missing IHDR or IDAT"):
        cm.filter_png(bad)


# --------------------------------------------------------------------------
# WebP tests
# --------------------------------------------------------------------------

def test_webp_preserves_vp8l_alpha_flag_and_strips_metadata_and_trailer():
    # VP8X with ICCP(0x20)|ALPHA(0x10)|EXIF(0x08)|XMP(0x04) = 0x3C
    vp8x = bytes([0x3C]) + b"\x00" * 9
    # VP8L header with signature 0x2F and alpha_is_used bit (bit 4 of byte 4 = 0x10)
    vp8l_alpha = bytes([0x2F, 0x00, 0x00, 0x00, 0x10, 0xAA, 0xBB])
    raw = make_webp(
        chunks=[
            (b"VP8X", vp8x),
            (b"ICCP", b"fakeicc"),
            (b"VP8L", vp8l_alpha),
            (b"EXIF", b"Exif\x00\x00secret"),
            (b"XMP ", b"<xmp/>"),
        ],
        trailer=b"TRAILING_BYTES",
    )
    cleaned, dropped, _ = cm.filter_webp(raw, keep_icc=False)
    names = [n for n, _ in dropped]
    assert set(names) == {"ICCP", "EXIF", "XMP", "AFTER_RIFF"}
    assert b"TRAILING_BYTES" not in cleaned
    # VP8X flag byte at offset 12 (RIFF+size+WEBP) + 8 (VP8X+size) = 20 must keep ALPHA (0x10)
    assert cleaned[20] == 0x10

    # Idempotent
    _, dropped2, _ = cm.filter_webp(cleaned, keep_icc=False)
    assert dropped2 == []


def test_webp_animated_vp8l_alpha_inside_anmf():
    vp8x = bytes([0x1E]) + b"\x00" * 9  # ALPHA|EXIF|XMP|ANIM
    anim = b"\x00" * 6
    vp8l_alpha = bytes([0x2F, 0x00, 0x00, 0x00, 0x10, 0x01])
    anmf = b"\x00" * 16 + make_riff_chunk(b"VP8L", vp8l_alpha)
    raw = make_webp([
        (b"VP8X", vp8x),
        (b"ANIM", anim),
        (b"ANMF", anmf),
        (b"EXIF", b"secret"),
    ])
    cleaned, dropped, _ = cm.filter_webp(raw)
    assert [n for n, _ in dropped] == ["EXIF"]
    # ALPHA (0x10) | ANIM (0x02) = 0x12
    assert cleaned[20] == 0x12


# --------------------------------------------------------------------------
# GIF tests
# --------------------------------------------------------------------------

def test_gif_keeps_loop_extensions_and_strips_comments_xmp_and_trailer():
    netscape = b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    animexts = b"\x21\xff\x0bANIMEXTS1.0\x03\x01\x00\x00\x00"
    xmp_app = b"\x21\xff\x0bXMP DataXMP\x05hello\x00"
    comment = b"\x21\xfe\x06secret\x00"
    raw = make_gif(extra_blocks=[netscape, animexts, xmp_app, comment], trailer_junk=b"EXTRA")

    cleaned, dropped, _ = cm.filter_gif(raw)
    names = [n for n, _ in dropped]
    assert "CommentExt" in names
    assert any("XMP DataXMP" in n for n in names)
    assert "AFTER_TRAILER" in names
    assert b"NETSCAPE2.0" in cleaned
    assert b"ANIMEXTS1.0" in cleaned
    assert b"secret" not in cleaned
    assert b"EXTRA" not in cleaned

    _, dropped2, _ = cm.filter_gif(cleaned)
    assert dropped2 == []


# --------------------------------------------------------------------------
# ExifTool integration tests (skipped if exiftool is absent)
# --------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool not installed")
def test_exiftool_tiff_clean_and_keep_orientation(tmp_path: Path):
    exe = cm.find_exiftool()
    assert exe is not None
    src = tmp_path / "sample.tif"
    make_tiff_with_exif_and_icc(src, exe)

    # Clean without --keep-orientation
    out1 = tmp_path / "out1.tif"
    rc = cm.main([str(src), "-o", str(out1), "-q"])
    assert rc == 0
    assert out1.exists()
    bad, _ = cm.exiftool_metadata_groups(exe, out1)
    assert bad == []

    # Clean with --keep-orientation
    out2 = tmp_path / "out2.tif"
    rc = cm.main([str(src), "-o", str(out2), "--keep-orientation", "-q"])
    assert rc == 0
    assert out2.exists()
    bad2, other2 = cm.exiftool_metadata_groups(exe, out2, keep_orientation=True)
    assert bad2 == []
    assert any(k.endswith(":Orientation") for k in other2)


# --------------------------------------------------------------------------
# CLI & pipeline tests
# --------------------------------------------------------------------------

def test_cli_check_exit_codes_and_json_stdout(tmp_path: Path, capsys):
    dirty = tmp_path / "dirty.jpg"
    dirty.write_bytes(make_jpeg(extra_segments=[make_jpeg_seg(0xFE, b"ai comment")]))

    # --check returns 3 when metadata is present, writes nothing
    rc = cm.main([str(dirty), "--check", "--json", "-"])
    assert rc == 3
    report = json.loads(capsys.readouterr().out)
    assert report["results"][0]["status"] == "dry-run"
    assert not (tmp_path / "dirty_clean.jpg").exists()

    # Clean the file, then --check returns 0
    out = tmp_path / "clean.jpg"
    assert cm.main([str(dirty), "-o", str(out), "-q"]) == 0
    capsys.readouterr()
    assert cm.main([str(out), "--check", "-q"]) == 0


def test_cli_rejects_conflicting_flags(tmp_path: Path):
    f1 = tmp_path / "a.jpg"
    f2 = tmp_path / "b.jpg"
    f1.write_bytes(make_jpeg())
    f2.write_bytes(make_jpeg())

    with pytest.raises(SystemExit) as exc1:
        cm.main([str(f1), "--inplace", "-o", str(tmp_path / "out.jpg")])
    assert exc1.value.code == 2

    with pytest.raises(SystemExit) as exc2:
        cm.main([str(f1), str(f2), "-o", str(tmp_path / "single.jpg")])
    assert exc2.value.code == 2


def test_cli_inplace_backup_and_timestamps_and_jobs(tmp_path: Path):
    f1 = tmp_path / "one.png"
    f2 = tmp_path / "two.png"
    f1.write_bytes(make_png(extra_chunks=[(b"tEXt", b"prompt\x00test")]))
    f2.write_bytes(make_png(extra_chunks=[(b"tEXt", b"prompt\x00test2")]))
    old_mtime = 1600000000
    os.utime(f1, (old_mtime, old_mtime))

    rc = cm.main([str(f1), str(f2), "--inplace", "--preserve-timestamps", "-j", "2", "-q"])
    assert rc == 0
    assert (tmp_path / "one.png.bak").exists()
    assert int(f1.stat().st_mtime) == old_mtime
    assert b"prompt" not in f1.read_bytes()
    assert b"prompt" not in f2.read_bytes()


def test_cli_inplace_noop_on_already_clean_file(tmp_path: Path):
    clean = tmp_path / "already_clean.png"
    clean.write_bytes(make_png())
    old_mtime = 1600000000
    os.utime(clean, (old_mtime, old_mtime))

    rc = cm.main([str(clean), "--inplace", "-q"])
    assert rc == 0
    assert not (tmp_path / "already_clean.png.bak").exists()
    assert int(clean.stat().st_mtime) == old_mtime


def test_cli_inplace_preserves_symlink(tmp_path: Path):
    real = tmp_path / "real.jpg"
    real.write_bytes(make_jpeg(extra_segments=[make_jpeg_seg(0xFE, b"secret")]))
    link = tmp_path / "link.jpg"
    link.symlink_to(real)

    rc = cm.main([str(link), "--inplace", "-q"])
    assert rc == 0
    assert link.is_symlink()
    assert link.resolve() == real.resolve()
    assert b"secret" not in real.read_bytes()
    assert (tmp_path / "real.jpg.bak").exists()

