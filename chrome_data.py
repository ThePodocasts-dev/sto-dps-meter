"""Persistent fight history, personal records, and update checks for the Chrome meter."""
from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import time
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any

import meter

VERSION = "1.2.0"
RELEASES_API = "https://api.github.com/repos/ThePodocasts-dev/sto-dps-meter/releases/latest"
RELEASES_PAGE = "https://github.com/ThePodocasts-dev/sto-dps-meter/releases"
RECORD_MIN_SECONDS = 10.0

THEMES: dict[str, dict[str, Any]] = {
    "chrome": {
        "name": "Carrier Command Chrome",
        "accent": "#35d7ff", "accent2": "#8b7cff",
        "bg": "#090d16", "bg2": "#182334", "panel": "#111a28",
    },
    "federation": {
        "name": "Federation Amber",
        "accent": "#ffb347", "accent2": "#ff7b54",
        "bg": "#100d0b", "bg2": "#2c2118", "panel": "#211a14",
    },
    "klingon": {
        "name": "Klingon Red",
        "accent": "#ff4d5e", "accent2": "#ff9a45",
        "bg": "#12090c", "bg2": "#32151c", "panel": "#241014",
    },
    "romulan": {
        "name": "Romulan Green",
        "accent": "#b6f34a", "accent2": "#35d6a0",
        "bg": "#0b100b", "bg2": "#1d2b18", "panel": "#142014",
    },
    "borg": {
        "name": "Borg Green",
        "accent": "#35f59a", "accent2": "#20c8b0",
        "bg": "#050e0c", "bg2": "#0e2b24", "panel": "#0b1e19",
    },
}

PET_COLORS = ["#ffb84d", "#c58cff", "#ff6f91", "#55e6a5", "#f4e66d", "#5d9cff", "#ff8a5c", "#e879f9", "#a3e635", "#fb7185", "#818cf8", "#2dd4bf"]


def theme_of(cfg: dict[str, Any]) -> dict[str, Any]:
    return THEMES.get(str(cfg.get("theme", "chrome")), THEMES["chrome"])


def clamp(value: Any, lo: float, hi: float, default: float) -> float:
    try:
        v = float(value)
        if not math.isfinite(v):
            return default
        return max(lo, min(hi, v))
    except (TypeError, ValueError):
        return default


def atomic_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def build_report(stats: dict[str, dict[str, float]], total: float, duration: float) -> tuple[list, list]:
    rows = meter._ranked_rows(stats, total, duration)
    dogs = meter.compile_big_dogs(stats, total, duration, limit=None)
    children: dict[str, list] = {}
    for row in rows:
        child = dict(row)
        group = meter.compiled_source_name(str(row["name"]))
        child["name"] = meter.ability_piece_name(str(row["name"]))
        kids = children.setdefault(group, [])
        child["rank"] = len(kids) + 1
        kids.append(child)
    for dog in dogs:
        dog["children"] = children.get(dog["name"], [])
    return dogs, rows


def copy_report(fight: dict[str, Any]) -> str:
    f = meter.format_dps
    lines = [
        f"Carrier Command · {fight.get('player') or 'captain'}",
        str(fight.get("name") or "Fight"),
        (
            f"Total {f(fight['total'])}  ·  Sustained {f(fight['sustained'])}  ·  "
            f"Best {f(fight['peak'])}  ·  Run {meter.format_duration(fight['duration'])}  ·  "
            f"{fight['hits']} hits"
        ),
        "",
        "BIG DOGS",
    ]
    for dog in fight["dogs"]:
        lines.append(f"{dog['rank']}. {dog['name']} — {f(dog['damage'])} · {f(dog['dps'])} DPS · {dog['pct']:.1f}%")
        for child in dog.get("children", []):
            lines.append(
                f"    {child['name']} — {f(child['damage'])} · {f(child['dps'])} DPS · "
                f"{child['pct']:.1f}% · {child['hits']} hits · {child['crit_pct']:.1f}% crit"
            )
    return "\n".join(lines)


