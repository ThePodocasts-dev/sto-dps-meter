"""Chrome rendering shared by the desktop float and exported fight cards."""
from __future__ import annotations

import math
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

import meter
from chrome_data import PET_COLORS, clamp, theme_of

BASE_W = 400


def rgb(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def mix(a: str, b: str, t: float) -> str:
    x, y = rgb(a), rgb(b)
    return "#" + "".join(f"{round(x[i] + (y[i] - x[i]) * t):02x}" for i in range(3))


@lru_cache(maxsize=256)
def font(size: int, bold: bool = False, display: bool = False) -> ImageFont.FreeTypeFont:
    root = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    names = []
    if display:
        names.append("bahnschrift.ttf")
    names += ["segoeuib.ttf" if bold else "segoeui.ttf", "arialbd.ttf" if bold else "arial.ttf"]
    for name in names:
        try:
            f = ImageFont.truetype(str(root / name), max(6, size))
            if name == "bahnschrift.ttf":
                try:
                    f.set_variation_by_name("Bold" if bold else "SemiBold")
                except (OSError, ValueError):
                    pass
            return f
        except OSError:
            continue
    return ImageFont.load_default(size=max(6, size))  # type: ignore[return-value]


def gradient(size: tuple[int, int], stops: list[tuple[float, str]], horizontal: bool = False) -> Image.Image:
    w, h = max(1, size[0]), max(1, size[1])
    n = w if horizontal else h
    line = Image.new("RGB", (n, 1) if horizontal else (1, n))
    pixels = []
    for i in range(n):
        t = i / max(1, n - 1)
        c = stops[-1][1]
        for j in range(len(stops) - 1):
            a, b = stops[j], stops[j + 1]
            if a[0] <= t <= b[0]:
                c = mix(a[1], b[1], (t - a[0]) / max(0.0001, b[0] - a[0]))
                break
        pixels.append(rgb(c))
    line.putdata(pixels)
    return line.resize((w, h))


METAL = [(0, "#f4f7fb"), (0.18, "#8d99aa"), (0.38, "#3d4859"), (0.52, "#dce3ec"),
         (0.68, "#697586"), (0.86, "#303a49"), (1, "#c5ceda")]


def source_color(row: dict[str, Any], theme: dict[str, Any]) -> str:
    name = str(row.get("name") or "")
    if row.get("color"):
        return str(row["color"])
    group = meter.compiled_source_name(name)
    if group == meter.YOUR_SHIP:
        return theme["accent"]
    return PET_COLORS[sum(ord(c) for c in group) % len(PET_COLORS)]


class Painter:
    def __init__(self, width: float, height: float, scale: float):
        self.w = width
        self.h = height
        self.s = scale
        self.im = Image.new("RGB", (max(1, round(width * scale)), max(1, round(height * scale))), "#080b11")
        self.d = ImageDraw.Draw(self.im, "RGBA")
        self.hits: list[tuple[float, float, float, float, str]] = []

    def p(self, values):
        return tuple(round(v * self.s) for v in values)

    def rect(self, box, fill=None, outline=None, width=1, radius=0):
        b = self.p(box)
        if b[2] < b[0] or b[3] < b[1]:
            return
        if radius:
            self.d.rounded_rectangle(b, radius=round(radius * self.s), fill=fill, outline=outline,
                                     width=max(1, round(width * self.s)))
        else:
            self.d.rectangle(b, fill=fill, outline=outline, width=max(1, round(width * self.s)))

    def poly(self, points, fill=None, outline=None):
        self.d.polygon([self.p(pt) for pt in points], fill=fill, outline=outline)

    def line(self, points, fill, width=1):
        self.d.line([self.p(pt) for pt in points], fill=fill, width=max(1, round(width * self.s)), joint="curve")

    def f(self, size, bold=False, display=False):
        return font(max(6, round(size * self.s)), bold, display)

    def measure(self, text: str, size=12, bold=False, display=False) -> float:
        return self.d.textlength(str(text), font=self.f(size, bold, display)) / self.s

    def fit(self, text: str, max_width: float, size=12, bold=False, display=False) -> str:
        text = str(text)
        if self.measure(text, size, bold, display) <= max_width:
            return text
        while text and self.measure(text + "…", size, bold, display) > max_width:
            text = text[:-1]
        return text + "…" if text else ""

    def text(self, xy, text, size=12, fill="#ffffff", bold=False, anchor="lt", display=False, max_width=None):
        text = str(text)
        if max_width is not None:
            text = self.fit(text, max_width, size, bold, display)
        self.d.text(self.p(xy), text, font=self.f(size, bold, display), fill=fill, anchor=anchor)

    def chrome_text(self, xy, text, size=20, anchor="lt", glow=None, max_width=None):
        text = str(text)
        if max_width is not None:
            while size > 10 and self.measure(text, size, True, True) > max_width:
                size -= 1
            text = self.fit(text, max_width, size, True, True)
        f = self.f(size, True, True)
        pos = self.p(xy)
        box = self.d.textbbox(pos, text, font=f, anchor=anchor)
        pad = max(4, round(8 * self.s))
        x0, y0 = max(0, box[0] - pad), max(0, box[1] - pad)
        x1, y1 = min(self.im.width, box[2] + pad), min(self.im.height, box[3] + pad)
        if x1 <= x0 or y1 <= y0:
            return
        mask = Image.new("L", (x1 - x0, y1 - y0), 0)
        md = ImageDraw.Draw(mask)
        md.text((pos[0] - x0, pos[1] - y0), text, font=f, fill=255, anchor=anchor)
        if glow:
            blurred = mask.filter(ImageFilter.GaussianBlur(max(1, 4 * self.s)))
            blurred = blurred.point(lambda a: int(a * 0.55))
            self.im.paste(Image.new("RGB", mask.size, glow), (x0, y0), blurred)
        else:
            shadow = Image.new("RGB", mask.size, "#000000")
            self.im.paste(shadow, (x0, min(self.im.height - 1, y0 + max(1, round(self.s)))), mask)
        top = max(0, box[1] - y0)
        bottom = max(top + 1, box[3] - y0)
        hh = y1 - y0
        g = Image.new("RGB", mask.size, "#ffffff")
        inner = gradient((mask.width, bottom - top), [
            (0, "#ffffff"), (0.42, "#d5deea"), (0.52, "#8290a3"),
            (0.62, "#eef3fa"), (1, "#b8c4d3"),
        ])
        g.paste(inner, (0, top))
        self.im.paste(g, (x0, y0), mask)
        self.d = ImageDraw.Draw(self.im, "RGBA")

    def fill_gradient(self, box, stops, horizontal=False, radius=0, mask_poly=None):
        x0, y0, x1, y1 = self.p(box)
        w, h = x1 - x0, y1 - y0
        if w <= 0 or h <= 0:
            return
        g = gradient((w, h), stops, horizontal)
        mask = Image.new("L", (w, h), 0)
        md = ImageDraw.Draw(mask)
        if mask_poly:
            md.polygon([(round(x * self.s) - x0, round(y * self.s) - y0) for x, y in mask_poly], fill=255)
        elif radius:
            md.rounded_rectangle((0, 0, w - 1, h - 1), radius=round(radius * self.s), fill=255)
        else:
            md.rectangle((0, 0, w - 1, h - 1), fill=255)
        self.im.paste(g, (x0, y0), mask)

    def button(self, box, label, action, theme, active=False, color=None, size=10):
        accent = color or theme["accent"]
        self.fill_gradient(box, [
            (0, mix(theme["panel"], accent, 0.30 if active else 0.08)),
            (1, mix(theme["bg"], accent, 0.12 if active else 0.0)),
        ], radius=4)
        self.rect(box, outline=mix(theme["panel"], accent, 0.85 if active else 0.28), radius=4)
        self.text(((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), label, size=size,
                  fill="#ffffff" if active else (color or "#c5cfdb"), bold=True, anchor="mm")
        self.hits.append((*box, action))

    def background(self, theme, shimmer: float | None = None):
        w, h = self.w, self.h
        self.fill_gradient((0, 0, w, h), METAL, horizontal=False)
        self.fill_gradient((3, 3, w - 3, h - 3), [
            (0, theme["bg2"]), (0.22, theme["bg"]), (0.75, theme["bg"]), (1, theme["bg2"])
        ])
        self.rect((3, 3, w - 4, h - 4), outline=mix(theme["bg"], "#000000", 0.5))
        self.line([(5, 5), (w - 6, 5)], mix(theme["bg2"], "#ffffff", 0.18))
        # Corner brackets give the panel a machined bridge-console frame.
        a = theme["accent"]
        if shimmer is not None:
            a = mix(a, "#ffffff", 0.75 * math.sin(math.pi * clamp(shimmer, 0, 1, 0)))
        for pts in (
            [(7, 23), (7, 7), (27, 7)],
            [(w - 28, 7), (w - 8, 7), (w - 8, 23)],
            [(7, h - 24), (7, h - 8), (27, h - 8)],
            [(w - 28, h - 8), (w - 8, h - 8), (w - 8, h - 24)],
        ):
            self.line(pts, a, 1.6)

    def emblem(self, x, y, size, theme):
        c = size / 2
        self.poly([(x + c, y), (x + size, y + size * .82), (x + c, y + size * .62), (x, y + size * .82)],
                  fill="#dce4ee")
        self.poly([(x + c, y + size * .25), (x + size * .68, y + size * .65),
                   (x + c, y + size * .52), (x + size * .32, y + size * .65)], fill=theme["accent"])

    def graph(self, box, values, theme, label=True, top_padding=None):
        x0, y0, x1, y1 = box
        self.rect(box, fill=mix(theme["bg"], theme["panel"], .7), outline=mix(theme["panel"], "#ffffff", .08), radius=5)
        top = y0 + (top_padding if top_padding is not None else (18 if label else 5))
        bottom = y1 - 5
        left, right = x0 + 7, x1 - 7
        for i in range(3):
            yy = top + (bottom - top) * i / 2
            self.line([(left, yy), (right, yy)], mix(theme["panel"], "#ffffff", .07))
        vals = [max(0.0, float(v)) for v in (values or [])]
        peak = max(vals) if vals else 0
        if label:
            self.text((x0 + 8, y0 + 5), "DPS · LAST 30 SECONDS", 9, "#9eacbd", bold=True)
            if peak:
                self.text((x1 - 8, y0 + 5), meter.format_dps(peak), 9, theme["accent"], bold=True, anchor="rt")
        if len(vals) == 1:
            vals = [0.0, vals[0]]
        if not vals:
            self.line([(left, bottom), (right, bottom)], mix(theme["panel"], theme["accent"], .35))
            return
        pts = []
        for i, v in enumerate(vals):
            xx = left + (right - left) * i / (len(vals) - 1)
            yy = bottom - (bottom - top) * (v / peak if peak else 0)
            pts.append((xx, yy))
        overlay = Image.new("RGBA", self.im.size, (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        od.polygon([self.p(pt) for pt in [(pts[0][0], bottom), *pts, (pts[-1][0], bottom)]],
                   fill=(*rgb(theme["accent"]), 48))
        self.im = Image.alpha_composite(self.im.convert("RGBA"), overlay).convert("RGB")
        self.d = ImageDraw.Draw(self.im, "RGBA")
        self.line(pts, theme["accent"], 1.8)
        ex, ey = pts[-1]
        self.d.ellipse(self.p((ex - 2.3, ey - 2.3, ex + 2.3, ey + 2.3)), fill="#ffffff")

    def bar(self, box, row, theme, rank, font_size=12):
        x0, y0, x1, y1 = box
        color = source_color(row, theme)
        self.rect(box, fill=theme["panel"], radius=3)
        pct = clamp(row.get("pct", 0), 0, 100, 0)
        # Full width represents 100% of the fight's damage.
        fill_w = (x1 - x0) * pct / 100
        if fill_w > 1:
            self.fill_gradient((x0, y0, x0 + fill_w, y1), [
                (0, mix(theme["panel"], color, .48)),
                (1, mix(theme["panel"], color, .25)),
            ], horizontal=True, radius=3)
        self.rect((x0, y0 + 2, x0 + 3, y1 - 2), fill=color)
        cy = (y0 + y1) / 2
        self.text((x0 + 10, cy), str(rank), font_size - 1, color, bold=True, anchor="lm")
        right = f"{meter.format_dps(float(row.get('dps') or 0))}   {pct:.0f}%"
        self.text((x1 - 7, cy), right, font_size - 1, "#eef3f9", bold=True, anchor="rm", display=True)
        rw = self.measure(right, font_size - 1, True, True)
        self.text((x0 + 25, cy), row.get("name", ""), font_size, "#f4f6fa", anchor="lm",
                  max_width=max(20, x1 - x0 - 40 - rw))


def bar_count(cfg: dict[str, Any]) -> int:
    return int(clamp(cfg.get("bar_count", 5), 3, 5, 5))


def logical_height(cfg: dict[str, Any]) -> int:
    h = 42 + 29 + 96
    if cfg.get("show_graph", True):
        h += 68
    h += 23 + bar_count(cfg) * 27
    h += 65
    return int(h)


def render_float(snap: dict[str, Any], cfg: dict[str, Any], width: int | None = None,
                 height: int | None = None, update: str = "", shimmer: float | None = None,
                 hover: str = "") -> tuple[Image.Image, list]:
    theme = theme_of(cfg)
    lw = BASE_W
    lh = logical_height(cfg)
    width = int(width or lw)
    height = int(height or round(width * lh / lw))
    # Render in a logical coordinate system; allow modest independent resizing.
    sx = width / lw
    sy = height / lh
    scale = min(sx, sy)
    # Adapt logical dimensions to the actual aspect ratio so text never stretches.
    lw = width / scale
    lh = height / scale
    ss = 2 if width <= 1000 else 1
    p = Painter(lw, lh, scale * ss)
    p.background(theme, shimmer)

    p.emblem(15, 13, 19, theme)
    p.chrome_text((41, 12), "CARRIER COMMAND", 18, glow=theme["accent"])
    close_box = (lw - 32, 11, lw - 12, 31)
    p.text((lw - 22, 21), "×", 17, "#ffffff" if hover == "close" else "#aab6c5", anchor="mm")
    p.hits.append((*close_box, "close"))

    if update:
        label = f"UPDATE {update}"
        tw = p.measure(label, 9, True) + 12
        p.button((lw - 38 - tw, 12, lw - 38, 30), label, "update", theme, active=True, size=9)
    else:
        status = "IN COMBAT" if snap.get("active") else ("RUN ENDED" if snap.get("sustained_frozen") else "STANDBY")
        color = theme["accent"] if snap.get("active") else "#9aa8b9"
        p.text((lw - 40, 21), status, 9, color, bold=True, anchor="rm")

    controls = [
        ("RESET", "reset"), ("LOG", "log"), ("HISTORY", "history"),
        ("FADED" if cfg.get("float_faded") else "FADE", "fade"),
        ("LOCKED" if cfg.get("float_locked") else "LOCK", "lock"),
        ("SETTINGS", "settings"),
    ]
    gap = 4
    left, right = 12, lw - 12
    weights = [0.9, 0.75, 1.05, 0.85, 0.95, 1.2]
    unit = (right - left - gap * (len(controls) - 1)) / sum(weights)
    x = left
    for (label, action), weight in zip(controls, weights):
        bw = unit * weight
        active = (action == "fade" and cfg.get("float_faded")) or (action == "lock" and cfg.get("float_locked")) or hover == action
        p.button((x, 41, x + bw, 63), label, action, theme, active=bool(active),
                 color="#ff8d98" if action == "reset" else None, size=9.5)
        x += bw + gap

    y = 71
    split = 12 + (lw - 24) * .53
    p.fill_gradient((12, y, lw - 12, y + 88), [
        (0, mix(theme["panel"], theme["accent"], .10)), (1, theme["panel"])
    ], horizontal=True, radius=5)
    p.rect((12, y, lw - 12, y + 88), outline=mix(theme["panel"], theme["accent"], .22), radius=5)
    live = snap.get("dps_text") or "—"
    p.text((23, y + 10), f"LIVE DPS  ·  {int(float(snap.get('spike_window') or 5))}S", 10, theme["accent"], bold=True)
    p.chrome_text((21, y + 29), live, 43, glow=theme["accent"], max_width=split - 30)
    p.line([(split, y + 12), (split, y + 76)], mix(theme["panel"], "#ffffff", .13))

    rx = split + 13
    p.text((rx, y + 12), "BEST", 9.5, "#aebccc", bold=True, anchor="lm")
    p.text((lw - 22, y + 12), snap.get("peak_text") or "—", 19, "#ffffff", bold=True, anchor="rm", display=True)
    p.line([(rx, y + 29), (lw - 22, y + 29)], mix(theme["panel"], "#ffffff", .08))
    p.text((rx, y + 43), "SUSTAINED", 9.5, "#aebccc", bold=True, anchor="lm")
    p.text((lw - 22, y + 66), snap.get("sustained_text") or "—", 25, theme["accent"], bold=True, anchor="rm", display=True)
    y += 96

    # Give extra vertical space to the graph and bars.
    base_h = logical_height(cfg)
    extra = max(0, lh - base_h)
    show_graph = bool(cfg.get("show_graph", True))
    if show_graph:
        gh = 60 + extra * .45
        p.graph((12, y, lw - 12, y + gh), snap.get("graph") or [], theme)
        y += gh + 8

    grouped = cfg.get("group_sources", True)
    p.text((14, y + 2), "DAMAGE BY CRAFT" if grouped else "DAMAGE BY ABILITY", 10, "#c4ceda", bold=True)
    p.text((lw - 14, y + 2), "DPS     SHARE", 9, "#91a0b2", bold=True, anchor="rt")
    y += 19

    count = bar_count(cfg)
    rows = (snap.get("dogs") if grouped else snap.get("abilities")) or []
    bh = 23 + (extra * (.55 if show_graph else 1) / count)
    if not rows:
        area_h = count * (bh + 4) - 4
        p.rect((12, y, lw - 12, y + area_h), fill=theme["panel"], radius=4)
        cy = y + area_h / 2
        if not snap.get("received_any"):
            p.text((lw / 2, cy - 23), "Waiting for combat", 15, "#f0f4fa", bold=True, anchor="mm")
            p.text((lw / 2, cy), "Type  /CombatLog 1  in STO chat", 13, theme["accent"], bold=True, anchor="mm")
            p.text((lw / 2, cy + 22), "Once per login · use Borderless Window", 10.5, "#a6b3c3", anchor="mm")
        else:
            p.text((lw / 2, cy - 9), "Ready for the next fight", 14, "#f0f4fa", bold=True, anchor="mm")
            p.text((lw / 2, cy + 13), "Saved fights are in HISTORY", 11, "#a6b3c3", anchor="mm")
    else:
        for i in range(count):
            yy = y + i * (bh + 4)
            if i < len(rows):
                p.bar((12, yy, lw - 12, yy + bh), rows[i], theme, i + 1)
            else:
                p.rect((12, yy, lw - 12, yy + bh), fill=mix(theme["bg"], theme["panel"], .55), radius=3)
    y += count * (bh + 4) + 3

    p.line([(12, y), (lw - 12, y)], mix(theme["panel"], "#ffffff", .14))
    y += 8
    total = float(snap.get("session_damage") or 0)
    p.text((14, y), f"RUN  {snap.get('sustained_time_text') or '0:00'}", 11, "#e1e7ef", bold=True)
    p.text((lw - 14, y), f"TOTAL  {meter.format_dps(total) if total else '—'}", 11, "#e1e7ef", bold=True, anchor="rt")
    y += 19
    player = str(snap.get("player") or snap.get("character") or "")
    if cfg.get("hide_handle", False):
        player = str(snap.get("character") or player.split("@")[0])
    rec = snap.get("record") or {}
    rec_text = f"RECORD  {meter.format_dps(float(rec['sustained']))}" if rec.get("sustained") else "RECORD  —"
    if snap.get("history_error"):
        p.text((14, y), "History could not be saved · open HISTORY", 10, "#ff8d98", max_width=lw - 42)
    else:
        p.text((lw - 25, y), rec_text, 10, "#ffd98a", bold=True, anchor="rt")
        rw = p.measure(rec_text, 10, True)
        p.text((14, y), player, 10, "#a6b3c3", max_width=max(30, lw - 55 - rw))

    for i in range(3):
        off = 5 + i * 4
        p.line([(lw - 7 - off, lh - 6), (lw - 6, lh - 7 - off)], "#7e8b9c", 1)
    p.hits.append((lw - 20, lh - 20, lw, lh, "resize"))

    if shimmer is not None and 0 <= shimmer <= 1:
        # One soft sweep along the upper metallic edge.
        cx = -60 + (lw + 120) * shimmer
        overlay = Image.new("RGBA", p.im.size, (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        for k in range(12, 0, -1):
            half = k * 3
            alpha = int(5 + (12 - k) * 1.5)
            od.polygon([p.p((cx - half, 3)), p.p((cx + half, 3)),
                        p.p((cx + half - 12, 36)), p.p((cx - half - 12, 36))],
                       fill=(255, 255, 255, alpha))
        p.im = Image.alpha_composite(p.im.convert("RGBA"), overlay).convert("RGB")

    image = p.im.resize((width, height), Image.Resampling.LANCZOS) if ss != 1 else p.im
    if image.size != (width, height):
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    hits = [(a * scale, b * scale, c * scale, d * scale, action) for a, b, c, d, action in p.hits]
    return image, hits


def render_card(fight: dict[str, Any], cfg: dict[str, Any]) -> Image.Image:
    theme = theme_of(cfg)
    dogs = list(fight.get("dogs") or [])[:8]
    w = 1000
    h = 490 + max(1, len(dogs)) * 43 + 65
    p = Painter(w, h, 1.2)
    p.background(theme)
    p.emblem(36, 30, 38, theme)
    p.chrome_text((88, 29), "CARRIER COMMAND", 38, glow=theme["accent"])
    p.text((w - 36, 39), "STAR TREK ONLINE", 14, theme["accent"], bold=True, anchor="rt")
    p.text((w - 36, 61), str(fight.get("date", ""))[:16].replace("T", "  "), 13, "#a6b3c3", anchor="rt")

    player = str(fight.get("character") or fight.get("player") or "Captain")
    if cfg.get("card_show_handle", False):
        player = str(fight.get("player") or player)
    p.text((38, 91), fight.get("name") or "Fight", 23, "#ffffff", bold=True, max_width=650)
    p.text((w - 38, 96), player, 17, "#c4ceda", anchor="rt", max_width=250)

    stats = [
        ("SUSTAINED DPS", meter.format_dps(float(fight.get("sustained") or 0))),
        ("BEST DPS", meter.format_dps(float(fight.get("peak") or 0))),
        ("TOTAL DAMAGE", meter.format_dps(float(fight.get("total") or 0))),
        ("RUN TIME", meter.format_duration(float(fight.get("duration") or 0))),
    ]
    gap = 12
    cw = (w - 72 - gap * 3) / 4
    for i, (label, value) in enumerate(stats):
        x = 36 + i * (cw + gap)
        p.fill_gradient((x, 137, x + cw, 239), [
            (0, mix(theme["panel"], theme["accent"], .16 if i == 0 else .05)),
            (1, theme["panel"])
        ], radius=7)
        p.rect((x, 137, x + cw, 239), outline=mix(theme["panel"], theme["accent"], .5 if i == 0 else .2), radius=7)
        p.text((x + 16, 151), label, 12, theme["accent"] if i == 0 else "#aebccc", bold=True)
        p.chrome_text((x + 15, 174), value, 43, glow=theme["accent"] if i == 0 else None, max_width=cw - 30)

    p.graph((36, 255, w - 36, 421), fight.get("graph") or [], theme, label=False, top_padding=30)
    p.text((48, 263), "DPS OVER THE RUN", 11, "#aebccc", bold=True)
    if fight.get("new_record"):
        p.text((w - 48, 263), "NEW PERSONAL RECORD", 12, "#ffd98a", bold=True, anchor="rt")

    y = 443
    p.text((38, y), "BIG DOGS", 17, "#ffffff", bold=True, display=True)
    p.text((w - 38, y + 3), "DPS     SHARE", 12, "#aebccc", bold=True, anchor="rt")
    y += 31
    for i, dog in enumerate(dogs):
        p.bar((36, y, w - 36, y + 35), dog, theme, i + 1, font_size=16)
        y += 43
    if not dogs:
        y += 43
    p.line([(36, h - 57), (w - 36, h - 57)], mix(theme["panel"], "#ffffff", .15))
    p.text((38, h - 39), "Carrier Command · STO Streamer Meter", 13, "#c4ceda", bold=True)
    p.text((w - 38, h - 39), "github.com/ThePodocasts-dev/sto-dps-meter", 13, theme["accent"], anchor="rt")
    return p.im
