"""Pillow-based scene rendering: now playing, photo slideshow and idle clock.

Every scene is split in a static `base` image (rendered once) and an optional small dynamic
region (progress bar, clock) that is re-rendered on top of a clean copy of the base. That way a
progress update only touches a few rows of the framebuffer, which keeps the Pi Zero idle.
"""

from __future__ import annotations

import colorsys
import functools
import glob
import hashlib
import logging
import math
import os
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from .config import FrameConfig, StyleConfig
from .state import Photo, QrCard, Track

logger = logging.getLogger(__name__)

Box = tuple[int, int, int, int]
WHITE = (255, 255, 255)
# Dark backgrounds behind text that sits on top of photos / covers (badge, popups, corner).
PILL_ALPHA = 150
CONSOLE_ALPHA = 190
# The live view of a running update in the top-left corner: at most this many output lines.
CONSOLE_MAX_LINES = 8
# Rows of Sendspin sync numbers in the corner, under the system stats (see syncstats.py).
SYNC_ROWS = 3

# --------------------------------------------------------------------------------------- fonts

_FONT_FILES = {
    "light": ["Inter-Light", "DejaVuSans-ExtraLight", "DejaVuSans"],
    "regular": ["Inter-Regular", "DejaVuSans"],
    "medium": ["Inter-Medium", "Inter-Regular", "DejaVuSans"],
    "semibold": ["Inter-SemiBold", "Inter-Bold", "DejaVuSans-Bold"],
    "bold": ["Inter-Bold", "DejaVuSans-Bold"],
    "mono": ["DejaVuSansMono", "LiberationMono-Regular", "DejaVuSans"],  # update output
}


def _font_dirs() -> list[str]:
    dirs = []
    if env := os.environ.get("SENDSPIN_FRAME_FONTS"):
        dirs.append(env)
    dirs.append(str(Path(__file__).resolve().parent.parent / "fonts"))
    dirs += ["/usr/share/fonts", "/usr/local/share/fonts", str(Path.home() / ".local/share/fonts")]
    return dirs


@functools.cache
def _find_font(stem: str) -> str | None:
    for d in _font_dirs():
        for ext in ("ttf", "otf"):
            hits = glob.glob(f"{d}/**/{stem}.{ext}", recursive=True)
            if hits:
                return sorted(hits)[0]
    return None


class Fonts:
    def __init__(self, style: StyleConfig) -> None:
        self._paths: dict[str, str | None] = {}
        for weight, stems in _FONT_FILES.items():
            override = (style.font_bold if weight in ("bold", "semibold")
                        else None if weight == "mono" else style.font_regular)
            path = override if override and Path(override).exists() else None
            for stem in stems:
                if path:
                    break
                path = _find_font(stem)
            self._paths[weight] = path
        logger.info("Fonts: %s", {k: Path(v).name if v else "builtin" for k, v in self._paths.items()})

    @functools.lru_cache(maxsize=64)  # noqa: B019 - one Fonts instance per process
    def get(self, weight: str, size: int) -> ImageFont.FreeTypeFont:
        size = max(6, int(size))
        path = self._paths.get(weight)
        if path:
            return ImageFont.truetype(path, size)
        return ImageFont.load_default(size)


# ------------------------------------------------------------------------------------- helpers