class HistoryStore:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.path = self.folder / "history.json"
        self.lock = threading.RLock()
        self.fights: list[dict[str, Any]] = []
        self.records: dict[str, dict[str, Any]] = {}
        self.error = ""
        self.revision = 0
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                fights = data.get("fights", [])
                records = data.get("records", {})
                if not isinstance(fights, list) or not isinstance(records, dict):
                    raise ValueError("Unexpected history format")
                self.fights = fights
                self.records = records
            except (OSError, ValueError, AttributeError) as exc:
                backup = self.path.with_name(f"history-unreadable-{int(time.time())}.json")
                try:
                    os.replace(self.path, backup)
                    self.error = f"Could not open fight history. The old file was kept as {backup.name}."
                except OSError:
                    self.error = f"Could not open fight history: {exc}"
                    self.blocked = True
                print(f"[warn] {self.error}")
        if not hasattr(self, "blocked"):
            self.blocked = False

    def _write(self) -> bool:
        if self.blocked:
            return False
        try:
            atomic_json(self.path, {"version": 1, "fights": self.fights, "records": self.records})
            self.revision += 1
            return True
        except OSError as exc:
            self.error = f"Could not save fight history: {exc}"
            print(f"[warn] {self.error}")
            return False

    def upsert(self, fight: dict[str, Any], final: bool = True) -> dict[str, Any]:
        with self.lock:
            item = copy.deepcopy(fight)
            old_index = next((i for i, x in enumerate(self.fights) if x.get("id") == item["id"]), None)
            if old_index is not None:
                old = self.fights[old_index]
                if old.get("custom_name"):
                    item["name"] = old["name"]
                    item["custom_name"] = True
                item["new_record"] = bool(old.get("new_record"))
            item["final"] = final
            if final and item["duration"] >= RECORD_MIN_SECONDS and item["sustained"] > 0:
                key = item["character"] or item["player"] or "Captain"
                rec = self.records.get(key)
                if rec is None:
                    self.records[key] = {
                        "sustained": item["sustained"], "sustained_id": item["id"],
                        "peak": item["peak"], "peak_id": item["id"],
                        "total": item["total"], "date": item["date"],
                    }
                else:
                    if item["sustained"] > float(rec.get("sustained", 0)):
                        rec["sustained"] = item["sustained"]
                        rec["sustained_id"] = item["id"]
                        rec["date"] = item["date"]
                        item["new_record"] = True
                    if item["peak"] > float(rec.get("peak", 0)):
                        rec["peak"] = item["peak"]
                        rec["peak_id"] = item["id"]
                    rec["total"] = max(float(rec.get("total", 0)), item["total"])
            if old_index is None:
                self.fights.append(item)
            else:
                self.fights[old_index] = item
            self._write()
            return copy.deepcopy(item)

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            return [copy.deepcopy(x) for x in reversed(self.fights)]

    def get(self, fight_id: str) -> dict[str, Any] | None:
        with self.lock:
            for x in self.fights:
                if x.get("id") == fight_id:
                    return copy.deepcopy(x)
        return None

    def rename(self, fight_id: str, name: str) -> None:
        name = name.strip()[:80]
        if not name:
            return
        with self.lock:
            for x in self.fights:
                if x.get("id") == fight_id:
                    x["name"] = name
                    x["custom_name"] = True
                    self._write()
                    return

    def delete(self, fight_id: str) -> None:
        with self.lock:
            self.fights = [x for x in self.fights if x.get("id") != fight_id]
            self._write()

    def record(self, character: str) -> dict[str, Any]:
        with self.lock:
            return dict(self.records.get(character, {}))


def graph_series(buckets: dict[int, float], end_second: int, start_second: int = 0, window: int = 5) -> list[float]:
    """Rolling DPS from one-second damage buckets."""
    out: list[float] = []
    for sec in range(max(0, start_second), max(0, end_second) + 1):
        lo = max(0, sec - window + 1)
        damage = sum(buckets.get(i, 0.0) for i in range(lo, sec + 1))
        out.append(damage / max(1, sec - lo + 1))
    return out


