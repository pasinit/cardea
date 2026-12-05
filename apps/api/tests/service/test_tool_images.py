"""Screenshots in a tool result reach the session as MCP image content."""

import asyncio
import base64
import io
from typing import Any

import httpx2
import pytest
from mcp import types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from PIL import Image

from cardea.service import tool_images
from cardea.service.tool_endpoint import ToolEndpoint


def png(width: int, height: int) -> bytes:
    """A page-like PNG: stripes, so tiles differ and nothing compresses to nothing."""
    image = Image.new("RGB", (width, height), "white")
    for top in range(0, height, 40):
        image.paste((top % 255, 80, 160), (0, top, width, min(top + 8, height)))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def listing(files: dict[str, bytes]) -> dict[str, Any]:
    """An env.try-shaped output naming `files` by path, and a reader for them."""
    names = {f"a{index}": path for index, path in enumerate(files)}
    return {
        "artifacts": [
            {"name": name, "bytes": len(files[path]), "sha256": "x", "parts": []}
            for name, path in names.items()
        ],
        "scenarios": [
            {"name": "screenshots", "artifacts": [{"name": n, "path": p} for n, p in names.items()]}
        ],
    }


def reader(files: dict[str, bytes]) -> Any:
    by_name = {f"a{index}": content for index, content in enumerate(files.values())}

    def read(artifact: dict[str, Any]) -> bytes:
        return by_name[artifact["name"]]

    return read


def sizes(blocks: list[types.ImageContent]) -> list[tuple[int, int]]:
    found = []
    for block in blocks:
        assert block.type == "image" and block.mime_type == "image/png"
        with Image.open(io.BytesIO(base64.b64decode(block.data))) as image:
            found.append(image.size)
    return found


def test_a_phone_capture_keeps_its_pixels() -> None:
    files = {"screenshots/p1-mobile-390.png": png(390, 844)}
    shown = tool_images.show(
        {"screenshots/p1-mobile-390.png": listing(files)["artifacts"][0]}, reader(files)
    )
    assert sizes(shown.blocks) == [(390, 844)]
    assert "p1-mobile-390.png 390x844" in shown.note() and not shown.skipped


def test_a_tall_page_is_cut_into_tiles_top_to_bottom() -> None:
    tiles = tool_images.tiles(png(1280, 5000))
    assert [label for _, label in tiles] == [
        "rows 0-1568 of 5000",
        "rows 1568-3136 of 5000",
        "rows 3136-4704 of 5000",
        "rows 4704-5000 of 5000",
    ]
    assert [Image.open(io.BytesIO(t)).size for t, _ in tiles] == [
        (1280, 1568),
        (1280, 1568),
        (1280, 1568),
        (1280, 296),
    ]


def test_a_wide_capture_is_scaled_to_the_long_edge_limit() -> None:
    [(content, label)] = tool_images.tiles(png(2560, 1000))
    assert Image.open(io.BytesIO(content)).size == (1568, 612) and label == "1568x612"


def test_a_page_past_the_tile_limit_says_where_it_was_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tool_images, "MAX_TILES", 2)
    tiles = tool_images.tiles(png(390, 5000))
    assert len(tiles) == 2 and tiles[-1][1].endswith("(page cut at 3136 px)")


def test_non_png_bytes_and_huge_canvases_are_skipped_never_sent_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = {
        "dom.html": b"<html></html>",
        "fake.png": b"not a png at all",
        "huge.png": png(400, 400),
        "ok.png": png(100, 50),
    }
    monkeypatch.setattr(tool_images, "MAX_PIXELS", 100_000)
    artifacts = {e["name"]: e for e in listing(files)["artifacts"]}
    by_path = {path: artifacts[f"a{index}"] for index, path in enumerate(files)}
    shown = tool_images.show(by_path, reader(files))
    assert sizes(shown.blocks) == [(100, 50)]
    assert shown.skipped == [
        "fake.png (could not be read as a PNG)",
        "huge.png (could not be read as a PNG)",
    ]
    assert "dom.html" not in shown.note()
    assert "not a png" not in shown.note()


def test_a_results_image_budget_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_images, "MAX_IMAGES", 2)
    files = {"a.png": png(390, 4000), "b.png": png(390, 800)}
    artifacts = {e["name"]: e for e in listing(files)["artifacts"]}
    shown = tool_images.show({"a.png": artifacts["a0"], "b.png": artifacts["a1"]}, reader(files))
    assert len(shown.blocks) == 2
    assert shown.skipped == [
        "a.png from tile 3 (over this result's image budget)",
        "b.png (over this result's image budget)",
    ]


def test_the_endpoint_adds_images_only_to_successful_results() -> None:
    files = {"screenshots/p1-mobile-390.png": png(390, 900), "report.txt": b"text"}
    output = listing(files)

    async def call(name: str, arguments: dict[str, Any], gone: Any) -> types.CallToolResult:
        raise AssertionError("not called")

    endpoint = ToolEndpoint([], call, images=reader(files))
    ok = types.CallToolResult(
        content=[types.TextContent(type="text", text="{}")], structured_content=output
    )
    shown = asyncio.run(endpoint._show_images(ok))
    kinds = [block.type for block in shown.content]
    assert kinds == ["text", "text", "image"]
    assert shown.structured_content == output
    failed = ok.model_copy(update={"is_error": True})
    assert asyncio.run(endpoint._show_images(failed)) is failed
    # Without a reader (and for results without PNGs) the result is unchanged.
    assert asyncio.run(ToolEndpoint([], call)._show_images(ok)) is ok
    plain = types.CallToolResult(content=[], structured_content={"ok": True})
    assert asyncio.run(endpoint._show_images(plain)) is plain


@pytest.mark.loopback
def test_an_mcp_client_receives_the_screenshot_as_image_content() -> None:
    files = {"screenshots/p1-desktop-1280.png": png(1280, 2000)}
    output = listing(files)

    async def call(name: str, arguments: dict[str, Any], gone: Any) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="{}")], structured_content=output
        )

    tool = types.Tool(name="env-try", input_schema={"type": "object"})

    async def use(endpoint: ToolEndpoint) -> types.CallToolResult:
        headers = {"Authorization": f"Bearer {endpoint.token}"}
        async with (
            httpx2.AsyncClient(headers=headers) as http,
            streamable_http_client(endpoint.url, http_client=http) as streams,
            ClientSession(*streams) as session,
        ):
            await session.initialize()
            return await session.call_tool("env-try", {})

    with ToolEndpoint([tool], call, images=reader(files)) as endpoint:
        result = asyncio.run(use(endpoint))
    images = [block for block in result.content if isinstance(block, types.ImageContent)]
    assert sizes(images) == [(1280, 1568), (1280, 432)]
    texts = [block.text for block in result.content if isinstance(block, types.TextContent)]
    assert any("rows 0-1568 of 2000" in text for text in texts)
    # No text block carries the image bytes.
    assert not any(images[0].data[:64] in text for text in texts)
