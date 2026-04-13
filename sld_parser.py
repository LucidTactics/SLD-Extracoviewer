"""
SLD file parser for Age of Empires 2: Definitive Edition.

Parses SLDX sprite files and decompresses DXT1 (BC1) and DXT4 (BC4)
texture-compressed pixel data into RGBA images.

Reference: openage project (SFTtech/openage) and SiegeEngineers/sld-extractor.
"""

import struct
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class SLDHeader:
    signature: str
    version: int
    num_frames: int
    unknown1: int
    unknown2: int


@dataclass
class LayerData:
    """Decoded pixel data for one layer of one frame."""
    coordinates: tuple  # (x0, y0, x1, y1)
    rgba: bytearray | None = None       # H*W*4 bytes RGBA (main/smudge)
    grayscale: bytearray | None = None   # H*W bytes (shadow/player)
    width: int = 0
    height: int = 0


@dataclass
class SLDFrame:
    width: int
    height: int
    hotspot_x: int
    hotspot_y: int
    frame_type: int
    unknown: int
    frame_index: int
    main: LayerData | None = None
    shadow: LayerData | None = None
    smudge: LayerData | None = None
    player: LayerData | None = None


@dataclass
class SLDFile:
    header: SLDHeader
    frames: list[SLDFrame] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Binary reader helper
# ---------------------------------------------------------------------------

class BinaryReader:
    """Sequential binary reader over a bytes/bytearray buffer."""

    def __init__(self, data: bytes | bytearray):
        self.data = data
        self.pos = 0

    def read(self, n: int) -> bytes:
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def u8(self) -> int:
        v = self.data[self.pos]
        self.pos += 1
        return v

    def u16(self) -> int:
        v = struct.unpack_from('<H', self.data, self.pos)[0]
        self.pos += 2
        return v

    def s16(self) -> int:
        v = struct.unpack_from('<h', self.data, self.pos)[0]
        self.pos += 2
        return v

    def u32(self) -> int:
        v = struct.unpack_from('<I', self.data, self.pos)[0]
        self.pos += 4
        return v

    def read_chunk(self) -> bytes:
        """Read a layer chunk: uint32 content_length, then data + padding."""
        size = self.u32()
        data_len = (size - 1) // 4 * 4
        chunk = self.read(data_len)
        return chunk


# ---------------------------------------------------------------------------
# DXT1 / BC1 decompression
# ---------------------------------------------------------------------------

def _color16_to_rgb(c: int) -> tuple[int, int, int]:
    """Convert R5G6B5 to (R8, G8, B8)."""
    r = ((c >> 11) & 0x1F) * 255 // 31
    g = ((c >> 5) & 0x3F) * 255 // 63
    b = (c & 0x1F) * 255 // 31
    return (r, g, b)


def _mix_rgb(c0, c1, t):
    """Linearly interpolate two RGB tuples by factor t."""
    return (
        int(c0[0] * (1 - t) + c1[0] * t),
        int(c0[1] * (1 - t) + c1[1] * t),
        int(c0[2] * (1 - t) + c1[2] * t),
    )


def _decode_bc1_block(reader: BinaryReader):
    """Decode one 8-byte DXT1/BC1 block -> 4x4 RGBA pixels.

    Returns a list of 16 (R, G, B, A) tuples, row-major order.
    """
    cv0 = reader.u16()
    cv1 = reader.u16()
    indices = reader.u32()

    c0 = _color16_to_rgb(cv0)
    c1 = _color16_to_rgb(cv1)

    if cv0 > cv1:
        palette = [c0, c1, _mix_rgb(c0, c1, 1 / 3), _mix_rgb(c0, c1, 2 / 3)]
        alpha_map = [255, 255, 255, 255]
    else:
        palette = [c0, c1, _mix_rgb(c0, c1, 0.5), (0, 0, 0)]
        alpha_map = [255, 255, 255, 0]

    pixels = []
    for i in range(16):
        idx = (indices >> (i * 2)) & 0x3
        r, g, b = palette[idx]
        a = alpha_map[idx]
        pixels.append((r, g, b, a))
    return pixels


# ---------------------------------------------------------------------------
# DXT4 / BC4 decompression
# ---------------------------------------------------------------------------