def blurred_fill(img: Image.Image, size: tuple[int, int], brightness: float,
                 saturation: float = 1.25) -> Image.Image:
    """Cheap, smooth 'frosted' background: blur a tiny version, then scale up."""
    w, h = size
    small = ImageOps.fit(img.convert("RGB"), (max(8, w // 20), max(8, h // 20)),
                         Image.Resampling.BILINEAR)
    small = small.filter(ImageFilter.GaussianBlur(radius=max(1.5, small.width / 18)))
    small = ImageEnhance.Color(small).enhance(saturation)
    small = ImageEnhance.Brightness(small).enhance(brightness)
    bg = small.resize((w, h), Image.Resampling.BICUBIC)
    return _vignette(bg)


def _vignette(img: Image.Image, strength: float = 0.45) -> Image.Image:
    w, h = img.size
    # A radial mask built small and scaled up; cheap and smooth.
    sw, sh = 64, max(8, int(64 * h / w))
    mask = Image.radial_gradient("L").resize((sw, sh))
    mask = mask.point(lambda v: int(255 - min(255, max(0, v - 70) * 1.7) * strength))
    mask = mask.resize((w, h), Image.Resampling.BICUBIC)
    black = Image.new("RGB", img.size, (0, 0, 0))
    return Image.composite(img, black, mask)


def rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    ss = 3  # supersampled for smooth corners
    big = Image.new("L", (size[0] * ss, size[1] * ss), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1),
                                          radius=radius * ss, fill=255)
    return big.resize(size, Image.Resampling.LANCZOS)


def drop_shadow(base: Image.Image, box: Box, radius: int, blur: int, opacity: float,
                offset: tuple[int, int] = (0, 0)) -> None:
    x0, y0, x1, y1 = box
    pad = blur * 3
    sh = Image.new("L", (x1 - x0 + 2 * pad, y1 - y0 + 2 * pad), 0)
    ImageDraw.Draw(sh).rounded_rectangle((pad, pad, pad + x1 - x0, pad + y1 - y0),
                                         radius=radius, fill=int(255 * opacity))
    sh = sh.filter(ImageFilter.GaussianBlur(blur))
    base.paste((0, 0, 0), (x0 - pad + offset[0], y0 - pad + offset[1]), sh)


def draw_text(base: Image.Image, xy: tuple[float, float], text: str, font: ImageFont.FreeTypeFont,
              color: tuple[int, int, int] = WHITE, alpha: float = 1.0, anchor: str = "la",
              shadow: float = 0.0) -> None:
    """Alpha-blended text on an RGB image (ImageDraw alone can't blend on RGB)."""
    if not text:
        return
    left, top, right, bottom = font.getbbox(text, anchor=anchor)
    pad = max(2, int(font.size * 0.25)) if shadow else 1
    w, h = right - left + 2 * pad, bottom - top + 2 * pad
    ox, oy = int(xy[0]) + left - pad, int(xy[1]) + top - pad
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).text((pad - left, pad - top), text, font=font,
                              fill=int(255 * alpha), anchor=anchor)
    if shadow:
        sm = mask.filter(ImageFilter.GaussianBlur(max(1, font.size // 10)))
        sm = sm.point(lambda v: int(v * shadow))
        base.paste((0, 0, 0), (ox, oy + max(1, font.size // 24)), sm)
    base.paste(color, (ox, oy), mask)


def ellipsize(text: str, font: ImageFont.FreeTypeFont, max_w: float) -> str:
    if font.getlength(text) <= max_w:
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.getlength(text[:mid].rstrip() + ell) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ell


def wrap(text: str, font: ImageFont.FreeTypeFont, max_w: float, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for i, word in enumerate(words):
        trial = f"{cur} {word}".strip()
        if font.getlength(trial) <= max_w or not cur:
            cur = trial
            continue
        lines.append(cur)
        cur = word
        if len(lines) == max_lines - 1:
            cur = " ".join(words[i:])
            break
    if cur:
        lines.append(cur)
    lines = lines[:max_lines]
    return [ellipsize(line, font, max_w) for line in lines]


def accent_color(img: Image.Image) -> tuple[int, int, int]:
    """A vivid but readable colour from the artwork, for the progress bar."""
    small = img.convert("RGB").resize((40, 40), Image.Resampling.BILINEAR)
    q = small.quantize(colors=8, method=Image.Quantize.MEDIANCUT)
    palette = q.getpalette() or []
    best, best_score = None, 0.0
    for count, idx in q.getcolors() or []:
        r, g, b = (c / 255 for c in palette[idx * 3 : idx * 3 + 3])
        h, s, v = colorsys.rgb_to_hsv(r, g, b)
        score = count * (s ** 1.2) * (0.25 + v)
        if s > 0.22 and v > 0.18 and score > best_score:
            best, best_score = (h, s, v), score
    if best is None:
        return (236, 236, 236)
    h, s, v = best
    r, g, b = colorsys.hsv_to_rgb(h, min(s, 0.75), max(v, 0.88))
    return int(r * 255), int(g * 255), int(b * 255)


def placeholder_art(size: int, seed: str) -> Image.Image:
    """A simple 'record' tile, tinted from the track name, when there's no cover art."""
    hue = int(hashlib.md5(seed.encode()).hexdigest()[:4], 16) / 0xFFFF
    c1 = tuple(int(v * 255) for v in colorsys.hsv_to_rgb(hue, 0.55, 0.42))
    c2 = tuple(int(v * 255) for v in colorsys.hsv_to_rgb((hue + 0.08) % 1, 0.65, 0.18))
    grad = Image.linear_gradient("L").resize((size, size))
    tile = Image.composite(Image.new("RGB", (size, size), c2), Image.new("RGB", (size, size), c1), grad)
    d = ImageDraw.Draw(tile, "RGBA")
    cx = cy = size / 2
    for frac, alpha in ((0.36, 70), (0.30, 40), (0.24, 40), (0.11, 120)):
        r = size * frac
        d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(255, 255, 255, alpha),
                  width=max(1, size // 160))
    r = size * 0.02
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(235, 235, 235))
    return tile


STATUS_OK = (48, 209, 88)
STATUS_ERROR = (255, 69, 58)


MA_LOGO = Path(__file__).parent / "assets" / "music-assistant.png"


@functools.cache
def _ma_logo_mask() -> Image.Image:
    """The Music Assistant logo as an alpha mask (from the Music Assistant frontend, Apache-2.0)."""
    return Image.open(MA_LOGO).getchannel("A")


def status_badge(size: int, connected: bool) -> Image.Image:
    """The Music Assistant logo on a small dark disc: green = connected, red = not."""
    ss = 4  # supersampled, then scaled down for smooth edges
    s = size * ss
    badge = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(badge).ellipse((0, 0, s - 1, s - 1), fill=(0, 0, 0, PILL_ALPHA))
    logo = int(s * 0.58)
    mask = _ma_logo_mask().resize((logo, logo), Image.Resampling.LANCZOS)
    pos = ((s - logo) // 2, (s - logo) // 2 - s // 40)  # optically centred (house shape)
    badge.paste((*(STATUS_OK if connected else STATUS_ERROR), 255), pos, mask)
    return badge.resize((size, size), Image.Resampling.LANCZOS)


@functools.cache
def media_icon(kind: str, size: int) -> Image.Image:
    """A small white-on-transparent glyph (as an "L" mask) for music, radio, podcast, audiobook."""
    ss = 4  # drawn big, then scaled down for smooth edges
    s = size * ss
    mask = Image.new("L", (s, s), 0)
    d = ImageDraw.Draw(mask)

    def p(*xy: float) -> list[float]:
        return [v * s for v in xy]

    lw = max(1, int(s * 0.09))
    if kind == "radio":
        d.line(p(0.22, 0.34, 0.72, 0.08), fill=255, width=lw)  # antenna
        d.rounded_rectangle(p(0.06, 0.32, 0.94, 0.9), radius=s * 0.1, fill=255)
        d.ellipse(p(0.17, 0.45, 0.47, 0.75), fill=0)  # speaker
        d.ellipse(p(0.25, 0.53, 0.39, 0.67), fill=255)
        for y in (0.47, 0.6, 0.73):  # dial
            d.line(p(0.58, y, 0.84, y), fill=0, width=max(1, lw // 2))
    elif kind == "podcast":
        d.rounded_rectangle(p(0.36, 0.04, 0.64, 0.56), radius=s * 0.14, fill=255)  # capsule
        d.arc(p(0.2, 0.2, 0.8, 0.72), start=0, end=180, fill=255, width=lw)
        d.line(p(0.5, 0.72, 0.5, 0.88), fill=255, width=lw)
        d.line(p(0.3, 0.92, 0.7, 0.92), fill=255, width=lw)
    elif kind == "audiobook":
        d.polygon(p(0.04, 0.2, 0.47, 0.28, 0.47, 0.9, 0.04, 0.82), fill=255)  # open book
        d.polygon(p(0.96, 0.2, 0.53, 0.28, 0.53, 0.9, 0.96, 0.82), fill=255)
    else:  # music: two beamed eighth notes
        d.ellipse(p(0.08, 0.66, 0.38, 0.9), fill=255)
        d.ellipse(p(0.6, 0.58, 0.9, 0.82), fill=255)
        d.line(p(0.34, 0.78, 0.34, 0.2), fill=255, width=lw)
        d.line(p(0.86, 0.7, 0.86, 0.12), fill=255, width=lw)
        d.polygon(p(0.34 - 0.045, 0.2, 0.86 + 0.045, 0.1, 0.86 + 0.045, 0.27, 0.34 - 0.045, 0.37),
                  fill=255)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


@functools.cache
def stat_icon(kind: str, size: int) -> Image.Image:
    """A small white-on-transparent glyph (as an "L" mask) for the system stats: cpu (chip),
    ram (memory module), temp (thermometer), wifi."""
    ss = 4  # drawn big, then scaled down for smooth edges
    s = size * ss
    mask = Image.new("L", (s, s), 0)
    d = ImageDraw.Draw(mask)

    def p(*xy: float) -> list[float]:
        return [v * s for v in xy]

    lw = max(1, int(s * 0.09))
    if kind == "cpu":
        d.rounded_rectangle(p(0.2, 0.2, 0.8, 0.8), radius=s * 0.08, outline=255, width=lw)
        d.rectangle(p(0.38, 0.38, 0.62, 0.62), fill=255)
        for t in (0.34, 0.5, 0.66):  # pins on every side
            d.line(p(t, 0.04, t, 0.2), fill=255, width=lw)
            d.line(p(t, 0.8, t, 0.96), fill=255, width=lw)
            d.line(p(0.04, t, 0.2, t), fill=255, width=lw)
            d.line(p(0.8, t, 0.96, t), fill=255, width=lw)
    elif kind == "ram":
        d.rounded_rectangle(p(0.04, 0.24, 0.96, 0.7), radius=s * 0.06, outline=255, width=lw)
        for x in (0.16, 0.4, 0.64):  # memory chips
            d.rectangle(p(x, 0.36, x + 0.2, 0.58), fill=255)
        for x in (0.14, 0.3, 0.46, 0.62, 0.78):  # contacts
            d.line(p(x + 0.04, 0.7, x + 0.04, 0.86), fill=255, width=lw)
    elif kind == "temp":
        d.rounded_rectangle(p(0.38, 0.04, 0.62, 0.68), radius=s * 0.12, outline=255, width=lw)
        d.ellipse(p(0.26, 0.6, 0.74, 0.96), fill=255)  # bulb
        d.line(p(0.5, 0.3, 0.5, 0.7), fill=255, width=lw)  # mercury
        for y in (0.2, 0.34, 0.48):  # scale
            d.line(p(0.68, y, 0.82, y), fill=255, width=max(1, lw // 2))
    else:  # wifi: a dot and three arcs
        d.ellipse(p(0.41, 0.74, 0.59, 0.92), fill=255)
        for r in (0.24, 0.42, 0.6):
            d.arc(p(0.5 - r, 0.83 - r, 0.5 + r, 0.83 + r), start=225, end=315, fill=255,
                  width=lw)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


QR_DARK = (17, 17, 22)
QR_CARD = (255, 255, 255)


@functools.cache
def qr_modules(url: str) -> Image.Image:
    """The QR code of `url`, one pixel per module ("L": 0 = dark), without the quiet zone."""
    import segno

    rows = segno.make(url, error="m", micro=False).matrix
    img = Image.new("L", (len(rows[0]), len(rows)))
    img.putdata([0 if v else 255 for row in rows for v in row])
    return img


def fit_font(fonts: Fonts, weight: str, size: float, sample: str, max_w: float
             ) -> ImageFont.FreeTypeFont:
    """The font at `size`, or smaller so that `sample` fits in `max_w`."""
    font = fonts.get(weight, size)
    width = font.getlength(sample)
    if width > max_w > 0:
        font = fonts.get(weight, size * max_w / width)
    return font


def fmt_time(ms: int) -> str:
    s = max(0, int(ms // 1000))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def bottom_gradient(size: tuple[int, int], frac: float, max_alpha: int) -> Image.Image:
    w, h = size
    gh = max(2, int(h * frac))
    ramp = Image.linear_gradient("L").resize((1, gh)).point(lambda v: int((v / 255) ** 1.6 * max_alpha))
    mask = Image.new("L", size, 0)
    mask.paste(ramp.resize((w, gh)), (0, h - gh))
    return mask


# -------------------------------------------------------------------------------------- scenes


@dataclass
class Scene:
    key: Hashable
    base: Image.Image
    dyn_box: Box | None = None
    # (region image to draw into, monotonic now) -> None
    draw_dynamic: Callable[[Image.Image, float], None] | None = None
    # monotonic now -> key; the dynamic region is redrawn when it changes
    dynamic_key: Callable[[float], Hashable] | None = None

    def frame(self, now: float) -> Image.Image:
        img = self.base.copy()
        if self.dyn_box and self.draw_dynamic:
            region = img.crop(self.dyn_box)
            self.draw_dynamic(region, now)
            img.paste(region, self.dyn_box[:2])
        return img

    def dynamic_region(self, now: float) -> tuple[Image.Image, Box] | None:
        if not (self.dyn_box and self.draw_dynamic):
            return None
        region = self.base.crop(self.dyn_box)
        self.draw_dynamic(region, now)
        return region, self.dyn_box


class Renderer:
    def __init__(self, cfg: FrameConfig, size: tuple[int, int]) -> None:
        self.cfg = cfg
        self.size = size
        self.fonts = Fonts(cfg.style)

    @property
    def portrait(self) -> bool:
        return self.size[1] > self.size[0]

    # ---------------------------------------------------------------- now playing

    def artwork_request_size(self) -> int:
        if self.cfg.now_playing.artwork_size:
            return self.cfg.now_playing.artwork_size
        w, h = self.size
        return int(min(w * 0.9, h * 0.55) if self.portrait else min(h * 0.84, w * 0.46))

    def now_playing(self, track: Track, art: Image.Image | None, art_serial: int,
                    paused_fn: Callable[[], bool],
                    live_track: Callable[[], Track | None] | None = None,
                    connected: bool | None = None, cards: tuple[QrCard, ...] = ()) -> Scene:
        """`live_track` returns the latest metadata of the same song (seek / pause updates).
        `connected`: draw the Music Assistant status badge (None = don't).
        `cards`: QR codes (WiFi, Party) in the centre-right (cover and text move over)."""
        W, H = self.size
        np_cfg = self.cfg.now_playing
        m = int(min(W, H) * 0.085)
        # With QR codes: landscape has cover, text, codes side by side; portrait has the cover
        # left of the codes, the text under both.
        squeeze = bool(cards)
        text_top = 0  # portrait: the text goes under this

        if self.portrait:
            if cards:
                px0, py0, _, py1 = self.qr_box(cards)
                art_size = int(min(px0 - m * 1.5, H * 0.55))
                art_box = (m, (py0 + py1 - art_size) // 2)
                text_top = max(py1, art_box[1] + art_size)
            else:
                art_size = int(min(W - 2 * m, H * 0.55))
                art_box = ((W - art_size) // 2, int(m * 1.4))
                text_top = art_box[1] + art_size
            text_x, text_w, align = m, W - 2 * m, "center"
        else:
            art_size = int(min(H - 2 * m, W * (0.27 if squeeze else 0.46)))
            art_box = (int(m * 1.1), (H - art_size) // 2)
            text_x = art_box[0] + art_size + int(m * 0.95)
            right = self.qr_box(cards)[0] - int(m * 0.6) if squeeze else W - m
            text_w, align = right - text_x, "left"

        seed = f"{track.album or ''}{track.title or ''}"
        cover = (ImageOps.fit(art.convert("RGB"), (art_size, art_size), Image.Resampling.LANCZOS)
                 if art is not None else placeholder_art(art_size, seed))
        accent = accent_color(cover) if art is not None else (236, 236, 236)

        base = blurred_fill(cover, (W, H), self.cfg.style.background_brightness)
        radius = max(4, art_size // 36)
        ax, ay = art_box
        drop_shadow(base, (ax, ay, ax + art_size, ay + art_size), radius,
                    blur=max(4, art_size // 22), opacity=0.6, offset=(0, art_size // 50))
        base.paste(cover, art_box, rounded_mask(cover.size, radius))

        # ---- text block
        k = min(H, W * 0.75) if not self.portrait else min(W * 1.05, H * 0.62)
        if squeeze:
            k *= 0.85
        f_title = self.fonts.get("bold", k * 0.074)
        f_artist = self.fonts.get("medium", k * 0.05)
        f_album = self.fonts.get("regular", k * 0.038)
        f_time = self.fonts.get("medium", k * 0.03)

        title = track.title or "Unknown title"
        artist = track.artist or track.album_artist or ""
        album = track.album if np_cfg.show_album else ""
        if album and track.year:
            album = f"{album}  ·  {track.year}"

        title_lines = wrap(title, f_title, text_w, 2)
        lines: list[tuple[str, ImageFont.FreeTypeFont, float, float]] = []  # text, font, alpha, gap
        for i, line in enumerate(title_lines):
            lines.append((line, f_title, 1.0, k * 0.012 if i else 0))
        if artist:
            lines.append((ellipsize(artist, f_artist, text_w), f_artist, 0.88, k * 0.03))
        if album:
            lines.append((ellipsize(album, f_album, text_w), f_album, 0.58, k * 0.022))

        show_bar = np_cfg.show_progress and bool(track.duration_ms)
        bar_h = max(3, int(k * 0.009))
        bar_gap = k * 0.075
        time_gap = k * 0.022
        time_h = f_time.getbbox("0:00")[3]

        def line_h(font: ImageFont.FreeTypeFont) -> int:
            asc, desc = font.getmetrics()
            return asc + int(desc * 0.4)

        block_h = sum(line_h(f) + gap for _, f, _, gap in lines)
        dyn_h = bar_gap + bar_h + time_gap + time_h  # also used for the pause badge
        total_h = block_h + dyn_h

        if self.portrait:
            top = text_top + (H - text_top - total_h) / 2
        else:
            top = (H - total_h) / 2

        y = top
        for text, font, alpha, gap in lines:
            y += gap
            if align == "center":
                draw_text(base, (W / 2, y), text, font, alpha=alpha, anchor="ma")
            else:
                draw_text(base, (text_x, y), text, font, alpha=alpha)
            y += line_h(font)

        bar_y = int(y + bar_gap)
        dyn_box = (max(0, text_x - 2), int(bar_y - bar_h * 2), min(W, text_x + text_w + 2),
                   int(bar_y + bar_h + time_gap + time_h * 1.6))

        def current() -> Track:
            t = live_track() if live_track else None
            return t if t is not None and t.content_key() == track.content_key() else track

        def position(now: float) -> int:
            return current().position_ms(now) or 0

        def dynamic_key(now: float) -> Hashable:
            return (position(now) // 1000 if show_bar else 0, paused_fn())

        def draw_dynamic(region: Image.Image, now: float) -> None:
            ox, oy = dyn_box[0], dyn_box[1]
            d = ImageDraw.Draw(region, "RGBA")
            by = bar_y - oy
            x0, x1 = text_x - ox, text_x - ox + text_w
            ty = by + bar_h + time_gap
            paused = paused_fn()
            if show_bar:
                pos = position(now)
                dur = current().duration_ms or track.duration_ms or 1
                frac = max(0.0, min(1.0, pos / dur))
                d.rounded_rectangle((x0, by, x1, by + bar_h), radius=bar_h // 2,
                                    fill=(255, 255, 255, 60))
                xf = x0 + int((x1 - x0) * frac)
                if xf > x0 + bar_h:
                    d.rounded_rectangle((x0, by, xf, by + bar_h), radius=bar_h // 2,
                                        fill=(*accent, 255))
                draw_text(region, (x0, ty), fmt_time(pos), f_time, alpha=0.62)
                draw_text(region, (x1, ty), "-" + fmt_time(dur - pos + 999), f_time, alpha=0.62,
                          anchor="ra")
            if paused:
                # Small pause badge, centred under the bar.
                cx = (x0 + x1) // 2
                ih = int(time_h * 1.05)
                bw = max(2, ih // 3)
                top_y = ty + (time_h - ih) // 2 + 1
                label = "Paused"
                lw = f_time.getlength(label)
                start = cx - (ih + lw + ih * 0.5) / 2
                for dx in (0, bw * 1.7):
                    d.rounded_rectangle((start + dx, top_y, start + dx + bw, top_y + ih),
                                        radius=max(1, bw // 3), fill=(255, 255, 255, 200))
                draw_text(region, (start + ih + ih * 0.5, ty), label, f_time, alpha=0.8)

        show_status = self.cfg.photos.show_status and connected is not None
        if show_status:
            self._paste_badge(base, bool(connected))
        if cards:
            self.draw_qr_cards(base, cards)

        key = ("np", track.content_key(), art_serial, connected if show_status else None,
               self.size, cards)
        return Scene(key, base, dyn_box, draw_dynamic, dynamic_key)

    # ---------------------------------------------------------------------- photo

    def photo(self, photo: Photo, connected: bool | None = None,
              cards: tuple[QrCard, ...] = ()) -> Scene:
        """`connected`: draw the Music Assistant status badge (None = don't).
        `cards`: QR codes (WiFi, Party) in the centre-right."""
        W, H = self.size
        pc = self.cfg.photos
        key = ("photo", photo.serial, connected if pc.show_status else None, self.size, cards)
        img = photo.image.convert("RGB")
        ratio_img, ratio_scr = img.width / img.height, W / H
        if pc.fit == "cover" or abs(ratio_img - ratio_scr) / ratio_scr < 0.1:
            base = ImageOps.fit(img, (W, H), Image.Resampling.LANCZOS)
        else:
            base = blurred_fill(img, (W, H), 0.45, saturation=1.1)
            fitted = ImageOps.contain(img, (W, H), Image.Resampling.LANCZOS)
            pos = ((W - fitted.width) // 2, (H - fitted.height) // 2)
            drop_shadow(base, (*pos, pos[0] + fitted.width, pos[1] + fitted.height), 0,
                        blur=max(4, min(W, H) // 60), opacity=0.5)
            base.paste(fitted, pos)

        has_overlay = pc.show_clock or pc.show_date or pc.show_info
        if has_overlay:
            base.paste((0, 0, 0), (0, 0), bottom_gradient((W, H), 0.32, 150))

        k = min(W, H)
        m = int(k * 0.06)
        if pc.show_info and (photo.place or photo.taken_at):
            f_place = self.fonts.get("medium", k * 0.036)
            f_when = self.fonts.get("regular", k * 0.03)
            y = H - m
            if photo.taken_at:
                when = time.strftime("%-d %B %Y", time.localtime(photo.taken_at))
                draw_text(base, (W - m, y), when, f_when, alpha=0.75, anchor="rd", shadow=0.6)
                y -= int(f_when.size * 1.45)
            if photo.place:
                place = ellipsize(photo.place, f_place, W * 0.45)
                draw_text(base, (W - m, y), place, f_place, alpha=0.95, anchor="rd", shadow=0.6)

        if pc.show_status and connected is not None:
            self._paste_badge(base, connected)
        if cards:
            self.draw_qr_cards(base, cards)

        if not (pc.show_clock or pc.show_date):
            return Scene(key, base)

        f_clock = self.fonts.get("light" if k >= 600 else "regular", k * 0.17)
        f_date = self.fonts.get("medium", k * 0.04)
        box = (0, int(H * 0.55), int(W * 0.55), H)
        return Scene(key, base, box,
                     self._clock_drawer(box, f_clock, f_date, m, "left"), _minute_key)

    def _paste_badge(self, base: Image.Image, connected: bool) -> None:
        bx, by, bx1, _ = self.badge_box()
        badge = status_badge(bx1 - bx, connected)
        base.paste(badge, (bx, by), badge)

    def badge_box(self) -> Box:
        """Where the Music Assistant badge sits on the photo and cover screens (top-right)."""
        W, H = self.size
        k = min(W, H)
        m = int(k * 0.06)
        bs = max(20, int(k * 0.055))
        x, y = W - m // 2 - bs, m // 2
        return (x, y, x + bs, y + bs)

    def popup_box(self) -> Box:
        """The area of the 'now playing' popup: left of the badge, never in the left half
        (that's where the stats overlay goes)."""
        W, H = self.size
        bx, by, bx1, by1 = self.badge_box()
        x1 = bx - max(4, (bx1 - bx) // 4)
        x0 = max(W // 2, x1 - int(min(W, H) * 0.4))
        return (x0, by, x1, by1)

    # ---------------------------------------------------------------------- top-left corner

    def _corner_metrics(self) -> tuple[int, int, int]:
        """(margin, row height, gap): rows line up with the badge in the top-right corner."""
        bx, by, bx1, _ = self.badge_box()
        h = bx1 - bx
        return by, h, max(4, h // 4)

    def _console_fonts(self) -> tuple[ImageFont.FreeTypeFont, ImageFont.FreeTypeFont, int, int]:
        """(title font, line font, line height, padding) of the live update view."""
        k = min(self.size)
        mono = self.fonts.get("mono", max(10, k * 0.019))
        title = self.fonts.get("semibold", max(11, k * 0.022))
        return title, mono, int(mono.size * 1.4), max(6, int(k * 0.014))

    def corner_box(self) -> Box:
        """The top-left corner: system stats, an updates line and the live update view, under
        each other. The left half only (the popups are in the right half)."""
        W, H = self.size
        m, h, gap = self._corner_metrics()
        title, _, line_h, pad = self._console_fonts()
        console_h = 2 * pad + int(title.size * 1.6) + CONSOLE_MAX_LINES * line_h
        rows = 2 + SYNC_ROWS  # stats, Sendspin sync numbers, updates line
        return (0, 0, W // 2, min(H, m + rows * (h + gap) + console_h + 2))

    def draw_corner(self, region: Image.Image, stats: tuple[tuple[str, str], ...] | None,
                    rows: list[str], console: tuple[str, str, tuple[str, ...]] | None) -> None:
        """Draw into `region` (the screen under `corner_box()`): `stats` ((icon, value) pairs,
        see `stat_icon`) and each of `rows` as a dark pill (like the 'now playing' popup), then
        `console` (state, title, lines) as a dark box with the output of a running update,
        console-style."""
        m, h, gap = self._corner_metrics()
        max_w = region.width - m - gap
        font = self.fonts.get("medium", h * 0.44)
        pad = int(h * 0.45)
        y = m
        if stats:
            icon_s = int(h * 0.48)
            icon_gap = max(2, int(h * 0.14))  # icon -> its value
            item_gap = int(h * 0.42)  # value -> next icon
            widths = [icon_s + icon_gap + math.ceil(font.getlength(v)) for _, v in stats]
            # Leave items out from the end rather than cut a number in half.
            while len(widths) > 1 and 2 * pad + sum(widths) + item_gap * (len(widths) - 1) > max_w:
                widths.pop()
            w = min(max_w, 2 * pad + sum(widths) + item_gap * (len(widths) - 1))
            shape = rounded_mask((w, h), h // 2).point(lambda v: v * PILL_ALPHA // 255)
            region.paste((0, 0, 0), (m, y), shape)
            x = m + pad
            for (kind, value), iw in zip(stats, widths, strict=False):
                icon = stat_icon(kind, icon_s).point(lambda v: int(v * 0.92))
                region.paste(WHITE, (x, y + (h - icon_s) // 2), icon)
                draw_text(region, (x + icon_s + icon_gap, y + h / 2), value, font, alpha=0.92,
                          anchor="lm")
                x += iw + item_gap
            y += h + gap
        for text in rows:
            text = ellipsize(text, font, max_w - 2 * pad)
            w = min(max_w, math.ceil(font.getlength(text)) + 2 * pad)
            shape = rounded_mask((w, h), h // 2).point(lambda v: v * PILL_ALPHA // 255)
            region.paste((0, 0, 0), (m, y), shape)
            draw_text(region, (m + pad, y + h / 2), text, font, alpha=0.92, anchor="lm")
            y += h + gap
        if console is None:
            return
        state, title, lines = console
        lines = lines[-CONSOLE_MAX_LINES:]
        f_title, f_mono, line_h, cpad = self._console_fonts()
        title_h = int(f_title.size * 1.6)
        box_h = min(2 * cpad + title_h + len(lines) * line_h, region.height - y)
        shape = rounded_mask((max_w, box_h), max(4, h // 4)).point(
            lambda v: v * CONSOLE_ALPHA // 255)
        region.paste((0, 0, 0), (m, y), shape)
        color = {"done": STATUS_OK, "failed": STATUS_ERROR}.get(state, WHITE)
        inner = max_w - 2 * cpad
        draw_text(region, (m + cpad, y + cpad + title_h / 2), ellipsize(title, f_title, inner),
                  f_title, color=color, alpha=0.95, anchor="lm")
        ty = y + cpad + title_h
        for line in lines:
            draw_text(region, (m + cpad, ty + line_h / 2), ellipsize(line, f_mono, inner),
                      f_mono, alpha=0.8, anchor="lm")
            ty += line_h

    def now_playing_popup(self, bg: Image.Image, text: str, paused: bool, kind: str | None,
                          start: float, fps: float) -> NowPlayingPopup:
        """`bg`: the screen under `popup_box()`. `kind`: icon to show (see `media_icon`), or
        None. `start`: monotonic time the text first showed."""
        font = self.fonts.get("medium", bg.height * 0.44)
        return NowPlayingPopup(bg, text, paused, kind, start, font, min(self.size) * 0.05, fps)

    # ---------------------------------------------------------------------- clock

    def clock(self, connected: bool, server_name: str | None,
              cards: tuple[QrCard, ...] = ()) -> Scene:
        """`cards`: QR codes (WiFi, Party) in the centre-right (the clock moves left)."""
        W, H = self.size
        base = Image.new("RGB", (W, H), (9, 9, 12))
        base.paste((22, 22, 30), (0, 0), Image.radial_gradient("L").resize((W, H))
                   .point(lambda v: 255 - min(255, v * 1.3)))
        k = min(W, H)
        # The clock is centred in what the QR codes leave free.
        right = self.qr_box(cards)[0] if cards else W
        status = f"Connected to {server_name}" if connected and server_name else (
            "Connected" if connected else "Waiting for Music Assistant…")
        f_status = self.fonts.get("regular", k * 0.03)
        draw_text(base, (right / 2, H - k * 0.07), ellipsize(status, f_status, right * 0.9),
                  f_status, alpha=0.35, anchor="md")
        weight = "light" if k >= 600 else "regular"
        f_clock = fit_font(self.fonts, weight, k * 0.3, "88:88", right * 0.85)
        f_date = fit_font(self.fonts, "medium", k * 0.05, "Wednesday 30 September", right * 0.85)
        box = (0, int(H * 0.2), right, int(H * 0.8))
        if cards:
            self.draw_qr_cards(base, cards)
        return Scene(("clock", connected, server_name, self.size, cards), base, box,
                     self._clock_drawer(box, f_clock, f_date, 0, "center"), _minute_key)

    # ---------------------------------------------------------------------- QR code cards

    def _qr_base_side(self) -> int:
        """The side of the QR code on a card on its own."""
        W, H = self.size
        return int(min(H * 0.46, W * (0.38 if self.portrait else 0.3)))

    def _card_layout(self, card: QrCard, side: int) -> tuple[int, ImageFont.FreeTypeFont,
                                                             list[str], ImageFont.FreeTypeFont,
                                                             list[str], int]:
        """(padding, title font, title lines, text font, text lines, card height) of `card`
        with a code of `side` pixels."""
        pad = max(8, int(side * 0.08))
        f_title = self.fonts.get("semibold", max(11, side * 0.085))
        f_text = self.fonts.get("medium", max(10, side * 0.062))
        if card.data:
            title = [ellipsize(card.title, f_title, side)] if card.title else []
            text = wrap(card.text, f_text, side, 2) if card.text else []
            body = side
        else:  # no code: say why, in a dark card of the same width
            title = [ellipsize(card.title or "QR code", f_title, side)]
            text = wrap(card.text or "Not available", f_text, side, 3)
            body = 0
        title_h = int(f_title.size * 1.5) * len(title)
        text_h = int(f_text.size * 1.4) * len(text)
        gap = int(pad * 0.6)
        height = (pad + title_h + (gap if title and body else 0) + body
                  + (gap if text and body else 0) + text_h + pad)
        return pad, f_title, title, f_text, text, height

    def _qr_gap(self, side: int) -> int:
        return max(6, int(side * 0.1))  # between two cards

    def _qr_column(self, cards: tuple[QrCard, ...]) -> tuple[int, list[Box]]:
        """(code side, card boxes) of `cards`, stacked top to bottom, right-aligned with the
        badge and centred vertically as a group. Several cards share the height one card of
        the tallest kind would take, so the rest of the screen keeps its place."""
        W, H = self.size
        side = self._qr_base_side()

        def heights(s: int) -> list[int]:
            return [self._card_layout(c, s)[-1] for c in cards]

        if len(cards) > 1:
            # Room: a card on its own with a code, a title and two lines of text.
            pad, f_title, _, f_text, _, _ = self._card_layout(QrCard(None), side)
            room = (2 * pad + int(f_title.size * 1.5) + side + 2 * int(pad * 0.6)
                    + 2 * int(f_text.size * 1.4))
            # Shrink the codes until the stack fits (fonts have a minimum size, hence a loop).
            while side > 8 and sum(heights(side)) + self._qr_gap(side) * (len(cards) - 1) > room:
                side = int(side * 0.95)
        hs = heights(side)
        gap = self._qr_gap(side)
        pad = self._card_layout(cards[0], side)[0]
        x1 = self.badge_box()[2]
        x0 = x1 - side - 2 * pad
        y = (H - sum(hs) - gap * (len(cards) - 1)) // 2
        boxes = []
        for h in hs:
            boxes.append((x0, y, x1, y + h))
            y += h + gap
        return side, boxes

    def qr_box(self, cards: tuple[QrCard, ...]) -> Box:
        """The area of all the QR code cards (see `_qr_column`)."""
        _, boxes = self._qr_column(cards)
        return (boxes[0][0], boxes[0][1], boxes[-1][2], boxes[-1][3])

    def draw_qr_cards(self, base: Image.Image, cards: tuple[QrCard, ...]) -> None:
        side, boxes = self._qr_column(cards)
        for card, box in zip(cards, boxes, strict=True):
            self.draw_qr_card(base, card, side, box)

    def draw_qr_card(self, base: Image.Image, card: QrCard, side: int, box: Box) -> None:
        """The QR code on a white card (dark modules on white, with a wide quiet zone, so phones
        read it from across the room), the title above and the text under it. Without a code:
        a dark card that says why."""
        pad, f_title, title, f_text, text, height = self._card_layout(card, side)
        x0, y0, x1, y1 = box
        w = x1 - x0
        radius = max(6, pad)
        shape = rounded_mask((w, height), radius)
        if card.data:
            drop_shadow(base, (x0, y0, x1, y1), radius, blur=max(4, pad), opacity=0.55,
                        offset=(0, max(1, pad // 4)))
            base.paste(QR_CARD, (x0, y0), shape)
            color, alpha = QR_DARK, 1.0
        else:
            base.paste((0, 0, 0), (x0, y0), shape.point(lambda v: v * CONSOLE_ALPHA // 255))
            color, alpha = WHITE, 0.9
        cx = x0 + w / 2
        y = y0 + pad
        for line in title:
            draw_text(base, (cx, y), line, f_title, color=color, alpha=alpha, anchor="ma")
            y += int(f_title.size * 1.5)
        if card.data:
            if title:
                y += int(pad * 0.6)
            modules = qr_modules(card.data)
            # Whole pixels per module (crisp edges), with the 4-module quiet zone QR readers
            # want inside the white card.
            n = modules.width
            scale = max(1, min(side // n, (side + 2 * pad) // (n + 8)))
            qr = modules.resize((modules.width * scale, modules.height * scale),
                                Image.Resampling.NEAREST)
            qx, qy = x0 + pad + (side - qr.width) // 2, y + (side - qr.height) // 2
            base.paste(QR_DARK, (qx, qy), qr.point(lambda v: 255 - v))
            y += side
            if text:
                y += int(pad * 0.6)
        for line in text:
            draw_text(base, (cx, y), line, f_text, color=color,
                      alpha=0.8 if card.data else 0.75, anchor="ma")
            y += int(f_text.size * 1.4)

    def pairing(self, code: str) -> Scene:
        """Full-screen pairing code, for "Reconfigure device" in Music Assistant."""
        W, H = self.size
        base = Image.new("RGB", (W, H), (9, 9, 12))
        k = min(W, H)
        bs = int(k * 0.14)
        badge = status_badge(bs, True)
        base.paste(badge, ((W - bs) // 2, int(H * 0.16)), badge)
        draw_text(base, (W / 2, H * 0.42), "Pairing with Music Assistant",
                  self.fonts.get("medium", k * 0.05), alpha=0.85, anchor="mm")
        draw_text(base, (W / 2, H * 0.6), code, self.fonts.get("bold", k * 0.16), anchor="mm")
        draw_text(base, (W / 2, H * 0.78), "Enter this code in Music Assistant",
                  self.fonts.get("regular", k * 0.035), alpha=0.55, anchor="mm")
        return Scene(("pairing", code, self.size), base)

    def blank(self) -> Scene:
        return Scene(("blank", self.size), Image.new("RGB", self.size, (0, 0, 0)))

    def _clock_drawer(self, box: Box, f_clock: ImageFont.FreeTypeFont,
                      f_date: ImageFont.FreeTypeFont, margin: int, align: str):
        style = self.cfg.style
        show_clock = self.cfg.photos.show_clock if align == "left" else True
        show_date = self.cfg.photos.show_date if align == "left" else True

        def draw(region: Image.Image, now: float) -> None:
            lt = time.localtime()
            clock = time.strftime(style.clock_format, lt).lstrip("0") if "%I" in style.clock_format \
                else time.strftime(style.clock_format, lt)
            date = time.strftime(style.date_format, lt)
            rw, rh = region.size
            date_h = int(f_date.size * 1.5) if show_date else 0
            if align == "left":
                x, anchor_c, anchor_d = margin, "ls", "ls"
                y_date = rh - margin
                y_clock = y_date - date_h - int(f_clock.size * 0.04)
            else:
                x, anchor_c, anchor_d = rw / 2, "ms", "ms"
                y_clock = rh / 2 + f_clock.size * 0.32
                y_date = y_clock + date_h + f_date.size * 0.4
            if show_clock:
                draw_text(region, (x, y_clock), clock, f_clock, alpha=0.96, anchor=anchor_c,
                          shadow=0.55 if align == "left" else 0)
            if show_date:
                draw_text(region, (x, y_date if align != "left" or show_clock else rh - margin),
                          date, f_date, alpha=0.8, anchor=anchor_d,
                          shadow=0.55 if align == "left" else 0)

        return draw


def _minute_key(now: float) -> Hashable:
    return time.strftime("%Y%m%d%H%M")


class NowPlayingPopup:
    """A small dark pill with an icon and one line of text, right-aligned in its box.

    Text that doesn't fit scrolls to the left in a loop (with a short rest at the start of
    each loop), fading out at both edges. Everything is pre-rendered, so a scroll step is a
    crop and a paste. Paused: dimmed and not scrolling.
    """

    REST_S = 2.5  # rest at the start of each loop, so the beginning can be read

    def __init__(self, bg: Image.Image, text: str, paused: bool, kind: str | None, start: float,
                 font: ImageFont.FreeTypeFont, speed: float, fps: float) -> None:
        self.content = (text, paused, kind)
        self.start = start
        self.speed = max(1.0, speed)  # pixels per second
        self.fps = max(1.0, fps)
        w, h = bg.size
        pad = int(h * 0.45)
        self.fade = fade = max(2, int(h * 0.22))
        icon_s = int(h * 0.48)
        icon_lead = int(h * 0.36)  # left of the icon (the pill's rounded end)
        # The text starts here (from the pill's left edge); the gap after the icon is wider
        # than the fade, so scrolling text fades out before it reaches the icon.
        self.lead = lead = icon_lead + icon_s + fade + max(2, int(h * 0.16)) if kind else pad
        text_w = math.ceil(font.getlength(text))
        inner = w - lead - pad
        self.scrolls = text_w > inner
        alpha = 0.55 if paused else 0.92

        pill_w = w if self.scrolls else min(w, lead + text_w + pad)
        px = w - pill_w
        self.pill = bg.copy()
        shape = rounded_mask((pill_w, h), h // 2).point(lambda v: v * PILL_ALPHA // 255)
        self.pill.paste((0, 0, 0), (px, 0), shape)
        if kind:
            icon = media_icon(kind, icon_s).point(lambda v: int(v * alpha))
            self.pill.paste(WHITE, (px + icon_lead, (h - icon_s) // 2), icon)

        if not self.scrolls:
            draw_text(self.pill, (px + lead, h / 2), text, font, alpha=alpha, anchor="lm")
            return
        # Two copies of the text, one loop apart: any window of one loop is a seamless crop.
        self.period = text_w + int(font.size * 2.5)
        self.strip = Image.new("L", (fade + 2 * self.period, h), 0)
        d = ImageDraw.Draw(self.strip)
        for i in range(2):
            d.text((fade + i * self.period, h / 2), text, font=font, fill=int(255 * alpha),
                   anchor="lm")
        # The text window reaches `fade` pixels into the padding on both sides and fades there.
        self.win_w = inner + 2 * fade
        ramp = Image.linear_gradient("L").rotate(90, expand=True).resize((fade, h))  # 0 -> 255
        self.edges = Image.new("L", (self.win_w, h), 255)
        self.edges.paste(ramp, (0, 0))
        self.edges.paste(ramp.transpose(Image.Transpose.FLIP_LEFT_RIGHT), (self.win_w - fade, 0))

    def _cycle(self) -> float:
        return self.REST_S + self.period / self.speed

    def offset(self, now: float) -> int:
        if not self.scrolls or self.content[1]:
            return 0
        t = (now - self.start) % self._cycle()
        return int(max(0.0, t - self.REST_S) * self.speed)

    def key(self, now: float) -> Hashable:
        """Changes when the popup looks different."""
        return self.offset(now)

    def next_change(self, now: float) -> float:
        """Seconds until the popup should be redrawn."""
        if not self.scrolls or self.content[1]:
            return 3600.0
        t = (now - self.start) % self._cycle()
        if t < self.REST_S:
            return self.REST_S - t
        return max(1 / self.fps, 1 / self.speed)

    def draw(self, now: float) -> Image.Image:
        img = self.pill.copy()
        if self.scrolls:
            off = self.offset(now)
            mask = self.strip.crop((off, 0, off + self.win_w, img.height))
            img.paste(WHITE, (self.lead - self.fade, 0), ImageChops.multiply(mask, self.edges))
        return img
