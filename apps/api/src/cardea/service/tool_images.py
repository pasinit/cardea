"""Screenshots a tool call returned, as MCP image content the model can see.

A call's artifacts are stored as objects and listed in its output (ADR-037); a session
without file tools cannot open them, and a text rendering of a PNG is useless. MCP tool
results carry images natively (`ImageContent`: base64 data and a media type), and the
harnesses hand those blocks to the model as images. This module turns a result's PNG
artifacts into such blocks, within the model's image limits:

- an image wider than `MAX_EDGE` is scaled down to that width; a narrower one (a 390 px
  phone capture, a 1280 px desktop one) keeps its pixels;
- a page taller than `MAX_EDGE` is cut into tiles of at most `MAX_EDGE` px, top to bottom,
  at most `MAX_TILES` per image, so a long page is not shrunk to a sliver;
- each tile is at most `MAX_IMAGE_BYTES` as PNG, and one result's images at most
  `MAX_RESULT_BYTES` and `MAX_IMAGES` blocks; what does not fit is named in a text note.

Only bytes that are a PNG are decoded, and an image whose pixel count is over
`MAX_PIXELS` is not decoded at all. Nothing here ever puts image bytes into text.
"""

import base64
import io
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from mcp import types
from PIL import Image

log = logging.getLogger(__name__)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MEDIA_TYPE = "image/png"
# Long edge the model sees without being resized again (Claude's guidance: 1568 px).
MAX_EDGE = 1568
MAX_TILES = 8
# The API refuses an image over 5 MB of base64; keep each well under it.
MAX_IMAGE_BYTES = 3 * 1048576
# One result's images, decoded bytes. The harness stream must carry it (see agent_session).
MAX_RESULT_BYTES = 6 * 1048576
MAX_IMAGES = 16
# Decoding bound: a small PNG can declare a huge canvas.
MAX_PIXELS = 40_000_000
# Artifacts stored per call are at most 1 MiB in all (ADR-038); read no more than that.
MAX_SOURCE_BYTES = 4 * 1048576


@dataclass
class Shown:
    """The blocks for one result and what was left out, by path, with the reason."""

    blocks: list[types.ImageContent] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def note(self) -> str:
        """A short text block naming each image shown (in order) and each one left out."""
        lines = []
        if self.labels:
            lines.append(
                f"Screenshots shown as images below ({len(self.labels)}): "
                + "; ".join(self.labels)
                + "."
            )
        if self.skipped:
            lines.append("Not shown as images: " + "; ".join(self.skipped) + ".")
        return "\n".join(lines)


def is_png(path: str, artifact: Mapping[str, Any]) -> bool:
    return path.lower().endswith(".png") and isinstance(artifact.get("bytes"), int)


def tiles(content: bytes) -> list[tuple[bytes, str]]:
    """A PNG as PNG tiles within the limits, with a label each (`rows a-b of h`); raises
    ValueError for content that is not a PNG or is too large to decode."""
    if not content.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG")
    with Image.open(io.BytesIO(content), formats=["PNG"]) as opened:
        width, height = opened.size
        if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
            raise ValueError(f"{width}x{height} px is too large to decode")
        image = opened.convert("RGBA" if opened.mode in ("RGBA", "LA", "P") else "RGB")
    if width > MAX_EDGE:
        height = max(1, round(height * MAX_EDGE / width))
        width = MAX_EDGE
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    found: list[tuple[bytes, str]] = []
    for top in range(0, height, MAX_EDGE):
        if len(found) >= MAX_TILES:
            break
        bottom = min(top + MAX_EDGE, height)
        tile = image.crop((0, top, width, bottom))
        encoded = _encode(tile)
        if len(encoded) > MAX_IMAGE_BYTES and tile.mode == "RGBA":
            encoded = _encode(tile.convert("RGB"))
        if len(encoded) > MAX_IMAGE_BYTES:
            raise ValueError("a tile is over the image size limit")
        whole = top == 0 and bottom == height
        label = f"{width}x{height}" if whole else f"rows {top}-{bottom} of {height}"
        found.append((encoded, label))
    if found and len(found) * MAX_EDGE < height:
        last, label = found[-1]
        found[-1] = (last, f"{label} (page cut at {len(found) * MAX_EDGE} px)")
    return found


def _encode(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=False, compress_level=6)
    return out.getvalue()


def show(
    artifacts: Mapping[str, Mapping[str, Any]], read: Callable[[dict[str, Any]], bytes]
) -> Shown:
    """Image blocks for the PNG artifacts among `artifacts` (by path, in path order)."""
    shown = Shown()
    total = 0
    for path, artifact in sorted(artifacts.items()):
        if not is_png(path, artifact):
            continue
        if int(artifact["bytes"]) > MAX_SOURCE_BYTES:
            shown.skipped.append(f"{path} (over {MAX_SOURCE_BYTES} bytes)")
            continue
        try:
            made = tiles(read(dict(artifact)))
        except Exception as error:  # an unreadable image is reported, never raised
            log.info("screenshot not shown", extra={"reason": type(error).__name__})
            shown.skipped.append(f"{path} (could not be read as a PNG)")
            continue
        for index, (encoded, label) in enumerate(made):
            if len(shown.blocks) >= MAX_IMAGES or total + len(encoded) > MAX_RESULT_BYTES:
                rest = "" if index == 0 else f" from tile {index + 1}"
                shown.skipped.append(f"{path}{rest} (over this result's image budget)")
                break
            total += len(encoded)
            shown.blocks.append(
                types.ImageContent(
                    type="image", data=base64.b64encode(encoded).decode(), mime_type=MEDIA_TYPE
                )
            )
            shown.labels.append(f"{path} {label}")
    return shown