def _decode_bc4_block(reader: BinaryReader):
    """Decode one 8-byte DXT4/BC4 block -> 16 grayscale values (0-255)."""
    c0 = reader.u8()
    c1 = reader.u8()
    idx_bytes = reader.read(6)

    if c0 > c1:
        palette = [c0, c1]
        for i in range(1, 7):
            palette.append(int(((7 - i) * c0 + i * c1) / 7))
    else:
        palette = [c0, c1]
        for i in range(1, 5):
            palette.append(int(((5 - i) * c0 + i * c1) / 5))
        palette.append(0)
        palette.append(255)

    lo = idx_bytes[0] | (idx_bytes[1] << 8) | (idx_bytes[2] << 16)
    hi = idx_bytes[3] | (idx_bytes[4] << 8) | (idx_bytes[5] << 16)

    pixels = []
    for i in range(8):
        idx = (lo >> (i * 3)) & 0x7
        pixels.append(palette[idx])
    for i in range(8):
        idx = (hi >> (i * 3)) & 0x7
        pixels.append(palette[idx])
    return pixels


# ---------------------------------------------------------------------------
# Layer decoders
# ---------------------------------------------------------------------------

def _read_layer_header(reader: BinaryReader, has_coords: bool):
    """Read layer header: optional coordinates, flags, command array."""
    coords = None
    if has_coords:
        x0 = reader.s16()
        y0 = reader.s16()
        x1 = reader.s16()
        y1 = reader.s16()
        coords = (x0, y0, x1, y1)

    flags = reader.u8()
    _unknown = reader.u8()
    draw_count = reader.u16()
    draws = list(reader.read(draw_count * 2))
    return coords, flags, draws


def _decode_rgb_layer(chunk: bytes, frame_w: int, frame_h: int,
                      has_coords: bool, prev_rgba: bytearray | None,
                      fallback_coords=None) -> LayerData:
    """Decode a DXT1-compressed layer (main graphics or damage/smudge)."""
    reader = BinaryReader(chunk)
    coords, flags, draws = _read_layer_header(reader, has_coords)

    if coords is None:
        coords = fallback_coords

    x0, y0, x1, y1 = coords
    stride = frame_w * 4
    img = bytearray(frame_h * stride)

    reuse_prev = bool(flags & 0x80)
    if reuse_prev and prev_rgba is not None:
        img[:] = prev_rgba

    draw_index = 0
    draw_number = draws[0] if draws else 0
    draw_mode = False

    for by in range(y0, y1, 4):
        for bx in range(x0, x1, 4):
            while draw_number <= 0:
                draw_index += 1
                if draw_index >= len(draws):
                    draw_number = 0
                    break
                draw_number = draws[draw_index]
                draw_mode = bool(draw_index % 2)
            draw_number -= 1

            if draw_mode:
                pixels = _decode_bc1_block(reader)
                for m in range(4):
                    py = by + m
                    if py >= frame_h:
                        continue
                    row_off = py * stride
                    for n in range(4):
                        px = bx + n
                        if px >= frame_w:
                            continue
                        r, g, b, a = pixels[m * 4 + n]
                        off = row_off + px * 4
                        img[off] = r
                        img[off + 1] = g
                        img[off + 2] = b
                        img[off + 3] = a

    return LayerData(coordinates=coords, rgba=img, width=frame_w, height=frame_h)


def _decode_mono_layer(chunk: bytes, frame_w: int, frame_h: int,
                       has_coords: bool, prev_gray: bytearray | None,
                       fallback_coords=None) -> LayerData:
    """Decode a DXT4/BC4-compressed layer (shadow or player color)."""
    reader = BinaryReader(chunk)
    coords, flags, draws = _read_layer_header(reader, has_coords)

    if coords is None:
        coords = fallback_coords

    x0, y0, x1, y1 = coords
    img = bytearray(frame_h * frame_w)

    reuse_prev = bool(flags & 0x80)
    if reuse_prev and prev_gray is not None:
        img[:] = prev_gray

    draw_index = 0
    draw_number = draws[0] if draws else 0
    draw_mode = False

    for by in range(y0, y1, 4):
        for bx in range(x0, x1, 4):
            while draw_number <= 0:
                draw_index += 1
                if draw_index >= len(draws):
                    draw_number = 0
                    break
                draw_number = draws[draw_index]
                draw_mode = bool(draw_index % 2)
            draw_number -= 1

            if draw_mode:
                pixels = _decode_bc4_block(reader)
                for m in range(4):
                    py = by + m
                    if py >= frame_h:
                        continue
                    for n in range(4):
                        px = bx + n
                        if px >= frame_w:
                            continue
                        val = pixels[m * 4 + n]
                        img[py * frame_w + px] = val if val is not None else 0

    return LayerData(coordinates=coords, grayscale=img, width=frame_w, height=frame_h)