class ChromeState(meter.CombatState):
    def __init__(self, *args: Any, store: HistoryStore, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.store = store
        self.received_any = False
        self.colors: dict[str, str] = {}
        self._new_tracking()
        self.saved_final = False

    def _new_tracking(self) -> None:
        self.run_id = uuid.uuid4().hex
        self.run_peak = 0.0
        self.buckets: dict[int, float] = {}
        self.run_started = time.time()
        self.saved_final = False
        self.colors = {}

    def _color(self, name: str) -> str:
        if name == meter.YOUR_SHIP:
            return ""
        if name not in self.colors:
            self.colors[name] = PET_COLORS[len(self.colors) % len(PET_COLORS)]
        return self.colors[name]

    def _on_before_new_run(self) -> None:
        if not hasattr(self, "store"):
            return
        self._save_locked(final=True)
        self._new_tracking()

    def _on_damage(self, ts: float, now: float, dealt: float, spike: float, label: str) -> None:
        if not hasattr(self, "store"):
            return
        self.received_any = True
        self.run_peak = max(self.run_peak, spike)
        start = self.session_start if self.session_start is not None else ts
        sec = max(0, int(ts - start))
        self.buckets[sec] = self.buckets.get(sec, 0.0) + dealt
        self._color(meter.compiled_source_name(label))
        self.saved_final = False

    def _capture_locked(self) -> dict[str, Any] | None:
        if not hasattr(self, "store") or self.session_damage <= 0:
            return None
        stats = {k: dict(v) for k, v in (self.run_ability_stats or {}).items()}
        if not stats:
            return None
        if self.sustained_frozen:
            duration = float(self.frozen_sustained_time)
            sustained = float(self.frozen_sustained_dps)
        else:
            duration = max(time.time() - (self.session_wall_start or time.time()), 0.001)
            sustained = self.session_damage / duration
        total = float(self.session_damage)
        dogs, rows = build_report(stats, total, duration)
        for dog in dogs:
            dog["color"] = self._color(dog["name"])
        end = max(self.buckets) if self.buckets else 0
        # Keep saved graphs bounded even for very long runs.
        if end <= 600:
            series = graph_series(self.buckets, end)
        else:
            step = math.ceil((end + 1) / 600)
            series = [
                sum(self.buckets.get(i, 0.0) for i in range(s, min(end + 1, s + step))) / step
                for s in range(0, end + 1, step)
            ]
        started = datetime.fromtimestamp(self.run_started)
        return {
            "id": self.run_id,
            "name": started.strftime("Fight · %b %d, %I:%M %p"),
            "date": started.isoformat(timespec="seconds"),
            "character": self.character_name or self._who(),
            "player": self._who(),
            "total": total,
            "sustained": sustained,
            "duration": duration,
            "peak": float(self.run_peak),
            "hits": int(sum(v.get("hits", 0) for v in stats.values())),
            "dogs": dogs,
            "rows": rows,
            "graph": [round(v, 2) for v in series],
            "new_record": False,
        }

    def _save_locked(self, final: bool = True) -> dict[str, Any] | None:
        try:
            if final and getattr(self, "saved_final", False):
                return self.store.get(self.run_id)
            fight = self._capture_locked()
            if fight is None:
                return None
            saved = self.store.upsert(fight, final=final)
            if final and not self.store.error:
                self.saved_final = True
            return saved
        except Exception as exc:
            print(f"[warn] Could not save fight: {exc}")
            return None

    def _on_run_end(self) -> None:
        if hasattr(self, "store") and self.sustained_frozen:
            self._save_locked(final=True)

    def current_fight(self) -> dict[str, Any] | None:
        with self.lock:
            if self.saved_final:
                saved = self.store.get(self.run_id)
                if saved:
                    return saved
            return self._capture_locked()

    def save_current(self, final: bool = False) -> dict[str, Any] | None:
        with self.lock:
            return self._save_locked(final=final or bool(self.sustained_frozen))

    def hard_reset(self) -> None:
        with self.lock:
            self._save_locked(final=True)
            self.reset_locked(clear_session=True)
            self._new_tracking()

    def snapshot(self) -> dict[str, Any]:
        snap = super().snapshot()
        with self.lock:
            duration = float(snap.get("sustained_time") or 0)
            total = float(self.session_damage)
            stats = {k: dict(v) for k, v in (self.run_ability_stats or {}).items()}
            dogs = meter.compile_big_dogs(stats, total, duration, limit=None)
            for dog in dogs:
                dog["color"] = self._color(dog["name"])
            abilities = meter._ranked_rows(stats, total, duration)
            for row in abilities:
                row["color"] = self._color(meter.compiled_source_name(row["name"]))

            graph: list[float] = []
            if self.buckets:
                last = max(self.buckets)
                end = last
                if self.active and self.session_wall_start:
                    # Extend toward silence without running far ahead of delayed log timestamps.
                    end = last + max(0, int(time.time() - (self.last_hit_wall or time.time())))
                graph = graph_series(self.buckets, end, max(0, end - 29))
            rec = self.store.record(self.character_name or self._who())
            snap.update({
                "run_id": self.run_id,
                "dogs": dogs,
                "abilities": abilities[:10],
                "graph": [round(v, 2) for v in graph],
                "received_any": self.received_any,
                "run_peak": self.run_peak,
                "record": rec,
                "history_error": self.store.error,
            })
        return snap


def version_tuple(value: str) -> tuple[int, ...]:
    match = re.match(r"^v?(\d+(?:\.\d+)*)", str(value).strip())
    if not match:
        return ()
    parts = [int(x) for x in match.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


class UpdateChecker:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.available = ""
        self.url = RELEASES_PAGE
        self.message = ""
        self.checking = False

    def check(self) -> None:
        with self.lock:
            if self.checking:
                return
            self.checking = True
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            req = urllib.request.Request(
                RELEASES_API,
                headers={"User-Agent": f"STOStreamerMeter/{VERSION}", "Accept": "application/vnd.github+json"},
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read(1_000_000).decode("utf-8"))
            tag = str(data.get("tag_name") or "")
            latest = version_tuple(tag)
            with self.lock:
                if latest and latest > version_tuple(VERSION) and not data.get("draft") and not data.get("prerelease"):
                    self.available = tag.lstrip("v")
                    self.message = f"Version {self.available} is available."
                else:
                    self.available = ""
                    self.message = f"You're up to date (version {VERSION})."
        except Exception:
            with self.lock:
                self.message = "Could not check for updates right now."
        finally:
            with self.lock:
                self.checking = False

    def open_page(self) -> None:
        webbrowser.open(RELEASES_PAGE + "/latest")
