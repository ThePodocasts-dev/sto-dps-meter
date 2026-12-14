#!/usr/bin/env python3
"""
STO Streamer Meter — solo captain live DPS box for OBS.
Tracks ONE @handle only (the player who kicks it off). No team damage.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

VERSION = "1.1.0"

if getattr(sys, "frozen", False):
    # Packaged .exe: config lives next to the exe, overlay page is bundled inside it.
    ROOT = Path(sys.executable).resolve().parent
    WEB = Path(getattr(sys, "_MEIPASS", ROOT)) / "web"
else:
    ROOT = Path(__file__).resolve().parent
    WEB = ROOT / "web"
CONFIG_PATH = ROOT / "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "log_path": "",
    "port": 8765,
    "idle_reset_seconds": 20,
    "spike_window_seconds": 5,
    "player_handle": "",
    "player_character": "",
    "open_browser": False,
    "float_window": True,
    "float_x": 40,
    "float_y": 80,
    "auto_combatlog": False,
    "combatlog_hotkey": "F11",
    "sto_live_path": "",
    "hide_on_transfer": False,
    "transfer_hide_seconds": 12,
    "float_faded": False,
}

BIND_FILE = ROOT / "combatlog_on.txt"
EXTRA_LIVE_PATH = ""  # set from config.json "sto_live_path"

LIVE_CANDIDATES = [
    Path(r"C:\Program Files (x86)\Steam\steamapps\common\Star Trek Online\Star Trek Online\Live"),
    Path(r"C:\Program Files (x86)\Star Trek Online_en\Star Trek Online\Live"),
    Path(r"C:\Games\Star Trek Online\Star Trek Online\Live"),
    Path(r"C:\Games\Star Trek Online_en\Star Trek Online\Live"),
]

HANDLE_RE = re.compile(r"@([^\],\s]+)")
LOGIN_CHAR_RE = re.compile(r"Prefentry\s+Login\.Character\s+(.+?)\s*$", re.IGNORECASE | re.MULTILINE)

# Shared status for UI / API
COMBATLOG_STATUS = {
    "armed": False,
    "message": "CombatLog not armed yet",
    "last_attempt": 0.0,
}

# Warp / cutscene / map transfer — hide the float completely
TRANSITION_STATUS = {
    "hidden": False,
    "until": 0.0,
    "reason": "",
}

# Tight match only — bare "for transfer" false-fired mid-fight and wiped runs
TRANSFER_HINTS = (
    "disconnected from our gameserver for transfer",
)


def write_combatlog_bind_file(hotkey: str = "F11") -> Path:
    """Install a one-key CombatLog ON bind players can load once per character."""
    key = (hotkey or "F11").strip() or "F11"
    content = (
        f"# STO Streamer Meter - load once in-game with:\n"
        f"# /bind_load_file {BIND_FILE}\n"
        f"# Then {key} turns CombatLog on anytime (space + ground).\n"
        f'{key} "CombatLog 1"\n'
    )
    BIND_FILE.write_text(content, encoding="utf-8")
    # Also drop a copy next to the game Live folder when we can find one
    for live in discover_live_roots():
        try:
            target = live / "streamer_meter_combatlog.txt"
            target.write_text(content, encoding="utf-8")
        except OSError:
            continue
    return BIND_FILE


def find_sto_hwnd() -> int:
    """Find the Star Trek Online game window (Windows)."""
    if sys.platform != "win32":
        return 0
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found: list[int] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @WNDENUMPROC
    def _enum(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.lower()
        if "star trek online" in title and "launcher" not in title:
            found.append(int(hwnd))
        return True

    user32.EnumWindows(_enum, 0)
    return found[0] if found else 0


def _send_key_scancodes(vk: int, down: bool) -> None:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    class INPUT(ctypes.Structure):
        class _I(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT)]

        _anonymous_ = ("i",)
        _fields_ = [("type", wintypes.DWORD), ("i", _I)]

    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = KEYBDINPUT(vk, 0, 0 if down else KEYEVENTF_KEYUP, 0, None)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _send_unicode_char(ch: str) -> None:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    INPUT_KEYBOARD = 1
    KEYEVENTF_UNICODE = 0x0004
    KEYEVENTF_KEYUP = 0x0002

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    class INPUT(ctypes.Structure):
        class _I(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT)]

        _anonymous_ = ("i",)
        _fields_ = [("type", wintypes.DWORD), ("i", _I)]

    code = ord(ch)
    for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(0, code, flags, 0, None)
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        time.sleep(0.005)


def type_into_sto(text: str) -> bool:
    """
    Focus STO and run a chat command (Enter → type → Enter).
    STO resets CombatLog every login — this is how we default it ON for the session.
    """
    if sys.platform != "win32":
        return False
    import ctypes

    user32 = ctypes.windll.user32
    hwnd = find_sto_hwnd()
    if not hwnd:
        return False

    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.35)

    VK_RETURN = 0x0D
    _send_key_scancodes(VK_RETURN, True)
    _send_key_scancodes(VK_RETURN, False)
    time.sleep(0.2)

    for ch in text:
        _send_unicode_char(ch)
    time.sleep(0.05)

    _send_key_scancodes(VK_RETURN, True)
    _send_key_scancodes(VK_RETURN, False)
    time.sleep(0.15)
    return True


def arm_combat_log(hotkey: str = "F11") -> dict[str, Any]:
    """Write bind file + send /CombatLog 1 into the live STO client."""
    write_combatlog_bind_file(hotkey)
    COMBATLOG_STATUS["last_attempt"] = time.time()

    if not find_sto_hwnd():
        COMBATLOG_STATUS.update(
            armed=False,
            message="STO not found — log in, then click LOG on the meter",
        )
        return dict(COMBATLOG_STATUS)

    # Load binds (once is enough per character) then force logging on
    bind_path = str(BIND_FILE)
    typed_ok = type_into_sto(f"/bind_load_file {bind_path}")
    time.sleep(0.35)
    typed_ok = type_into_sto("/CombatLog 1") and typed_ok

    if typed_ok:
        COMBATLOG_STATUS.update(
            armed=True,
            message=f"CombatLog ON · {hotkey} re-arms anytime",
        )
        print(f"[ok] Sent /CombatLog 1 to STO · {hotkey} bind installed")
    else:
        COMBATLOG_STATUS.update(
            armed=False,
            message="Could not type into STO — click game once, then LOG",
        )
        print("[warn] Failed to send CombatLog command — use LOG button or F11 after bind load")
    return dict(COMBATLOG_STATUS)


_LIVE_CACHE: list[Path] = []
_LIVE_CACHE_AT = 0.0


def _fixed_drive_letters() -> list[str]:
    """C: first, then any other fixed (non-removable, non-network) drives."""
    letters = ["C"]
    if sys.platform != "win32":
        return letters
    try:
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            letter = chr(ord("A") + i)
            if letter == "C" or not (mask >> i) & 1:
                continue
            if ctypes.windll.kernel32.GetDriveTypeW(f"{letter}:\\") == 3:  # DRIVE_FIXED
                letters.append(letter)
    except Exception:
        pass
    return letters


def _is_sto_live(path: Path) -> bool:
    """A real Star Trek Online Live folder (not Neverwinter etc.)."""
    try:
        return (
            path.is_dir()
            and "star trek online" in str(path).lower()
            and ((path / "localdata").is_dir() or (path / "logs").is_dir())
        )
    except OSError:
        return False


def _scan_for_sto_live() -> list[Path]:
    found: list[Path] = []

    def add(path: Path) -> None:
        if path not in found and _is_sto_live(path):
            found.append(path)

    # 1) Explicit override from config.json (sto_live_path) or STO_LIVE_PATH env var
    for raw in (EXTRA_LIVE_PATH, os.environ.get("STO_LIVE_PATH", "")):
        raw = (raw or "").strip().strip('"')
        if raw:
            add(Path(raw))
            add(Path(raw) / "Live")
            add(Path(raw) / "Star Trek Online" / "Live")

    # 2) Known locations (kept from the original build)
    for path in LIVE_CANDIDATES:
        add(path)

    # 3) Common install spots on every fixed drive — name match only, no deep crawl
    rels = (
        "",
        "Games",
        "Program Files (x86)",
        "Program Files",
        r"Program Files (x86)\Steam\steamapps\common",
        r"Program Files\Steam\steamapps\common",
        r"Steam\steamapps\common",
        r"SteamLibrary\steamapps\common",
        r"Games\Steam\steamapps\common",
        r"Games\SteamLibrary\steamapps\common",
        "Epic Games",
    )
    roots = [Path(f"{d}:\\") / rel for d in _fixed_drive_letters() for rel in rels]
    roots += [Path.home() / "Games", Path(r"C:\Users\Public\Games")]
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for child in root.iterdir():
                if not child.name.lower().startswith("star trek online"):
                    continue
                add(child / "Live")
                add(child / "Star Trek Online" / "Live")
        except OSError:
            continue
    return found


def discover_live_roots() -> list[Path]:
    """Cached: a found install is kept for the session; a miss retries every 20s."""
    global _LIVE_CACHE, _LIVE_CACHE_AT
    now = time.time()
    if _LIVE_CACHE or (now - _LIVE_CACHE_AT) < 20.0:
        return list(_LIVE_CACHE)
    _LIVE_CACHE = _scan_for_sto_live()
    _LIVE_CACHE_AT = now
    return list(_LIVE_CACHE)


def newest_combat_log(game_client: Path) -> Path | None:
    if not game_client.is_dir():
        return None
    logs = [
        p for p in game_client.glob("combatlog*.log")
        if p.is_file()
    ]
    if not logs:
        return None
    logs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return logs[0]


def newest_comm_log(game_client: Path | None = None) -> Path | None:
    """CLIENTSERVERCOMM log carries map-transfer / warp disconnect lines."""
    dirs: list[Path] = []
    if game_client and game_client.is_dir():
        dirs.append(game_client)
    for live in discover_live_roots():
        dirs.append(live / "logs" / "GameClient")
    best: Path | None = None
    best_mtime = -1.0
    for folder in dirs:
        if not folder.is_dir():
            continue
        for p in folder.glob("CLIENTSERVERCOMM*.log"):
            if not p.is_file():
                continue
            mtime = p.stat().st_mtime
            if mtime > best_mtime:
                best = p
                best_mtime = mtime
    return best


def note_transfer(hide_seconds: float = 12.0, reason: str = "transfer") -> None:
    TRANSITION_STATUS["hidden"] = True
    TRANSITION_STATUS["until"] = time.time() + max(3.0, float(hide_seconds))
    TRANSITION_STATUS["reason"] = reason


def transition_should_hide() -> bool:
    if not TRANSITION_STATUS.get("hidden"):
        return False
    if time.time() >= float(TRANSITION_STATUS.get("until") or 0):
        TRANSITION_STATUS["hidden"] = False
        TRANSITION_STATUS["reason"] = ""
        return False
    return True


class TransferWatcher(threading.Thread):
    """
    Tails CLIENTSERVERCOMM*.log for warp / map-transfer lines.
    Hides the meter and freezes Sustained so warp downtime doesn't count.
    """

    def __init__(
        self,
        hide_seconds: float = 12.0,
        on_transfer: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(daemon=True)
        self.hide_seconds = hide_seconds
        self.on_transfer = on_transfer
        self._stop = threading.Event()
        self.path: str | None = None
        self._last_fire = 0.0

    def stop(self) -> None:
        self._stop.set()

    def _fire(self) -> None:
        # Debounce double lines in the same transfer
        now = time.time()
        if now - self._last_fire < 2.0:
            return
        self._last_fire = now
        note_transfer(self.hide_seconds, "map transfer")
        if self.on_transfer:
            try:
                self.on_transfer()
            except Exception as exc:
                print(f"[warn] transfer callback failed: {exc}")
        print("[warp] Transfer detected — Sustained frozen · meter hidden")

    def run(self) -> None:
        print("[watch] Warp/transfer watch armed (CLIENTSERVERCOMM)")
        while not self._stop.is_set():
            newest = newest_comm_log()
            if newest is None:
                time.sleep(1.0)
                continue
            if self.path != str(newest):
                self.path = str(newest)
                print(f"[watch] Comm log:\n        {self.path}")
            try:
                with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(0, os.SEEK_END)
                    while not self._stop.is_set():
                        line = fh.readline()
                        if not line:
                            cur = newest_comm_log()
                            if cur and str(cur) != self.path:
                                break
                            time.sleep(0.25)
                            continue
                        low = line.lower()
                        if "for transfer" in low:
                            self._fire()
            except FileNotFoundError:
                time.sleep(1.0)
            except OSError:
                time.sleep(1.0)


def find_log_path() -> str | None:
    best: Path | None = None
    best_mtime = -1.0
    for live in discover_live_roots():
        candidate = newest_combat_log(live / "logs" / "GameClient")
        if candidate is None:
            continue
        mtime = candidate.stat().st_mtime
        if mtime > best_mtime:
            best = candidate
            best_mtime = mtime
    return str(best) if best else None


def gameprefs_near_log(log_path: str | Path) -> Path | None:
    path = Path(log_path)
    # .../Live/logs/GameClient/combatlog*.log → .../Live/localdata/Gameprefs.Pref
    live = path.parent.parent.parent
    prefs = live / "localdata" / "Gameprefs.Pref"
    if prefs.is_file():
        return prefs
    # Case variants
    for name in ("Gameprefs.Pref", "gameprefs.pref", "GamePrefs.pref"):
        alt = live / "localdata" / name
        if alt.is_file():
            return alt
    return None


def read_login_character(prefs_path: Path | None = None, log_path: str | Path | None = None) -> str:
    """
    Read whichever captain is selected on this PC from STO Gameprefs.
    Works for any local install / any account — no hard-coded handle.
    """
    path = prefs_path
    if path is None and log_path:
        path = gameprefs_near_log(log_path)
    if path is None:
        for live in discover_live_roots():
            for name in ("Gameprefs.Pref", "gameprefs.pref", "GamePrefs.pref"):
                candidate = live / "localdata" / name
                if candidate.is_file():
                    path = candidate
                    break
            if path:
                break
    if path is None or not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    match = LOGIN_CHAR_RE.search(text)
    if not match:
        return ""
    return match.group(1).strip()


def infer_handle_from_log(log_path: str | Path, character_name: str) -> str:
    """Pull @handle from recent combat log lines for this character name."""
    path = Path(log_path)
    if not character_name or not path.is_file():
        return ""
    needle = character_name.lower() + "@"
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    # Read the tail — enough for a recent fight
    text = raw[-400_000:].decode("utf-8", errors="ignore")
    for line in reversed(text.splitlines()):
        lower = line.lower()
        if needle not in lower or "p[" not in lower:
            continue
        # Prefer the P[...] token
        for token in line.split(","):
            token = token.strip()
            if not token.startswith("P["):
                continue
            label_match = re.search(rf"\b{re.escape(character_name)}@([^\],\s]+)", token, re.IGNORECASE)
            if label_match:
                return label_match.group(1).lower()
        label_match = re.search(rf"\b{re.escape(character_name)}@([^\],\s]+)", line, re.IGNORECASE)
        if label_match:
            return label_match.group(1).lower()
    return ""


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.is_file():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            print(f"[warn] config.json invalid ({exc}); using defaults")
    global EXTRA_LIVE_PATH
    EXTRA_LIVE_PATH = str(cfg.get("sto_live_path") or "")
    # Always refresh to newest combat log when possible (rotation-safe)
    found = find_log_path()
    if found:
        cfg["log_path"] = found
        print(f"[ok] Combat log:\n     {found}")
    elif not cfg.get("log_path"):
        print(
            "[need] Could not find a combat log yet.\n"
            "       Log into STO and type  /CombatLog 1  in the game chat, then run again.\n"
            "       Installed somewhere unusual? Put the folder that contains your\n"
            "       STO 'Live' folder in config.json as  \"sto_live_path\"."
        )
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def normalize_handle(raw: str) -> str:
    return raw.strip().lstrip("@").split()[0].lower() if raw.strip() else ""


def resolve_local_captain(cfg: dict[str, Any]) -> tuple[str, str]:
    """
    Returns (character_name, handle).
    Prefer STO's Login.Character so any viewer / any account just works.
    """
    log_path = cfg.get("log_path") or ""
    character = str(cfg.get("player_character") or "").strip()
    auto_char = read_login_character(log_path=log_path)
    if auto_char:
        character = auto_char

    handle = normalize_handle(str(cfg.get("player_handle", "")))
    if character and log_path:
        inferred = infer_handle_from_log(log_path, character)
        if inferred:
            handle = inferred

    return character, handle


def parse_timestamp(raw: str) -> float | None:
    """STO timestamps look like 26:09:28:20:00:00.0 (YY:MM:DD:HH:MM:SS.f)."""
    try:
        head = raw.split("::", 1)[0].strip()
        parts = head.split(":")
        if len(parts) < 6:
            return None
        year = 2000 + int(parts[0])
        month = int(parts[1])
        day = int(parts[2])
        hour = int(parts[3])
        minute = int(parts[4])
        sec_parts = parts[5].split(".")
        second = int(sec_parts[0])
        micro = int((sec_parts[1] + "000000")[:6]) if len(sec_parts) > 1 else 0
        dt = datetime(year, month, day, hour, minute, second, micro, tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, IndexError):
        return None


YOUR_SHIP = "Your ship"
BIG_DOG_LIMIT = 10


def compiled_source_name(label: str) -> str:
    """
    Roll an individual LOG label up to the craft that dealt it.
    Pets already show as 'Craft · ability' (hellbore procs included).
    Ship weapons and ship procs have no craft prefix — those are Your ship.
    """
    text = (label or "").strip() or "Unknown"
    if " · " in text:
        head = text.split(" · ", 1)[0].strip()
        if head:
            return head
    return YOUR_SHIP


def _ranked_rows(
    stats: dict[str, dict[str, float]],
    total: float,
    run_time: float,
) -> list[dict[str, Any]]:
    ranked = sorted(stats.items(), key=lambda item: float(item[1].get("damage") or 0), reverse=True)
    rows: list[dict[str, Any]] = []
    for i, (name, bucket) in enumerate(ranked, start=1):
        dmg = float(bucket.get("damage") or 0)
        hits = int(bucket.get("hits") or 0)
        crits = int(bucket.get("crits") or 0)
        pct = (100.0 * dmg / total) if total > 0 else 0.0
        avg = (dmg / hits) if hits > 0 else 0.0
        crit_pct = (100.0 * crits / hits) if hits > 0 else 0.0
        source_dps = (dmg / run_time) if run_time > 0 else 0.0
        rows.append(
            {
                "rank": i,
                "name": name,
                "damage": dmg,
                "dps": source_dps,
                "pct": pct,
                "hits": hits,
                "avg": avg,
                "crit_pct": crit_pct,
                "bar": int(round(pct / 2.5)),
            }
        )
    return rows


def compile_big_dogs(
    stats: dict[str, dict[str, float]],
    total: float,
    run_time: float,
    limit: int | None = BIG_DOG_LIMIT,
) -> list[dict[str, Any]]:
    """Compiled crafts: every ability and proc that craft dealt, totaled."""
    bags: dict[str, dict[str, float]] = {}
    for name, bucket in stats.items():
        group = compiled_source_name(name)
        bag = bags.setdefault(group, {"damage": 0.0, "hits": 0.0, "crits": 0.0})
        bag["damage"] += float(bucket.get("damage") or 0)
        bag["hits"] += float(bucket.get("hits") or 0)
        bag["crits"] += float(bucket.get("crits") or 0)
    rows = _ranked_rows(bags, total, run_time)
    if limit is None:
        return rows
    return rows[: max(1, int(limit))]


def ability_piece_name(label: str) -> str:
    """Child row under a craft: just the ability or proc, not the craft name again."""
    text = (label or "").strip() or "Unknown"
    if " · " in text:
        tail = text.split(" · ", 1)[1].strip()
        if tail:
            return tail
    return text


def format_dps(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if value >= 10_000:
        return f"{value / 1_000:.1f}K"
    if value >= 1_000:
        return f"{value / 1_000:.2f}K"
    return f"{value:.0f}"


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


class CombatState:
    """Solo-only combat stats for the local captain (character and/or @handle)."""

    def __init__(
        self,
        character_name: str = "",
        player_handle: str = "",
        idle_reset_seconds: float = 20,
        spike_window_seconds: float = 5,
    ) -> None:
        character = character_name.strip()
        handle = normalize_handle(player_handle)
        if not character and not handle:
            raise ValueError("Need local character name or @handle")
        self.lock = threading.Lock()
        self.character_name = character
        self.character_key = character.lower()
        self.player_handle = handle
        self.idle_reset_seconds = idle_reset_seconds
        self.spike_window_seconds = max(1.0, float(spike_window_seconds))
        self.hits: deque[tuple[float, float]] = deque()
        self.reset_locked(clear_session=True)

    def _who(self) -> str:
        if self.character_name and self.player_handle:
            return f"{self.character_name}@{self.player_handle}"
        if self.character_name:
            return self.character_name
        return f"@{self.player_handle}"

    def reset_locked(self, clear_session: bool = False) -> None:
        self.damage = 0.0
        self.combat_start: float | None = None
        self.combat_end: float | None = None
        self.last_hit_wall: float | None = None
        self.active = False
        self.player_label = self._who()
        self.hits.clear()
        self.status = f"Solo · {self._who()} · waiting…"
        if clear_session:
            self.peak_spike = 0.0
            self.session_damage = 0.0
            self.session_start: float | None = None
            self.session_wall_start: float | None = None
            self.sustained_frozen = False
            self.frozen_sustained_dps = 0.0
            self.frozen_sustained_time = 0.0
            self.ability_damage: dict[str, float] = {}
            self.top_ability = ""
            self.top_ability_damage = 0.0
            self.run_ability_stats: dict[str, dict[str, float]] = {}
            self.fight_ability_stats: dict[str, dict[str, float]] = {}
            self.run_events: deque[dict[str, Any]] = deque(maxlen=12000)
            self.fight_events: deque[dict[str, Any]] = deque(maxlen=6000)
            self.postmortem_events: list[dict[str, Any]] = []
            self.postmortem_stats: dict[str, dict[str, float]] = {}
            self.postmortem_meta: dict[str, Any] = {}
            self.postmortem_title = ""

    def soft_reset_combat(
        self,
        archive: bool = False,
        label: str = "Last fight",
        end_run: bool = False,
    ) -> None:
        """End the engagement — keep Best spike + top ability through death / idle."""
        if archive:
            # Prefer whole-run stats so pets + ship both show in LOG
            run_stats = dict(getattr(self, "run_ability_stats", {}) or {})
            fight_stats = dict(getattr(self, "fight_ability_stats", {}) or {})
            run_ev = list(getattr(self, "run_events", []) or [])
            fight_ev = list(getattr(self, "fight_events", []) or [])
            self._archive_breakdown(run_stats or fight_stats, run_ev or fight_ev, label)
            if hasattr(self, "fight_events"):
                self.fight_events.clear()
            if hasattr(self, "fight_ability_stats"):
                self.fight_ability_stats.clear()
        # Idle / dock — freeze Sustained + Run so the clock stops in space dock
        if end_run and not getattr(self, "sustained_frozen", False):
            wall_start = getattr(self, "session_wall_start", None)
            if wall_start is not None and self.session_damage > 0:
                elapsed = max(time.time() - wall_start, 0.001)
                self.frozen_sustained_dps = self.session_damage / elapsed
                self.frozen_sustained_time = elapsed
                self.sustained_frozen = True
        self.damage = 0.0
        self.combat_start = None
        self.combat_end = None
        # peak_spike intentionally kept
        self.active = False
        self.hits.clear()
        self.status = f"Solo · {self._who()} · waiting…"

    def archive_for_log(self) -> None:
        """LOG button — snapshot current run even if still 'active'."""
        with self.lock:
            run_stats = dict(getattr(self, "run_ability_stats", {}) or {})
            fight_stats = dict(getattr(self, "fight_ability_stats", {}) or {})
            run_ev = list(getattr(self, "run_events", []) or [])
            fight_ev = list(getattr(self, "fight_events", []) or [])
            if not run_stats and not fight_stats and not run_ev and not fight_ev:
                return
            label = "Live run" if self.active else "Last fight"
            self._archive_breakdown(run_stats or fight_stats, run_ev or fight_ev, label)

    def _archive_breakdown(
        self,
        stats: dict[str, dict[str, float]],
        events: list[dict[str, Any]],
        label: str,
    ) -> None:
        """Freeze a ranked damage-source snapshot for the LOG viewer."""
        if not stats and not events:
            return
        if not stats and events:
            stats = {}
            for ev in events:
                name = (ev.get("ability") or "?").strip() or "?"
                bucket = stats.setdefault(name, {"damage": 0.0, "hits": 0.0, "crits": 0.0})
                bucket["damage"] += float(ev.get("damage") or 0)
                bucket["hits"] += 1
                if ev.get("crit"):
                    bucket["crits"] += 1

        total = sum(float(v.get("damage") or 0) for v in stats.values())
        hits = int(sum(float(v.get("hits") or 0) for v in stats.values()))
        sust_dps = 0.0
        sust_time = 0.0
        if getattr(self, "sustained_frozen", False) and self.frozen_sustained_dps > 0:
            sust_dps = float(self.frozen_sustained_dps)
            sust_time = float(getattr(self, "frozen_sustained_time", 0.0) or 0.0)
        elif self.session_wall_start and self.session_damage > 0:
            sust_time = max(time.time() - self.session_wall_start, 0.001)
            sust_dps = self.session_damage / sust_time

        top_name = ""
        top_dmg = 0.0
        for name, bucket in stats.items():
            dmg = float(bucket.get("damage") or 0)
            if dmg > top_dmg:
                top_dmg = dmg
                top_name = name

        self.postmortem_stats = {k: dict(v) for k, v in stats.items()}
        self.postmortem_events = events[-4000:] if events else []
        self.postmortem_meta = {
            "label": label,
            "total_damage": total,
            "hits": hits,
            "sources": len(stats),
            "sustained_dps": sust_dps,
            "sustained_time": sust_time,
            "peak_spike": float(getattr(self, "peak_spike", 0.0) or 0.0),
            "top_source": top_name,
            "top_damage": top_dmg,
            "player": self._who(),
        }
        bits = [label, format_dps(total)]
        if hits:
            bits.append(f"{hits} hits")
        if sust_dps > 0:
            bits.append(f"Sustained {format_dps(sust_dps)}")
        self.postmortem_title = " · ".join(bits)
        print(f"[log] Post-mortem ready · {len(stats)} sources · {format_dps(total)} · {label}")

    def freeze_sustained_for_warp(self) -> None:
        """
        Warp / map transfer — lock Sustained so loading downtime doesn't dilute the run.
        Next damage after landing starts a fresh Sustained window.
        """
        with self.lock:
            if getattr(self, "sustained_frozen", False):
                self.soft_reset_combat()
                return
            wall_start = getattr(self, "session_wall_start", None)
            if wall_start is not None and self.session_damage > 0:
                elapsed = max(time.time() - wall_start, 0.001)
                self.frozen_sustained_dps = self.session_damage / elapsed
                self.frozen_sustained_time = elapsed
                self.sustained_frozen = True
                print(
                    f"[sustained] Frozen at warp · {format_dps(self.frozen_sustained_dps)} "
                    f"over {format_duration(elapsed)}"
                )
            run_stats = dict(getattr(self, "run_ability_stats", {}) or {})
            fight_stats = dict(getattr(self, "fight_ability_stats", {}) or {})
            run = list(getattr(self, "run_events", []) or [])
            fight = list(getattr(self, "fight_events", []) or [])
            self._archive_breakdown(run_stats or fight_stats, run or fight, "Warp-out run")
            if hasattr(self, "run_events"):
                self.run_events.clear()
            if hasattr(self, "fight_events"):
                self.fight_events.clear()
            if hasattr(self, "run_ability_stats"):
                self.run_ability_stats.clear()
            if hasattr(self, "fight_ability_stats"):
                self.fight_ability_stats.clear()
            self.soft_reset_combat()

    def hard_reset(self) -> None:
        with self.lock:
            self.reset_locked(clear_session=True)

    def clear_postmortem(self) -> None:
        with self.lock:
            self.postmortem_events = []
            self.postmortem_stats = {}
            self.postmortem_meta = {}
            self.postmortem_title = ""
            if hasattr(self, "run_events"):
                self.run_events.clear()
            if hasattr(self, "fight_events"):
                self.fight_events.clear()
            if hasattr(self, "run_ability_stats"):
                self.run_ability_stats.clear()
            if hasattr(self, "fight_ability_stats"):
                self.fight_ability_stats.clear()

    def postmortem_report(self) -> dict[str, Any]:
        """Structured damage-source ranking for the LOG viewer / clipboard."""
        with self.lock:
            title = self.postmortem_title or "Post-mortem"
            stats = {k: dict(v) for k, v in (getattr(self, "postmortem_stats", {}) or {}).items()}
            meta = dict(getattr(self, "postmortem_meta", {}) or {})
            active = bool(self.active)

        if not stats:
            msg = (
                "Still fighting — open LOG after the pull ends or you warp out."
                if active
                else "Nothing archived yet. Finish a pull or warp out, then open LOG."
            )
            return {
                "title": title,
                "empty": True,
                "message": msg,
                "summary": {},
                "big_dogs": [],
                "rows": [],
                "copy_text": msg,
            }

        total = float(meta.get("total_damage") or sum(float(v.get("damage") or 0) for v in stats.values()))
        # Same run clock as Sustained — per-source DPS = that ability's damage / fight time
        run_time = float(meta.get("sustained_time") or 0)
        if run_time <= 0 and float(meta.get("sustained_dps") or 0) > 0 and total > 0:
            run_time = total / float(meta.get("sustained_dps") or 1)
        rows = _ranked_rows(stats, total, run_time)
        # Every craft, ranked. The clean view is the collapsed list; click opens the pieces.
        big_dogs = compile_big_dogs(stats, total, run_time, limit=None)
        for dog in big_dogs:
            kids: list[dict[str, Any]] = []
            for row in rows:
                if compiled_source_name(str(row.get("name") or "")) != dog["name"]:
                    continue
                child = dict(row)
                child["name"] = ability_piece_name(str(row.get("name") or ""))
                kids.append(child)
            for i, child in enumerate(kids, start=1):
                child["rank"] = i
            dog["children"] = kids

        summary = {
            "total_damage": total,
            "hits": int(meta.get("hits") or sum(r["hits"] for r in rows)),
            "sources": int(meta.get("sources") or len(rows)),
            "sustained_dps": float(meta.get("sustained_dps") or 0),
            "sustained_time": run_time,
            "peak_spike": float(meta.get("peak_spike") or 0),
            "top_source": str(meta.get("top_source") or (rows[0]["name"] if rows else "")),
            "top_pct": float(rows[0]["pct"]) if rows else 0.0,
            "top_dps": float(rows[0]["dps"]) if rows else 0.0,
            "player": str(meta.get("player") or ""),
            "label": str(meta.get("label") or ""),
        }

        header = (
            f"{'#':<3} {'Damage Source':<34} {'Damage':>10} {'DPS':>10} "
            f"{'%':>7} {'Hits':>7} {'Avg':>9} {'Crit%':>7}"
        )

        def _copy_row(row: dict[str, Any]) -> str:
            short = row["name"] if len(row["name"]) <= 34 else row["name"][:33] + "…"
            dps_text = format_dps(row["dps"]) if row["dps"] > 0 else "—"
            return (
                f"{row['rank']:<3} {short:<34} {format_dps(row['damage']):>10} "
                f"{dps_text:>10} {row['pct']:6.1f}% {row['hits']:7d} "
                f"{format_dps(row['avg']):>9} {row['crit_pct']:6.1f}%"
            )

        copy_lines = [
            f"Carrier Command · {summary['player'] or 'captain'}",
            title,
            (
                f"Total {format_dps(total)}  ·  "
                f"Sustained {format_dps(summary['sustained_dps'])}  ·  "
                f"Best {format_dps(summary['peak_spike'])}  ·  "
                f"{summary['hits']} hits  ·  {summary['sources']} sources"
            ),
            "",
            "BIG DOGS — compiled crafts. Pieces under each craft are its abilities and procs.",
            header,
        ]
        for row in big_dogs:
            copy_lines.append(_copy_row(row))
            for child in row.get("children") or []:
                short = child["name"] if len(child["name"]) <= 42 else child["name"][:41] + "…"
                dps_text = format_dps(child["dps"]) if child["dps"] > 0 else "—"
                copy_lines.append(
                    f"    {short:<42} {format_dps(child['damage']):>10} "
                    f"{dps_text:>10} {child['pct']:6.1f}% {child['hits']:7d} "
                    f"{format_dps(child['avg']):>9} {child['crit_pct']:6.1f}%"
                )
        copy_lines.append("")
        copy_lines.append(
            "Each craft total is the sum of the pieces under it · "
            "DPS = damage ÷ run clock · solo captain only"
        )

        return {
            "title": title,
            "empty": False,
            "message": "",
            "summary": summary,
            "big_dogs": big_dogs,
            "rows": rows,
            "copy_text": "\n".join(copy_lines),
        }

    def postmortem_lines(self) -> tuple[str, list[str]]:
        report = self.postmortem_report()
        if report["empty"]:
            return report["title"], [report["message"]]
        return report["title"], report["copy_text"].splitlines()

    def _handle_from_id(self, attacker_id: str) -> str:
        match = HANDLE_RE.search(attacker_id)
        return match.group(1).lower() if match else ""

    def _label_from_id(self, attacker_id: str) -> str:
        inner = attacker_id[2:-1] if attacker_id.startswith("P[") and attacker_id.endswith("]") else attacker_id
        if " " in inner:
            return inner.split(" ", 1)[1]
        return inner

    def _character_from_id(self, attacker_id: str) -> str:
        label = self._label_from_id(attacker_id)
        if "@" in label:
            return label.split("@", 1)[0]
        return label

    def _is_captain(self, attacker_id: str) -> bool:
        if not attacker_id.startswith("P["):
            return False
        # Prefer character name from STO Login.Character — correct for any local player
        if self.character_key:
            return self._character_from_id(attacker_id).lower() == self.character_key
        return self._handle_from_id(attacker_id) == self.player_handle

    def _damage_source_label(self, ability: str, source_name: str, source_id: str) -> str:
        """Pets/hangar keep their name so TOP / LOG show pet · ability."""
        src = (source_name or "").strip()
        sid = (source_id or "").strip()
        if src and src not in ("*", "") and sid.startswith("C["):
            return f"{src} · {ability}"
        return ability

    def _prune_hits(self, now_ts: float) -> None:
        cutoff = now_ts - self.spike_window_seconds
        while self.hits and self.hits[0][0] < cutoff:
            self.hits.popleft()

    def _spike_dps(self, now_ts: float | None = None) -> float:
        if not self.hits:
            return 0.0
        ref = now_ts if now_ts is not None else self.hits[-1][0]
        self._prune_hits(ref)
        if not self.hits:
            return 0.0
        total = sum(dmg for _, dmg in self.hits)
        # Use full window once filled; otherwise use elapsed inside the window
        span = max(ref - self.hits[0][0], 0.25)
        span = min(span, self.spike_window_seconds)
        if len(self.hits) >= 2 and (ref - self.hits[0][0]) >= self.spike_window_seconds * 0.9:
            span = self.spike_window_seconds
        return total / max(span, 0.25)

    def ingest_line(self, line: str) -> None:
        line = line.strip()
        if not line or "," not in line:
            return
        parts = line.split(",")
        if len(parts) != 12:
            return

        ts = parse_timestamp(parts[0])
        if ts is None:
            return

        attacker_id = parts[1]
        source_name = (parts[2] or "").strip()
        source_id = parts[3]
        target_id = parts[5]
        ability = (parts[6] or "").strip() or "Unknown"
        damage_type = parts[8]
        flags = parts[9]
        try:
            magnitude = float(parts[10])
            magnitude2 = float(parts[11])
        except ValueError:
            return

        # Hard solo gate — captain ship + hangar pets (same P[…] ownership)
        if not self._is_captain(attacker_id):
            return

        is_shield = damage_type == "Shield"
        is_heal = (is_shield and magnitude < 0 and magnitude2 >= 0) or (
            damage_type == "HitPoints" and magnitude < 0
        )
        if source_id == "*" and target_id == "*":
            return
        if attacker_id == target_id:
            return
        if is_heal:
            return
        if target_id == "*":
            return
        if "Miss" in flags and abs(magnitude) == 0:
            return

        dealt = abs(magnitude)
        if dealt <= 0:
            return

        source_label = self._damage_source_label(ability, source_name, source_id)

        with self.lock:
            if not hasattr(self, "ability_damage"):
                self.ability_damage = {}
                self.top_ability = ""
                self.top_ability_damage = 0.0

            now = time.time()
            if (
                self.last_hit_wall is not None
                and self.combat_start is not None
                and (now - self.last_hit_wall) >= self.idle_reset_seconds
            ):
                self.soft_reset_combat(archive=True, label="Last fight", end_run=True)

            label = self._label_from_id(attacker_id)
            self.player_label = label
            inferred = self._handle_from_id(attacker_id)
            if inferred and not self.player_handle:
                self.player_handle = inferred

            # After a run freeze (idle/dock), first new hit starts a fresh Sustained/Run
            if getattr(self, "sustained_frozen", False):
                self.sustained_frozen = False
                self.frozen_sustained_dps = 0.0
                self.frozen_sustained_time = 0.0
                self.session_damage = 0.0
                self.session_start = ts
                self.session_wall_start = now
                self.ability_damage = {}
                self.top_ability = ""
                self.top_ability_damage = 0.0
                self.run_events = getattr(self, "run_events", None) or deque(maxlen=12000)
                self.run_events.clear()
                self.fight_events = getattr(self, "fight_events", None) or deque(maxlen=6000)
                self.fight_events.clear()
                self.run_ability_stats = {}
                self.fight_ability_stats = {}

            if self.combat_start is None:
                self.combat_start = ts
                self.active = True
                self.status = f"Solo · {self._who()}"
            if self.session_start is None:
                self.session_start = ts
            if getattr(self, "session_wall_start", None) is None:
                self.session_wall_start = now

            self.combat_end = ts
            self.last_hit_wall = now
            self.damage += dealt
            self.session_damage += dealt
            self.hits.append((ts, dealt))
            spike = self._spike_dps(ts)
            if spike > self.peak_spike:
                self.peak_spike = spike

            self.ability_damage[source_label] = self.ability_damage.get(source_label, 0.0) + dealt
            if self.ability_damage[source_label] > self.top_ability_damage:
                self.top_ability_damage = self.ability_damage[source_label]
                self.top_ability = source_label

            is_crit = "Critical" in (flags or "")
            if not hasattr(self, "run_ability_stats"):
                self.run_ability_stats = {}
            if not hasattr(self, "fight_ability_stats"):
                self.fight_ability_stats = {}
            for bag in (self.run_ability_stats, self.fight_ability_stats):
                bucket = bag.setdefault(source_label, {"damage": 0.0, "hits": 0.0, "crits": 0.0})
                bucket["damage"] += dealt
                bucket["hits"] += 1
                if is_crit:
                    bucket["crits"] += 1

            if not hasattr(self, "run_events"):
                self.run_events = deque(maxlen=12000)
            if not hasattr(self, "fight_events"):
                self.fight_events = deque(maxlen=6000)
            # Compact clock from combat-log timestamp tail (HH:MM:SS)
            time_text = ""
            try:
                head = parts[0].split("::", 1)[0]
                bits = head.split(":")
                if len(bits) >= 6:
                    time_text = f"{bits[3]}:{bits[4]}:{bits[5][:3]}"
            except Exception:
                time_text = ""
            target_name = (parts[4] or "").strip() or "?"
            ev = {
                "time_text": time_text,
                "ability": source_label,
                "target": target_name,
                "damage": dealt,
                "crit": is_crit,
            }
            self.run_events.append(ev)
            self.fight_events.append(ev)

    def tick_idle(self) -> None:
        with self.lock:
            if self.last_hit_wall is None:
                self.active = False
                return
            # Even if combat_start already cleared, freeze a runaway Run clock
            idle_for = time.time() - self.last_hit_wall
            if idle_for < self.idle_reset_seconds:
                return
            if self.combat_start is not None:
                self.soft_reset_combat(archive=True, label="Last fight", end_run=True)
            elif not getattr(self, "sustained_frozen", False) and self.session_damage > 0:
                # Fight already soft-cleared but Run was still climbing — stop it
                self.soft_reset_combat(archive=True, label="Last fight", end_run=True)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            combat_time = 0.0
            fight_dps = 0.0
            if self.combat_start is not None and self.combat_end is not None:
                combat_time = max(self.combat_end - self.combat_start, 0.0)
                if combat_time > 0:
                    fight_dps = self.damage / combat_time

            # LIVE must die with wall-clock silence — log timestamps alone freeze the spike
            spike = 0.0
            last_wall = getattr(self, "last_hit_wall", None)
            if self.combat_end and last_wall is not None:
                if (time.time() - last_wall) <= self.spike_window_seconds:
                    spike = self._spike_dps(self.combat_end)

            # Sustained / Run — freeze after idle so dock doesn't keep the clock climbing
            sustained = 0.0
            sustained_time = 0.0
            sustained_frozen = bool(getattr(self, "sustained_frozen", False))
            if sustained_frozen:
                sustained = float(getattr(self, "frozen_sustained_dps", 0.0) or 0.0)
                sustained_time = float(getattr(self, "frozen_sustained_time", 0.0) or 0.0)
            else:
                wall_start = getattr(self, "session_wall_start", None)
                if wall_start is not None and self.session_damage > 0:
                    sustained_time = max(time.time() - wall_start, 0.001)
                    sustained = self.session_damage / sustained_time

            show = self.combat_start is not None
            top_name = getattr(self, "top_ability", "") or ""
            top_dmg = float(getattr(self, "top_ability_damage", 0.0) or 0.0)
            sust_label = format_dps(sustained) if sustained > 0 else "—"
            if sustained_frozen and sustained > 0:
                sust_label = f"{sust_label}*"
            return {
                "mode": "solo",
                "active": self.active,
                "status": self.status,
                "player": self.player_label or self._who(),
                "character": self.character_name,
                "handle": self.player_handle,
                # Big number = short-window spike DPS (what the camera should react to)
                "dps": spike if show else 0.0,
                "dps_text": format_dps(spike) if show and spike > 0 else "—",
                "spike_window": self.spike_window_seconds,
                "fight_dps": fight_dps,
                "fight_text": format_dps(fight_dps) if show else "—",
                # Best persists across death / idle until hard reset
                "peak_dps": self.peak_spike,
                "peak_text": format_dps(self.peak_spike) if self.peak_spike else "—",
                "damage": self.damage,
                "damage_text": format_dps(self.damage) if self.damage else "—",
                "combat_time": combat_time,
                "combat_time_text": format_duration(combat_time) if show else "0:00",
                "sustained_dps": sustained,
                "sustained_text": sust_label,
                "sustained_frozen": sustained_frozen,
                "sustained_time": sustained_time,
                "sustained_time_text": format_duration(sustained_time) if sustained_time > 0 else "0:00",
                "session_dps": sustained,
                "session_dps_text": sust_label,
                "session_damage": self.session_damage,
                "top_ability": top_name,
                "top_ability_damage": top_dmg,
                "top_ability_text": top_name if top_name else "—",
                "top_ability_dmg_text": format_dps(top_dmg) if top_dmg else "—",
                "updated": time.time(),
            }


class LogTailer(threading.Thread):
    def __init__(self, path: str, state: CombatState) -> None:
        super().__init__(daemon=True)
        self.path = find_log_path() or path
        self.state = state
        self._stop = threading.Event()
        self._last_switch_check = 0.0

    def stop(self) -> None:
        self._stop.set()

    def _maybe_follow_newer_log(self) -> bool:
        """
        If STO rotated combatlog_*.log, hop to the newest file.
        Returns True when path changed — caller MUST reopen the handle.
        (Morning bug: path updated but old handle kept reading a dead file.)
        """
        now = time.time()
        if now - self._last_switch_check < 1.5:
            return False
        self._last_switch_check = now
        newest = find_log_path()
        if newest and newest != self.path:
            self.path = newest
            print(f"[tail] Switched to live log:\n       {self.path}")
            return True
        return False

    def run(self) -> None:
        print(f"[tail] Watching:\n       {self.path or '(waiting for combatlog_*.log)'}")
        while not self._stop.is_set():
            self._maybe_follow_newer_log()
            if not self.path or not Path(self.path).is_file():
                newest = find_log_path()
                if newest:
                    self.path = newest
                    print(f"[tail] Found combat log:\n       {self.path}")
                else:
                    time.sleep(1.0)
                    continue
            try:
                # Binary + explicit EOF seek — catch STO flushes immediately, no text buffer lag
                with open(self.path, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    opened_path = self.path
                    pending = b""
                    while not self._stop.is_set():
                        if self._maybe_follow_newer_log() or self.path != opened_path:
                            break
                        chunk = fh.read(256 * 1024)
                        if chunk:
                            pending += chunk
                            while b"\n" in pending:
                                raw, pending = pending.split(b"\n", 1)
                                line = raw.decode("utf-8", errors="replace")
                                self.state.ingest_line(line)
                            continue
                        self.state.tick_idle()
                        try:
                            if fh.tell() > os.path.getsize(opened_path):
                                break
                        except OSError:
                            break
                        time.sleep(0.05)
            except FileNotFoundError:
                print("[wait] Combat log not found yet — start STO logging (/CombatLog 1)")
                time.sleep(2)
            except OSError as exc:
                print(f"[err] Log read failed: {exc}")
                time.sleep(2)


def run_float_window(state: CombatState, cfg: dict[str, Any], on_close: Callable[[], None]) -> None:
    """
    Always-on-top desktop chip you can drag over the game.
    Requires STO in Borderless Window (exclusive Fullscreen blocks overlays).
    Stays solid like an addon — optional FADE button for glass if you want it.
    """
    import tkinter as tk
    from tkinter import font as tkfont

    SOLID = "#0b0d12"
    ALPHA_ACTIVE = 0.94
    ALPHA_FADED = 0.34  # optional glass when user hits FADE
    CANVAS_W, CANVAS_H = 210, 168

    root = tk.Tk()
    root.title("Carrier Command · DPS")
    root.attributes("-topmost", True)
    root.overrideredirect(True)
    root.configure(bg=SOLID)
    try:
        root.attributes("-alpha", ALPHA_ACTIVE)
    except tk.TclError:
        pass

    width, height = 258, 198
    x = int(cfg.get("float_x", 40))
    y = int(cfg.get("float_y", 80))
    root.geometry(f"{width}x{height}+{x}+{y}")

    frame = tk.Frame(root, bg=SOLID, highlightbackground="#f0a830", highlightthickness=1)
    frame.pack(fill="both", expand=True)

    drag_state = {
        "x": 0,
        "y": 0,
        "locked": False,
        "moved": False,
        "dragging": False,
        "did_move": False,
        "faded": bool(cfg.get("float_faded", False)),
    }
    strobe = {"left": 0, "best": 0.0, "peak_fill": "#fff3c4"}
    paint: dict[str, Any] = {}

    font_kicker = tkfont.Font(family="Segoe UI", size=7, weight="bold")
    font_peak = tkfont.Font(family="Segoe UI", size=22, weight="bold")
    font_live = tkfont.Font(family="Segoe UI", size=13, weight="bold")
    font_top = tkfont.Font(family="Segoe UI", size=9, weight="bold")
    font_meta = tkfont.Font(family="Segoe UI", size=8)
    font_player = tkfont.Font(family="Segoe UI", size=7)

    def save_pos() -> None:
        cfg["float_x"] = root.winfo_x()
        cfg["float_y"] = root.winfo_y()
        cfg["float_faded"] = bool(drag_state["faded"])
        save_config(cfg)

    def clean_val(raw: Any) -> str:
        text = str(raw or "").strip()
        if text in ("", "—", "-", "–", "0", "0:00"):
            return ""
        return text

    def draw_text(
        canvas: Any,
        x: int,
        y: int,
        text: str,
        fill: str,
        font: Any,
        anchor: str = "nw",
    ) -> list[int]:
        if not text:
            return []
        # Soft shadow on the glass — no chromakey, no magenta fringe
        shadow = canvas.create_text(
            x + 1, y + 1, text=text, fill="#000000", font=font, anchor=anchor
        )
        main = canvas.create_text(x, y, text=text, fill=fill, font=font, anchor=anchor)
        return [shadow, main]

    def set_group_text(key: str, text: str, fill: str, font: Any, x: int, y: int) -> None:
        canvas = paint["canvas"]
        old = paint.get(key) or []
        for item in old:
            canvas.delete(item)
        paint[key] = draw_text(canvas, x, y, text, fill, font)

    def redraw_stats(snap: dict[str, Any] | None = None) -> None:
        snap = snap or state.snapshot()
        peak_fill = strobe["peak_fill"]
        live_label = f"LIVE · {int(snap.get('spike_window', 5))}S"

        peak_v = clean_val(snap.get("peak_text"))
        live_v = clean_val(snap.get("dps_text"))
        sust_v = clean_val(snap.get("sustained_text"))
        fight_v = clean_val(snap.get("fight_text"))
        run_t = clean_val(snap.get("sustained_time_text")) or "0:00"

        top_name = snap.get("top_ability_text") or ""
        top_dmg = clean_val(snap.get("top_ability_dmg_text"))
        if top_name and top_name not in ("—", "-", "–"):
            short = top_name if len(top_name) <= 24 else top_name[:23] + "…"
            top_line = f"{short}  ·  {top_dmg}" if top_dmg else short
        else:
            top_line = ""

        # Always show captain — don't bury it under CombatLog status flash
        player_line = str(snap.get("player") or "")
        if not player_line:
            who = str(snap.get("character") or "")
            handle = str(snap.get("handle") or "")
            player_line = f"{who}@{handle}" if who and handle else (who or handle)

        set_group_text("peak_k", "BEST", "#7ec8d8", font_kicker, 10, 4)
        set_group_text("peak_v", peak_v, peak_fill, font_peak, 10, 16)
        set_group_text("live_k", live_label, "#f0a830", font_kicker, 10, 46)
        set_group_text("live_v", live_v, "#fff8e8", font_live, 10, 58)
        set_group_text("sust_k", "SUSTAINED", "#9ad0a8", font_kicker, 10, 82)
        set_group_text("sust_v", sust_v, "#d8ffe3", font_live, 10, 94)
        set_group_text("top_k", "TOP", "#7ec8d8", font_kicker, 10, 118)
        set_group_text("top_v", top_line, "#ffffff", font_top, 10, 130)
        meta = f"Run {run_t}"
        if fight_v:
            meta += f"   Fight {fight_v}"
        set_group_text("meta", meta, "#c5ced8", font_meta, 10, 148)
        set_group_text("player", player_line, "#9aa3ad", font_player, 10, 162)

    def apply_fade_look() -> None:
        """Solid addon by default; optional glass only when FADE is on."""
        canvas = paint.get("canvas")
        if canvas is None:
            return
        try:
            root.attributes("-transparentcolor", "")
        except tk.TclError:
            pass
        root.configure(bg=SOLID)
        canvas.configure(bg=SOLID)
        faded = bool(drag_state["faded"])
        if faded:
            frame.configure(bg=SOLID, highlightthickness=1, highlightbackground="#5a4a28")
            alpha = ALPHA_FADED
        else:
            frame.configure(bg=SOLID, highlightthickness=1, highlightbackground="#f0a830")
            alpha = ALPHA_ACTIVE
        try:
            if not transition_should_hide():
                root.attributes("-alpha", alpha)
        except tk.TclError:
            pass
        fade_btn.configure(
            text="FADED" if faded else "FADE",
            fg="#f0a830" if faded else "#9aa3ad",
        )
        redraw_stats()

    def start_drag(event: Any) -> None:
        if drag_state["locked"]:
            return
        drag_state["dragging"] = True
        drag_state["did_move"] = False
        drag_state["x"] = event.x_root - root.winfo_x()
        drag_state["y"] = event.y_root - root.winfo_y()
        # Keep mouse events even if the cursor drifts over the game
        try:
            root.grab_set_global()
        except tk.TclError:
            try:
                root.grab_set()
            except tk.TclError:
                pass

    def do_drag(event: Any) -> None:
        if drag_state["locked"] or not drag_state["dragging"]:
            return
        nx = event.x_root - drag_state["x"]
        ny = event.y_root - drag_state["y"]
        if abs(nx - root.winfo_x()) > 0 or abs(ny - root.winfo_y()) > 0:
            drag_state["did_move"] = True
            drag_state["moved"] = True
        root.geometry(f"+{nx}+{ny}")

    def end_drag(_event: Any = None) -> None:
        if not drag_state["dragging"]:
            return
        drag_state["dragging"] = False
        try:
            root.grab_release()
        except tk.TclError:
            pass
        if drag_state["did_move"]:
            save_pos()

    header = tk.Frame(frame, bg=SOLID)
    header.pack(fill="x", padx=8, pady=(6, 2))

    title = tk.Label(
        header, text="CARRIER COMMAND", fg="#f0a830", bg=SOLID,
        font=("Segoe UI", 7, "bold"), anchor="w",
    )
    title.pack(side="left")

    lock_btn = tk.Label(
        header, text="LOCK", fg="#9aa3ad", bg=SOLID,
        font=("Segoe UI", 7, "bold"), cursor="hand2",
    )
    lock_btn.pack(side="right")

    fade_btn = tk.Label(
        header, text="FADE", fg="#9aa3ad", bg=SOLID,
        font=("Segoe UI", 7, "bold"), cursor="hand2",
    )
    fade_btn.pack(side="right", padx=(0, 6))

    log_btn = tk.Label(
        header, text="LOG", fg="#7ec8d8", bg=SOLID,
        font=("Segoe UI", 7, "bold"), cursor="hand2",
    )
    log_btn.pack(side="right", padx=(0, 6))

    reset_btn = tk.Label(
        header, text="RESET", fg="#c97a7a", bg=SOLID,
        font=("Segoe UI", 7, "bold"), cursor="hand2",
    )
    reset_btn.pack(side="right", padx=(0, 6))

    canvas = tk.Canvas(
        frame,
        width=CANVAS_W,
        height=CANVAS_H,
        bg=SOLID,
        highlightthickness=0,
        bd=0,
    )
    canvas.pack(fill="both", expand=True, padx=6, pady=(0, 6))
    paint["canvas"] = canvas
    paint["log_win"] = None

    def toggle_lock(_event: Any = None) -> None:
        drag_state["locked"] = not drag_state["locked"]
        lock_btn.configure(
            text="LOCKED" if drag_state["locked"] else "LOCK",
            fg="#f0a830" if drag_state["locked"] else "#9aa3ad",
        )
        # Brand stays put — LOCKED only flips the button, not the channel name
        if drag_state["locked"]:
            save_pos()

    def toggle_fade(_event: Any = None) -> None:
        drag_state["faded"] = not drag_state["faded"]
        apply_fade_look()
        save_pos()

    def open_postmortem(_event: Any = None) -> None:
        """Ranked damage-source breakdown — works mid-run or after idle."""
        from tkinter import ttk

        # Always snapshot what we have so LOG isn't blocked by "still fighting"
        try:
            state.archive_for_log()
        except Exception as exc:
            print(f"[warn] LOG snapshot failed: {exc}")

        existing = paint.get("log_win")
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.lift()
                    existing.focus_force()
                    return
            except tk.TclError:
                paint["log_win"] = None

        win = tk.Toplevel(root)
        paint["log_win"] = win
        win.title("Carrier Command · Post-mortem")
        win.configure(bg=SOLID)
        win.attributes("-topmost", True)
        win.geometry("900x780")
        win.minsize(760, 620)

        title_lbl = tk.Label(
            win, text="", fg="#f0a830", bg=SOLID,
            font=("Segoe UI", 11, "bold"), anchor="w",
        )
        title_lbl.pack(fill="x", padx=14, pady=(12, 2))

        summary_lbl = tk.Label(
            win, text="", fg="#c5ced8", bg=SOLID,
            font=("Segoe UI", 9), anchor="w", justify="left",
        )
        summary_lbl.pack(fill="x", padx=14, pady=(0, 2))

        top_lbl = tk.Label(
            win, text="", fg="#7ec8d8", bg=SOLID,
            font=("Segoe UI", 9, "bold"), anchor="w",
        )
        top_lbl.pack(fill="x", padx=14, pady=(0, 8))

        style = ttk.Style(win)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Post.Treeview",
            background="#12151c",
            foreground="#e8eef4",
            fieldbackground="#12151c",
            borderwidth=0,
            rowheight=26,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Post.Treeview.Heading",
            background="#1c222c",
            foreground="#f0a830",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
        )
        style.map(
            "Post.Treeview",
            background=[("selected", "#2a3340")],
            foreground=[("selected", "#ffffff")],
        )

        # Pin the button row to the bottom first so the table cannot shove Copy off the window.
        bar = tk.Frame(win, bg=SOLID)
        bar.pack(side="bottom", fill="x", padx=14, pady=(0, 12))

        status_lbl = tk.Label(
            win, text="", fg="#9aa3ad", bg=SOLID,
            font=("Segoe UI", 8), anchor="w",
        )
        status_lbl.pack(side="bottom", fill="x", padx=14, pady=(0, 4))

        body = tk.Frame(win, bg=SOLID)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 6))

        cols = ("rank", "source", "damage", "dps", "pct", "hits", "avg", "crit", "share")
        headings = {
            "rank": ("#", 44, "center"),
            "source": ("Damage Source", 240, "w"),
            "damage": ("Damage", 90, "e"),
            "dps": ("DPS", 90, "e"),
            "pct": ("% of Total", 80, "e"),
            "hits": ("Hits", 64, "e"),
            "avg": ("Avg Hit", 80, "e"),
            "crit": ("Crit %", 64, "e"),
            "share": ("Share", 110, "w"),
        }

        def make_tree(parent: Any, height: int, expand: bool) -> ttk.Treeview:
            wrap = tk.Frame(parent, bg=SOLID)
            wrap.pack(fill="both", expand=expand, pady=(0, 8))
            view = ttk.Treeview(
                wrap,
                columns=cols,
                show="tree headings",
                style="Post.Treeview",
                selectmode="browse",
                height=height,
            )
            view.heading("#0", text="")
            view.column("#0", width=28, minwidth=22, stretch=False, anchor="center")
            for key, (label, width, anchor) in headings.items():
                view.heading(key, text=label)
                view.column(key, width=width, minwidth=40, anchor=anchor, stretch=(key == "source"))
            scroll = ttk.Scrollbar(wrap, orient="vertical", command=view.yview)
            view.configure(yscrollcommand=scroll.set)
            view.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")
            view.tag_configure("odd", background="#12151c")
            view.tag_configure("even", background="#171b24")
            view.tag_configure("top1", foreground="#ffd56a")
            view.tag_configure("top2", foreground="#d7dee8")
            view.tag_configure("top3", foreground="#d4a574")
            view.tag_configure("child", foreground="#b7c2ce")
            return view

        tk.Label(
            body, text="BIG DOGS  ·  click a craft to open its abilities and procs · click again to close",
            fg="#f0a830", bg=SOLID, font=("Segoe UI", 9, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, 4))
        dog_tree = make_tree(body, 16, expand=True)
        report_cache: dict[str, Any] = {"copy_text": ""}

        def toggle_dog(event: Any) -> str | None:
            if dog_tree.identify_region(event.x, event.y) == "heading":
                return None
            row_id = dog_tree.identify_row(event.y)
            if not row_id or dog_tree.parent(row_id):
                return None
            element = str(dog_tree.identify_element(event.x, event.y) or "")
            if "indicator" in element:
                return None
            dog_tree.item(row_id, open=not bool(dog_tree.item(row_id, "open")))
            return "break"

        dog_tree.bind("<Button-1>", toggle_dog)

        def refresh_view() -> None:
            report = state.postmortem_report()
            report_cache["copy_text"] = report.get("copy_text") or ""
            title_lbl.configure(text=report.get("title") or "Post-mortem")
            open_names = {
                str(dog_tree.item(iid, "values")[1])
                for iid in dog_tree.get_children("")
                if dog_tree.item(iid, "open") and dog_tree.item(iid, "values")
            }
            dog_tree.delete(*dog_tree.get_children())

            if report.get("empty"):
                summary_lbl.configure(text=report.get("message") or "")
                top_lbl.configure(text="")
                status_lbl.configure(text="Waiting for a finished pull or warp-out.")
                return

            s = report.get("summary") or {}
            summary_lbl.configure(
                text=(
                    f"Total {format_dps(float(s.get('total_damage') or 0))}   ·   "
                    f"Sustained {format_dps(float(s.get('sustained_dps') or 0))}"
                    f" over {format_duration(float(s.get('sustained_time') or 0))}   ·   "
                    f"Best spike {format_dps(float(s.get('peak_spike') or 0))}   ·   "
                    f"{int(s.get('hits') or 0)} hits   ·   "
                    f"{int(s.get('sources') or 0)} sources"
                )
            )
            top_name = str(s.get("top_source") or "")
            if top_name:
                short = top_name if len(top_name) <= 48 else top_name[:47] + "…"
                top_dps = float(s.get("top_dps") or 0)
                dps_bit = f"  ·  {format_dps(top_dps)} DPS" if top_dps > 0 else ""
                top_lbl.configure(
                    text=(
                        f"Top source  ·  {short}  ·  "
                        f"{float(s.get('top_pct') or 0):.1f}% of damage{dps_bit}"
                    )
                )
            else:
                top_lbl.configure(text="")

            def row_values(row: dict[str, Any], rank_text: str) -> tuple[Any, ...]:
                bar_chars = max(1, min(40, int(row.get("bar") or 0))) if row["pct"] > 0 else 0
                share = ("█" * bar_chars) + ("░" * max(0, 20 - bar_chars))
                source_dps = float(row.get("dps") or 0)
                return (
                    rank_text,
                    row["name"],
                    format_dps(float(row["damage"])),
                    format_dps(source_dps) if source_dps > 0 else "—",
                    f"{float(row['pct']):.1f}%",
                    int(row["hits"]),
                    format_dps(float(row["avg"])),
                    f"{float(row['crit_pct']):.1f}%",
                    share,
                )

            for dog in report.get("big_dogs") or []:
                rank = int(dog["rank"])
                tags = ["even" if rank % 2 == 0 else "odd"]
                if rank == 1:
                    tags.append("top1")
                elif rank == 2:
                    tags.append("top2")
                elif rank == 3:
                    tags.append("top3")
                parent = dog_tree.insert(
                    "",
                    "end",
                    values=row_values(dog, str(rank)),
                    open=str(dog["name"]) in open_names,
                    tags=tuple(tags),
                )
                for child in dog.get("children") or []:
                    dog_tree.insert(
                        parent,
                        "end",
                        values=row_values(child, ""),
                        tags=("child",),
                    )
            status_lbl.configure(
                text=(
                    "Click a craft to see where its damage came from · "
                    "DPS = source ÷ run clock · Copy for Discord / YouTube"
                )
            )

        def do_copy() -> None:
            text = report_cache.get("copy_text") or ""
            if not text:
                status_lbl.configure(text="Nothing to copy yet.")
                return
            try:
                win.clipboard_clear()
                win.clipboard_append(text)
                win.update_idletasks()
                status_lbl.configure(text="Copied breakdown to clipboard.")
            except tk.TclError:
                status_lbl.configure(text="Clipboard failed — try again.")

        def do_clear() -> None:
            state.clear_postmortem()
            refresh_view()

        def do_rearm() -> None:
            hotkey = str(cfg.get("combatlog_hotkey", "F11"))

            def _arm() -> None:
                arm_combat_log(hotkey)
                root.after(0, redraw_stats)

            threading.Thread(target=_arm, daemon=True).start()
            status_lbl.configure(text="Re-arming CombatLog…")

        def do_close() -> None:
            paint["log_win"] = None
            win.destroy()

        def mk_btn(parent: Any, label: str, cmd: Any, fg: str = "#e8eef4") -> None:
            tk.Button(
                parent, text=label, command=cmd,
                bg="#1c222c", fg=fg, relief="flat", padx=12, pady=4,
                font=("Segoe UI", 8, "bold"),
            ).pack(side="left", padx=(0, 6))

        mk_btn(bar, "Refresh", refresh_view)
        mk_btn(bar, "Copy", do_copy, "#9ad0a8")
        mk_btn(bar, "Clear", do_clear, "#c97a7a")
        tk.Button(
            bar, text="Close", command=do_close,
            bg="#1c222c", fg="#f0a830", relief="flat", padx=12, pady=4,
            font=("Segoe UI", 8, "bold"),
        ).pack(side="right")

        win.protocol("WM_DELETE_WINDOW", do_close)
        refresh_view()

    def reset_session(_event: Any = None) -> None:
        state.hard_reset()
        strobe["best"] = 0.0
        redraw_stats()

    lock_btn.bind("<Button-1>", toggle_lock)
    fade_btn.bind("<Button-1>", toggle_fade)
    log_btn.bind("<Button-1>", open_postmortem)
    reset_btn.bind("<Button-1>", reset_session)

    for widget in (root, frame, header, title, canvas):
        widget.bind("<ButtonPress-1>", start_drag)
        widget.bind("<B1-Motion>", do_drag)
        widget.bind("<ButtonRelease-1>", end_drag)
    # Backup: release can land outside the frameless window over fullscreen-ish games
    root.bind_all("<ButtonRelease-1>", end_drag)

    def flash_peak() -> None:
        if strobe["left"] <= 0:
            strobe["peak_fill"] = "#fff3c4"
            frame.configure(
                highlightbackground="#5a4a28" if drag_state["faded"] else "#f0a830"
            )
            redraw_stats()
            return
        strobe["left"] -= 1
        on = strobe["left"] % 2 == 0
        strobe["peak_fill"] = "#ffffff" if on else "#ffcc55"
        if not drag_state["faded"]:
            frame.configure(highlightbackground="#ffffff" if on else "#f0a830")
        redraw_stats()
        root.after(140, flash_peak)

    def apply_visibility() -> None:
        """Full hide during warp/cutscene transfer; otherwise solid or optional FADE."""
        if transition_should_hide():
            try:
                root.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            return
        target = ALPHA_FADED if drag_state["faded"] else ALPHA_ACTIVE
        try:
            root.attributes("-alpha", target)
        except tk.TclError:
            pass

    def tick() -> None:
        snap = state.snapshot()
        peak = float(snap["peak_dps"])
        redraw_stats(snap)
        apply_visibility()
        has_pm = bool(getattr(state, "postmortem_stats", None))
        log_btn.configure(
            fg="#f0a830" if has_pm else "#7ec8d8",
            text="LOG●" if has_pm else "LOG",
        )
        if peak > strobe["best"] + 1:
            strobe["best"] = peak
            strobe["left"] = 12
            flash_peak()
        if peak == 0:
            strobe["best"] = 0.0
        root.after(200, tick)

    def close() -> None:
        save_pos()
        on_close()
        root.destroy()

    root.bind("<Escape>", lambda _e: close())
    root.protocol("WM_DELETE_WINDOW", close)

    root.bind("<Button-3>", reset_session)
    frame.bind("<Button-3>", reset_session)
    canvas.bind("<Button-3>", reset_session)

    apply_fade_look()
    tick()
    root.mainloop()


def make_handler(state: CombatState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/", "/overlay"):
                self._send(200, (WEB / "overlay.html").read_bytes(), "text/html; charset=utf-8")
                return
            if path == "/api/stats":
                payload = state.snapshot()
                payload["combatlog"] = dict(COMBATLOG_STATUS)
                self._send(200, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")
                return
            if path == "/api/reset":
                state.hard_reset()
                self._send(200, b'{"ok":true}', "application/json")
                return
            if path == "/api/arm-log":
                status = arm_combat_log()
                self._send(200, json.dumps(status).encode("utf-8"), "application/json")
                return
            self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if path == "/api/reset":
                state.hard_reset()
                self._send(200, b'{"ok":true}', "application/json")
                return
            if path == "/api/arm-log":
                status = arm_combat_log()
                self._send(200, json.dumps(status).encode("utf-8"), "application/json")
                return
            self._send(404, b"not found", "text/plain")

    return Handler


def main() -> int:
    force_prompt = "--prompt" in sys.argv
    cfg = load_config()

    if not cfg.get("log_path"):
        # Still bootable — wait for first combat log after /CombatLog 1
        save_config(cfg)
        print(f"[wrote] Config → {CONFIG_PATH}")

    character, handle = resolve_local_captain(cfg)

    if force_prompt and sys.stdin.isatty():
        typed = input(
            f"Local captain detected as '{character or 'unknown'}'. "
            "Press Enter to keep, or type character name: "
        ).strip()
        if typed:
            character = typed
            if cfg.get("log_path"):
                handle = infer_handle_from_log(cfg["log_path"], character) or handle

    if not character and not handle:
        print(
            "[err] Could not detect the logged-in captain.\n"
            "      Log into STO at least once (so Gameprefs has Login.Character),\n"
            "      or run with --prompt and type your character name."
        )
        return 1

    cfg["player_character"] = character
    cfg["player_handle"] = handle
    save_config(cfg)

    log_path = cfg.get("log_path") or ""
    hotkey = str(cfg.get("combatlog_hotkey", "F11"))
    cfg["auto_combatlog"] = bool(cfg.get("auto_combatlog", False))
    cfg["combatlog_hotkey"] = hotkey
    save_config(cfg)

    if cfg.get("auto_combatlog", False):
        write_combatlog_bind_file(hotkey)

    if cfg.get("auto_combatlog", False):
        print("[arm] Defaulting CombatLog ON…")
        # Brief delay so a just-launched meter doesn't fight the user for focus
        time.sleep(0.6)
        arm_combat_log(hotkey)
    else:
        COMBATLOG_STATUS.update(
            armed=False, message="Type /CombatLog 1 in STO chat to start logging"
        )

    if log_path and not Path(log_path).is_file():
        print(f"[warn] Log path does not exist yet:\n       {log_path}")
        print("       Meter will wait after CombatLog arms.")
    elif not log_path:
        print("[wait] No combat log file yet — will appear after CombatLog ON + first hit")

    state = CombatState(
        character_name=character,
        player_handle=handle,
        idle_reset_seconds=float(cfg.get("idle_reset_seconds", 20)),
        spike_window_seconds=float(cfg.get("spike_window_seconds", 5)),
    )
    # Always prefer the live newest file (stale config path was a morning brick)
    log_path = find_log_path() or log_path
    wait_loops = 0
    while not log_path and wait_loops < 10:
        print("[wait] Looking for combat log…")
        time.sleep(1.5)
        log_path = find_log_path() or ""
        wait_loops += 1
        if log_path:
            cfg["log_path"] = log_path
            save_config(cfg)

    if not log_path:
        print("[wait] No combat log yet — tailer will keep looking after CombatLog ON")
        log_path = ""
    else:
        cfg["log_path"] = log_path
        save_config(cfg)

    tailer = LogTailer(log_path or (find_log_path() or ""), state)
    tailer.start()

    # Transfer hide OFF by default — false mid-fight matches were wiping runs
    hide_secs = float(cfg.get("transfer_hide_seconds", 12))
    transfer_watch: TransferWatcher | None = None
    cfg["hide_on_transfer"] = bool(cfg.get("hide_on_transfer", False))
    if cfg["hide_on_transfer"]:
        transfer_watch = TransferWatcher(
            hide_seconds=hide_secs,
            on_transfer=state.freeze_sustained_for_warp,
        )
        transfer_watch.start()
    save_config(cfg)

    port = int(cfg.get("port", 8765))
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state))
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    url = f"http://127.0.0.1:{port}/"
    window = float(cfg.get("spike_window_seconds", 5))
    use_float = bool(cfg.get("float_window", True))
    who = f"{character}@{handle}" if character and handle else (character or f"@{handle}")

    print()
    print("════════════════════════════════════════")
    print(f"  STO Streamer Meter · SOLO · v{VERSION}")
    print(f"  Auto captain: {who}")
    print("  (from STO Login.Character — any local player)")
    print("  IMPORTANT: type  /CombatLog 1  in STO chat (once per login)")
    print(f"  Spike window: {window:.0f}s (your damage only)")
    print("  Meter stays up through warp (transfer-hide off)")
    print(f"  OBS URL (optional): {url}")
    if use_float:
        print("  Desktop float: ON — drag anywhere on the monitor")
        print("  IMPORTANT: set STO to Borderless Window")
        print("  (Exclusive Fullscreen blocks every overlay)")
        print("  RESET = wipe · LOG = post-fight · FADE = optional glass")
        print("  LOCK = freeze position · Esc = quit")
    print("════════════════════════════════════════")
    print()
    print("Override character: run with --prompt")

    if cfg.get("open_browser", False):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    def shutdown() -> None:
        print("\n[bye] Meter stopped.")
        tailer.stop()
        if transfer_watch is not None:
            transfer_watch.stop()
        server.shutdown()

    try:
        if use_float:
            run_float_window(state, cfg, on_close=shutdown)
        else:
            print("Float window disabled. Ctrl+C to stop. OBS can still use the URL.")
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        shutdown()
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:  # keep the window open so a double-click user can read it
        print(f"\n[err] Unexpected problem: {exc}")
        code = 1
    if code and getattr(sys, "frozen", False):
        try:
            input("\nPress Enter to close...")
        except EOFError:
            pass
    sys.exit(code)