# ---------------------------------------------------------------------------
# Top-level parser
# ---------------------------------------------------------------------------

def parse_sld(filepath: str | Path) -> SLDFile:
    """Parse an SLD file and return decoded frames with all layers."""
    data = Path(filepath).read_bytes()
    reader = BinaryReader(data)

    sig = reader.read(4).decode('ascii', errors='replace')
    if sig != 'SLDX':
        raise ValueError(f"Not an SLD file (signature: {sig!r})")

    version = reader.u16()
    num_frames = reader.u16()
    unknown1 = reader.u32()
    unknown2 = reader.u32()

    header = SLDHeader(sig, version, num_frames, unknown1, unknown2)
    sld = SLDFile(header=header)

    prev_frame: SLDFrame | None = None

    for i in range(num_frames):
        w = reader.s16()
        h = reader.s16()
        hx = reader.s16()
        hy = reader.s16()
        ftype = reader.u8()
        funknown = reader.u8()
        fidx = reader.u16()

        frame = SLDFrame(
            width=w, height=h,
            hotspot_x=hx, hotspot_y=hy,
            frame_type=ftype, unknown=funknown,
            frame_index=fidx,
        )

        if ftype & 0x01:
            chunk = reader.read_chunk()
            prev_main = prev_frame.main.rgba if (prev_frame and prev_frame.main) else None
            frame.main = _decode_rgb_layer(chunk, w, h, True, prev_main)

        if ftype & 0x02:
            chunk = reader.read_chunk()
            prev_shadow = prev_frame.shadow.grayscale if (prev_frame and prev_frame.shadow) else None
            frame.shadow = _decode_mono_layer(chunk, w, h, True, prev_shadow)

        if ftype & 0x04:
            _ = reader.read_chunk()

        if ftype & 0x08:
            chunk = reader.read_chunk()
            fallback = frame.main.coordinates if frame.main else (0, 0, w, h)
            prev_smudge = prev_frame.smudge.rgba if (prev_frame and prev_frame.smudge) else None
            frame.smudge = _decode_rgb_layer(chunk, w, h, False, prev_smudge, fallback)

        if ftype & 0x10:
            chunk = reader.read_chunk()
            fallback = frame.main.coordinates if frame.main else (0, 0, w, h)
            prev_player = prev_frame.player.grayscale if (prev_frame and prev_frame.player) else None
            frame.player = _decode_mono_layer(chunk, w, h, False, prev_player, fallback)

        sld.frames.append(frame)
        prev_frame = frame

    return sld


# ---------------------------------------------------------------------------
# Image export helpers
# ---------------------------------------------------------------------------

def frame_to_image(frame: SLDFrame, layer: str = "main") -> Image.Image | None:
    """Convert a decoded frame layer to a PIL Image."""
    if layer == "main" and frame.main and frame.main.rgba is not None:
        return Image.frombytes('RGBA', (frame.main.width, frame.main.height), bytes(frame.main.rgba))
    elif layer == "shadow" and frame.shadow and frame.shadow.grayscale is not None:
        return Image.frombytes('L', (frame.shadow.width, frame.shadow.height), bytes(frame.shadow.grayscale))
    elif layer == "player" and frame.player and frame.player.grayscale is not None:
        return Image.frombytes('L', (frame.player.width, frame.player.height), bytes(frame.player.grayscale))
    elif layer == "smudge" and frame.smudge and frame.smudge.rgba is not None:
        return Image.frombytes('RGBA', (frame.smudge.width, frame.smudge.height), bytes(frame.smudge.rgba))
    return None


def export_all_frames(sld: SLDFile, output_dir: str | Path, basename: str,
                      layers: list[str] | None = None):
    """Export all frames of an SLD file to PNGs."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if layers is None:
        layers = ["main", "shadow", "player", "smudge"]

    exported = []
    for i, frame in enumerate(sld.frames):
        for layer_name in layers:
            img = frame_to_image(frame, layer_name)
            if img is not None:
                suffix = f"_{layer_name}" if layer_name != "main" else ""
                filename = f"{basename}_frame{i:04d}{suffix}.png"
                path = output_dir / filename
                img.save(path)
                exported.append(str(path))

    return exported
