"""Pillow fallback renderer: Cyrillic-capable fonts and a phone-legible scale.

Regression for the 2026-12-01 Mac incident: with MAX_TABLE_AS_IMAGE=true and no
Playwright in the gateway environment, every table went through the Pillow
fallback, whose font list only knew Linux (DejaVu), matplotlib and Windows
(Segoe). On macOS all candidates miss, ``ImageFont.load_default()`` is used, and
Cyrillic renders as blank boxes at an 18 px cell font — unreadable in MAX.
"""

import hashlib
import json
import re
from pathlib import Path

import httpx
import pytest
from max.mixins import media_upload
from max.mixins import table_renderer as tr
from PIL import Image, ImageDraw

import adapter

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


def _pillow_render(monkeypatch, tmp_path: Path, lines=TABLE_LINES) -> Path:
    """Use real Pillow layout and cache, with no network or auto-install."""
    async def fake_upload(file_path, media_type):
        assert media_type == "image"
        return file_path

    monkeypatch.delenv("MAX_AUTO_INSTALL_PLAYWRIGHT", raising=False)
    monkeypatch.setattr(tr, "_playwright_importable", lambda: False)
    inst = _renderer()
    inst._upload = fake_upload
    inst._table_image_dir = tmp_path
    token = adapter.asyncio.run(inst._render_table_as_image(lines))
    assert token is not None
    out = Path(token)
    assert out.is_file()
    return out


@pytest.fixture
def offline_pillow_send(monkeypatch, tmp_path, max_config):
    monkeypatch.delenv("MAX_AUTO_INSTALL_PLAYWRIGHT", raising=False)
    monkeypatch.setattr(tr, "_playwright_importable", lambda: False)
    inst = adapter.MaxAdapter(max_config)
    inst._table_as_image = True
    inst._table_image_dir = tmp_path
    requests, uploads = [], []

    def handle(request):
        assert request.method == "POST"
        requests.append((request.url.path, json.loads(request.content or b"{}")))
        if request.url.path == "/uploads":
            assert request.url.params["type"] == "image"
            return httpx.Response(200, json={"url": "https://cdn.max.ru/upload"})
        assert request.url.path == "/messages"
        return httpx.Response(200, json={"message": {"message_id": "offline"}})

    async def upload_to_cdn(session, url, path, media_type, *, admitted):
        assert media_type == "image"
        with Image.open(path) as im:
            assert im.format == "PNG"
            im.load()
            uploads.append(im.size)
        return 200, {"token": "pillow-token"}

    monkeypatch.setattr(media_upload, "post_file", upload_to_cdn)

    async def send(lines):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            inst._http_client = client
            result = await inst.send("user:123", "\n".join(lines), voice_after_text=False)
        assert result.success, result
        return requests, uploads

    return send


