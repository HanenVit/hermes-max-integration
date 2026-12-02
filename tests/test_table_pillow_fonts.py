"""Pillow fallback renderer: Cyrillic-capable fonts and a phone-legible scale.

Regression for the 2026-12-01 Mac incident: with MAX_TABLE_AS_IMAGE=true and no
Playwright in the gateway environment, every table went through the Pillow
fallback, whose font list only knew Linux (DejaVu), matplotlib and Windows
(Segoe). On macOS all candidates miss, ``ImageFont.load_default()`` is used, and
Cyrillic renders as blank boxes at an 18 px cell font — unreadable in MAX.
"""

from pathlib import Path

from PIL import Image

import adapter
from mixins import table_renderer as tr

TABLE_LINES = [
    "| Инструмент | Окружение |",
    "|---|---|",
    "| Telegram MCP | `~/.hermes/local-runtime/telegram-mcp-v3.3.50/.venv` |",
    "| Scrapling | `~/.hermes/local-runtime/scrapling/venv` |",
]


def _renderer():
    inst = adapter.MaxAdapter.__new__(adapter.MaxAdapter)
    inst._upload = None  # the render helper is awaited separately from upload
    return inst


def _pillow_render(monkeypatch, tmp_path: Path) -> Path:
    """Run only the Pillow branch of ``_render_table_as_image`` and return the PNG."""
    out = tmp_path / "pillow.png"
    captured = {}

    async def fake_upload(path, kind):
        captured["path"] = path
        return "token"

    monkeypatch.setattr(tr, "_playwright_importable", lambda: False)
    inst = _renderer()
    inst._upload = fake_upload
    inst._table_cache_path = lambda lines, engine: out
    token = adapter.asyncio.run(inst._render_table_as_image(TABLE_LINES))
    assert token == "token"
    assert out.is_file()
    return out


def _resolve_pillow_fonts():
    """The (regular, bold, italic, mono) tuple the Pillow branch would pick."""
    return tr.TableRendererMixin._pillow_font_tuple(36, 40)


def _has_cyrillic(font) -> bool:
    """True when the face has a real ``Щ`` glyph (missing glyphs draw nothing)."""
    return font.getmask("Щ").getbbox() is not None


def test_pillow_fonts_render_cyrillic():
    fonts = _resolve_pillow_fonts()
    assert fonts is not None and fonts[0] is not None, "no Cyrillic-capable font found"
    for font in fonts:
        assert _has_cyrillic(font), f"{font.path} lacks Cyrillic"


def test_pillow_png_is_large_and_decodable(monkeypatch, tmp_path):
    out = _pillow_render(monkeypatch, tmp_path)
    with Image.open(out) as im:
        assert im.format == "PNG"
        # 2x scale: the two-row sample table must be far above the old 18 px look.
        assert im.width >= 1000
        assert im.height >= 200


REAL_TABLE = [
    "| Инструмент | Версия | Окружение |",
    "|---|---|---|",
    "| Telegram MCP | v3.3.50 | `~/.hermes/local-runtime/telegram-mcp-v3.3.50/.venv` |",
    "| Scrapling | 0.4.1 | `~/.hermes/local-runtime/scrapling/venv` |",
    "| Hermes gateway | 8642 | `~/.hermes/hermes-agent/venv` (Python 3.13, без Playwright) |",
    "| Koinju MCP | OAuth | `https://mcp.koinju.io/mcp` |",
]


def test_real_table_renders_at_2x(monkeypatch, tmp_path):
    """The 2026-12-01 sample table: wide canvas, real pixels, not a blank sheet."""
    import os

    out = tmp_path / "real.png"
    if os.environ.get("TABLE_DUMP"):
        out = Path(os.environ["TABLE_DUMP"])
    inst = _renderer()

    async def fake_upload(file_path, media_type):
        return "token"

    inst._upload = fake_upload
    inst._table_cache_path = lambda table_lines, engine: out
    monkeypatch.setattr(tr, "_playwright_importable", lambda: False)
    assert adapter.asyncio.run(inst._render_table_as_image(REAL_TABLE)) == "token"
    with Image.open(out) as im:
        im = im.convert("L")
        assert im.width >= 1200, im.size  # 2x canvas; wider than any 1x render
        # Non-background pixels must dominate: a blank sheet means glyphs failed.
        hist = im.histogram()
        dark = sum(hist[:128])
        assert dark > im.width * im.height * 0.05, f"only {dark} dark px"


LONG_MONO = "`" + "~/.hermes/local-runtime/telegram-mcp-v3.3.50/.venv/bin/python" + "`"


def test_broken_mono_word_is_not_letter_spaced_or_clipped(monkeypatch, tmp_path):
    """Regression: per-character tokens made the draw loop add a space after
    every character, so a wrapped path was drawn ~2x wide and clipped by the
    canvas edge (half of the path silently vanished)."""
    out = tmp_path / "mono.png"
    inst = _renderer()

    async def fake_upload(file_path, media_type):
        return "token"

    inst._upload = fake_upload
    inst._table_cache_path = lambda table_lines, engine: out
    monkeypatch.setattr(tr, "_playwright_importable", lambda: False)
    lines = ["| Путь |", "|---|", f"| {LONG_MONO} |"]
    assert adapter.asyncio.run(inst._render_table_as_image(lines)) == "token"

    rgb = Image.open(out).convert("RGB")
    W, H = rgb.size
    # Right border is drawn at x in [W-2, W). Text must keep the cell padding
    # (22 px) away from it; a letter-spaced overflow would touch the edge.
    border_x = W - 2
    raw = rgb.tobytes()  # RGB, 3 bytes per pixel, row-major
    HDR_BG = (0x1E, 0x29, 0x3B)  # header band is dark; exclude it from "text"
    text_x = []
    for y in range(H):
        row = y * W * 3
        for x in range(border_x):
            i = row + x * 3
            px = (raw[i], raw[i + 1], raw[i + 2])
            if px != HDR_BG and sum(px) < 300:
                text_x.append(x)
    assert text_x, "no text drawn"
    gap = border_x - max(text_x)
    assert gap >= 11, f"text runs to within {gap}px of the right border (clipped?)"