@pytest.mark.asyncio
async def test_pillow_tall_table_sends_text_without_canvas_or_upload(
    monkeypatch, tmp_path, offline_pillow_send,
):
    # 2400 characters overflow every allocation; 1500 now fits as a 1194×7028 PNG
    # once the slack of the four short columns is handed to the long one.
    cells = ["x" * 2400, *["x" * 50] * 4]
    lines = ["| Name | Owner | Age | Tier | Plan |", "|---|---|---|---|---|",
             "| " + " | ".join(f"`{cell}`" for cell in cells) + " |"]
    allocations = []
    new = Image.new

    def trace(mode, size, *args, **kwargs):
        allocations.append(size)
        return new(mode, size, *args, **kwargs)

    monkeypatch.setattr(Image, "new", trace)
    requests, uploads = await offline_pillow_send(lines)
    assert allocations == [(1, 1)]  # text measurement is not a table canvas
    assert not uploads
    assert [path for path, _ in requests] == ["/messages"]
    body = requests[0][1]
    assert "attachments" not in body
    assert body["text"] == adapter.MaxAdapter._render_table(lines)
    data_row = body["text"].splitlines()[2].replace("\u200b", "")
    assert [cell.strip(" `") for cell in data_row.split("|")[1:-1]] == cells
    assert not list(tmp_path.glob("*.png"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("height", "short_rows", "wrapped_lines"), [(7680, 69, 48), (7681, 68, 50)])
async def test_pillow_canvas_height_boundary(
    monkeypatch, offline_pillow_send, height, short_rows, wrapped_lines,
):
    # Fix only row-height measurement so the exact boundary is portable across
    # installed fonts. Keep actual advances, wrapping, drawing and PNG encoding.
    from PIL import ImageFont

    bbox = ImageFont.FreeTypeFont.getbbox

    def fixed_ag(font, text, *args, **kwargs):
        if text == "Ag":
            return (0, 0, 50, 37)  # line_h = 41 with leading
        return bbox(font, text, *args, **kwargs)

    monkeypatch.setattr(ImageFont.FreeTypeFont, "getbbox", fixed_ag)
    # Each code word fits the full column, but two words cannot fit together.
    word = "`" + "X" * 36 + "`"
    lines = ["| A |", "|---|", *["| X |"] * short_rows,
             "| " + " ".join([word] * wrapped_lines) + " |"]
    requests, uploads = await offline_pillow_send(lines)
    if height == 7680:
        assert uploads == [(1200, height)]
        assert [path for path, _ in requests] == ["/uploads", "/messages"]
    else:
        assert not uploads
        assert requests and all(path == "/messages" for path, _ in requests)
        assert all("attachments" not in body for _, body in requests)
        assert "".join(body["text"].split("\n", 1)[1] for _, body in requests) == (
            adapter.MaxAdapter._render_table(lines)
        )


@pytest.mark.asyncio
async def test_pillow_short_columns_share_one_panel_in_send(monkeypatch, offline_pillow_send):
    headers = ["Name", "Owner", "Age", "Tier", "Plan", "Score"]
    cells = [[f"Item{i:02}", "Ops", "28", "A", "Pro", str(i)] for i in range(50)]
    lines = ["| " + " | ".join(headers) + " |", "|---|---|---|---|---|---|",
             *("| " + " | ".join(row) + " |" for row in cells)]
    drawn_headers, drawn_cells = [], []
    text = ImageDraw.ImageDraw.text

    def trace(draw, xy, value, *args, **kwargs):
        if kwargs["fill"] == "#ffffff":
            drawn_headers.append((xy[1], value))
        else:
            drawn_cells.append(value)
        return text(draw, xy, value, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", trace)
    requests, uploads = await offline_pillow_send(lines)
    assert [path for path, _ in requests] == ["/uploads", "/messages"]
    assert len(uploads) == 1
    width, height = uploads[0]
    assert width <= 1200 and height <= 7680, uploads
    assert requests[-1][1]["attachments"] == [
        {"type": "image", "payload": {"token": "pillow-token"}},
    ]
    assert [value for _, value in drawn_headers] == headers
    assert len({y for y, _ in drawn_headers}) == 1  # all six share one header band
    assert drawn_cells == [value for row in cells for value in row]


@pytest.mark.asyncio
async def test_pillow_retries_fixed_groups_within_height_limit(monkeypatch, offline_pillow_send):
    """When the compact plan is too tall but fixed column groups fit, the PNG
    is kept instead of falling back to text. The row count that leaves this
    window depends on the font metrics (8 on macOS Menlo, fewer on DejaVu), so
    the test looks for it; past the window both plans must send text."""
    code = "X" * 150
    row = "| " + " | ".join([f"`{code}`"] * 4 + ["1", "Archived"]) + " |"
    allocations, header_bands = [], {}
    new, text = Image.new, ImageDraw.ImageDraw.text

    def trace_new(mode, size, *args, **kwargs):
        allocations.append(size)
        return new(mode, size, *args, **kwargs)

    def trace_text(draw, xy, value, *args, **kwargs):
        if kwargs["fill"] == "#ffffff":
            header_bands.setdefault(xy[1], []).append(value)
        return text(draw, xy, value, *args, **kwargs)

    monkeypatch.setattr(Image, "new", trace_new)
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", trace_text)
    requests, uploads = [], []
    for row_count in range(3, 13):
        allocations.clear()
        header_bands.clear()
        requests.clear()
        uploads.clear()
        requests, uploads = await offline_pillow_send(
            ["| A | B | C | D | I | F |", "|---|---|---|---|---|---|", *[row] * row_count]
        )
        if len(uploads) == 1 and len(header_bands) == 1:
            continue  # the compact plan still fits
        if len(uploads) == 1:
            (size,) = uploads
            assert size[0] <= 1200 and size[1] <= 7680
            assert [path for path, _ in requests] == ["/uploads", "/messages"]
            assert allocations == [(1, 1), size]
            assert list(header_bands.values()) == [["A", "B", "C", "D", "I"], ["F"]]
            assert requests[-1][1]["attachments"] == [
                {"type": "image", "payload": {"token": "pillow-token"}},
            ]
            return
        break  # text: both plans overflow, and stay so for taller tables
    pytest.skip("no row count leaves a fixed-group retry window for these font metrics")


@pytest.mark.asyncio
async def test_pillow_taller_table_sends_text_after_both_plans(
    monkeypatch, tmp_path, offline_pillow_send,
):
    code = "X" * 150
    row = "| " + " | ".join([f"`{code}`"] * 4 + ["1", "Archived"]) + " |"
    lines = ["| A | B | C | D | I | F |", "|---|---|---|---|---|---|", *[row] * 10]
    allocations = []
    new = Image.new

    def trace_new(mode, size, *args, **kwargs):
        allocations.append(size)
        return new(mode, size, *args, **kwargs)

    monkeypatch.setattr(Image, "new", trace_new)
    requests, uploads = await offline_pillow_send(lines)
    assert allocations == [(1, 1)]
    assert not uploads and not list(tmp_path.glob("*.png"))
    assert requests and all(path == "/messages" for path, _ in requests)
    assert all("attachments" not in body for _, body in requests)


def test_pillow_ignores_v2_png_in_cache(monkeypatch, tmp_path):
    digest = hashlib.md5(f"pillow:v2:{TABLE_LINES}".encode(), usedforsecurity=False)
    stale = tmp_path / f"table_{digest.hexdigest()[:12]}.png"
    Image.new("RGB", (1, 1)).save(stale)
    original = stale.read_bytes()

    fresh = _pillow_render(monkeypatch, tmp_path)
    assert fresh != stale
    with Image.open(fresh) as im:
        assert im.format == "PNG" and im.width > 1
        im.load()
    assert stale.read_bytes() == original
    assert _pillow_render(monkeypatch, tmp_path) == fresh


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


CANARY_TABLE = [
    "| Инструмент | Окружение |",
    "|---|---|",
    "| **Telegram MCP** v3.3.50 · Python 3.13 | `~/.hermes/local-runtime/telegram-mcp-v3.3.50/.venv` |",
    "| **Scrapling** 0.5.2 · Python 3.11 | `~/.hermes/local-runtime/scrapling/venv` |",
]


def test_pillow_preview_matches_canary_type_scale(monkeypatch, tmp_path):
    """At 360px, the rendered mono must match the approved canary scale."""
    import os
    import shutil

    calls = []
    text = ImageDraw.ImageDraw.text

    def trace(draw, xy, value, *args, **kwargs):
        calls.append((value, kwargs["font"]))
        return text(draw, xy, value, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", trace)
    out = _pillow_render(monkeypatch, tmp_path, CANARY_TABLE)
    with Image.open(out) as im:
        mono = next(face for value, face in calls if value.startswith("~/"))
        assert mono.size * 360 / im.width >= 45 * 360 / 1440, im.size
    pieces = [value for value, face in calls if face is mono]
    # Where the pieces break depends on the face (Menlo vs DejaVu); what must
    # hold is that every character of every code span is drawn, in order.
    spans = "".join(re.findall(r"`([^`]+)`", "\n".join(CANARY_TABLE)))
    assert "".join(pieces) == spans and len(pieces) >= 2
    if dump := os.environ.get("CANARY_TABLE_DUMP"):
        with Path(dump).open("xb") as file, out.open("rb") as source:
            shutil.copyfileobj(source, file)


@pytest.mark.parametrize("ncols", [4, 5, 12])
def test_wide_pillow_table_fits_preview_without_losing_cell_content(monkeypatch, tmp_path, ncols):
    paths = [f"~/local-runtime/{chr(65 + i) * 24}/.venv/bin/python" for i in range(ncols)]
    lines = [
        "| " + " | ".join(f"Колонка {i + 1}" for i in range(ncols)) + " |",
        "|" + "---|" * ncols,
        "| " + " | ".join(f"`{path}`" for path in paths) + " |",
    ]
    text = ImageDraw.ImageDraw.text
    line = ImageDraw.ImageDraw.line
    pieces = []
    dividers = []

    def trace_text(draw, xy, value, *args, **kwargs):
        if kwargs.get("fill") == "#0f172a":
            font = kwargs["font"]
            pieces.append((xy, value, font.size, draw.textbbox(xy, value, font=font)))
        return text(draw, xy, value, *args, **kwargs)

    def trace_line(draw, xy, *args, **kwargs):
        (x0, y0), (x1, y1) = xy
        if x0 == x1:
            dividers.append((x0, y0, y1))
        return line(draw, xy, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", trace_text)
    monkeypatch.setattr(ImageDraw.ImageDraw, "line", trace_line)
    out = _pillow_render(monkeypatch, tmp_path, lines)
    with Image.open(out) as im:
        assert im.width <= 1200, im.size
        im.load()
        remaining = iter(pieces)
        for path in paths:
            drawn = ""
            while len(drawn) < len(path):
                (x, y), value, size, (left, top, right, bottom) = next(remaining)
                assert size * 360 / im.width >= 11.25
                edge = min(edge for edge, y0, y1 in dividers if edge > x and y0 <= y < y1)
                assert 0 <= left < right <= edge - 8
                assert 0 <= top < bottom <= im.height
                drawn += value
            assert drawn == path
        assert next(remaining, None) is None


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
        assert im.width <= 1200, im.size  # PNG fits the 360px preview type budget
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


def test_squeezed_column_keeps_header_word_on_one_line(monkeypatch, tmp_path):
    """A column narrowed by a long neighbour must not split its header word.

    Live 2026-12-02: ``Инструмент`` came out as ``Инструмен`` + ``т`` because the
    shrink step treated the first column as wide and cut it below the bold
    header's own width. Checked through the draw calls so it holds for any
    face; the code spans must still be drawn whole and in order.
    """
    calls = []
    text = ImageDraw.ImageDraw.text

    def trace(draw, xy, value, *args, **kwargs):
        calls.append((value, kwargs["font"], xy[1], kwargs["fill"]))
        return text(draw, xy, value, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", trace)
    _pillow_render(monkeypatch, tmp_path, REAL_TABLE)
    headers = [(y, value) for value, _, y, fill in calls if fill == "#ffffff"]
    assert [value for _, value in headers] == ["Инструмент", "Версия", "Окружение"]
    assert len({y for y, _ in headers}) == 1  # the header stays on one line
    mono = next(face for value, face, _, _ in calls if value.startswith("~/"))
    spans = "".join(re.findall(r"`([^`]+)`", "\n".join(REAL_TABLE)))
    assert "".join(value for value, face, _, _ in calls if face is mono) == spans


@pytest.mark.asyncio
async def test_reclaim_never_makes_the_table_taller(offline_pillow_send):
    """Reclaimed slack must not add lines to repeated short rows."""
    lines = ["| Note | Path |", "|---|---|", "| we use it at our lab | `" + "X" * 36 + "` |"]
    lines += ["| we use it at work | - |"] * 60
    _, uploads = await offline_pillow_send(lines)
    assert len(uploads) == 1  # the plain allocation renders 1199×5380
    assert uploads[0][1] <= 6000, uploads


@pytest.mark.asyncio
async def test_header_floor_keeps_png_that_plain_widths_fitted(offline_pillow_send):
    """Raised floors alone must not push a fitting table to the text fallback."""
    code = "`" + "X" * 21 + "`"
    lines = ["| Configuration | B | C | D |", "|---|---|---|---|"]
    lines += [f"| Yes | {code} | {code} | {code} |"] * 45
    _, uploads = await offline_pillow_send(lines)
    assert len(uploads) == 1  # the plain allocation renders 1198×6074
    assert uploads[0][0] <= 1200 and uploads[0][1] <= 7680, uploads


@pytest.mark.asyncio
async def test_shaped_code_span_wraps_like_the_exact_walk(monkeypatch, offline_pillow_send):
    """Under RAQM a combining mark adds no advance, so per-character advances
    are not additive; the wrap must then measure every step (as before) instead
    of trusting the sum, which would add a line per cell and push the table to
    text. Shaping is simulated so the test runs on non-RAQM Pillow too."""
    real = ImageDraw.ImageDraw.textlength

    def shaped(self, text, *args, **kwargs):
        if "\u0301" in text:
            if text == "\u0301":  # a lone mark still takes an advance
                return real(self, "a", *args, **kwargs)
            return real(self, text.replace("\u0301", ""), *args, **kwargs)
        return real(self, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "textlength", shaped)
    cell = "`" + "a\u0301" * 49 + "`"
    lines = ["| Name |", "|---|", *(f"| {cell} |" for _ in range(50))]
    _, uploads = await offline_pillow_send(lines)
    assert len(uploads) == 1  # two lines per cell: 1200×6688
    assert uploads[0][1] <= 7680, uploads


def test_proportional_long_word_is_measured_at_every_step(monkeypatch, tmp_path):
    """Kerning can cancel across a word while moving where a prefix fits, so
    only the monospace code face may trust per-character advances."""
    calls = []
    real = ImageDraw.ImageDraw.textlength

    def counting(self, text, *args, **kwargs):
        if "W" in text and len(text) > 1:
            calls.append(len(text))
        return real(self, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "textlength", counting)
    _pillow_render(monkeypatch, tmp_path, ["| Name |", "|---|", f"| {'W' * 90} |"])
    # The exact walk measures each growing prefix; an additive walk would not.
    assert sum(1 for n in calls if n > 2) >= 60, len(calls)
