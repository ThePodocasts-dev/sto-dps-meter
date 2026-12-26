"""Startup and local OBS server for Carrier Command Chrome."""
from __future__ import annotations

import json
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import meter
from chrome_data import VERSION, ChromeState, HistoryStore, UpdateChecker, theme_of


def make_handler(state: ChromeState, cfg: dict):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def send(self, code, body: bytes, content_type: str):
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/overlay"):
                self.send(200, (meter.WEB / "overlay.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/stats":
                state.tick_idle()
                payload = state.snapshot()
                payload["theme"] = theme_of(cfg)
                payload["theme_id"] = cfg.get("theme", "chrome")
                payload["appearance"] = {
                    "bar_count": int(cfg.get("bar_count", 5)),
                    "show_graph": bool(cfg.get("show_graph", True)),
                    "group_sources": bool(cfg.get("group_sources", True)),
                    "opacity": float(cfg.get("opacity", .96)),
                }
                if cfg.get("hide_handle", False):
                    payload["player"] = payload.get("character") or str(payload.get("player", "")).split("@")[0]
                    payload["handle"] = ""
                payload["version"] = VERSION
                self.send(200, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")
            else:
                self.send(404, b"not found", "text/plain")

        def do_POST(self):
            path = urlparse(self.path).path
            port = self.server.server_address[1]
            origin = self.headers.get("Origin")
            allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
            if origin and origin not in allowed:
                self.send(403, b"forbidden", "text/plain")
                return
            if path == "/api/reset":
                state.hard_reset()
                self.send(200, b'{"ok":true}', "application/json")
            else:
                self.send(404, b"not found", "text/plain")

    return Handler


class LocalServer(ThreadingHTTPServer):
    # Windows otherwise permits two processes to listen on the same port.
    allow_reuse_address = False
    daemon_threads = True


def show_error(message: str):
    print(f"[err] {message}")
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        messagebox.showerror("Carrier Command Chrome", message, parent=root)
        root.destroy()
    except Exception:
        pass


def main() -> int:
    cfg = meter.load_config()
    port = int(cfg.get("port", 8765))

    character, handle = meter.resolve_local_captain(cfg)
    if "--prompt" in sys.argv and sys.stdin and sys.stdin.isatty():
        typed = input(f"Local captain detected as '{character or 'unknown'}'. Press Enter to keep, or type character name: ").strip()
        if typed:
            character = typed
            if cfg.get("log_path"):
                handle = meter.infer_handle_from_log(cfg["log_path"], character) or handle
    if not character and not handle:
        show_error("Could not detect the logged-in captain.\nLog into STO at least once, or run with --prompt.")
        return 1

    # Reserve the port before sending anything to the game.
    try:
        server = LocalServer(("127.0.0.1", port), BaseHTTPRequestHandler)
    except OSError:
        show_error(
            f"The meter could not use local port {port}.\n\n"
            "Close the other Carrier Command meter, then open this launcher again."
        )
        return 1

    cfg["player_character"] = character
    cfg["player_handle"] = handle
    cfg.setdefault("theme", "chrome")
    cfg.setdefault("check_updates", True)
    cfg["auto_combatlog"] = bool(cfg.get("auto_combatlog", False))
    meter.save_config(cfg)

    hotkey = str(cfg.get("combatlog_hotkey", "F11"))
    if cfg["auto_combatlog"]:
        meter.write_combatlog_bind_file(hotkey)
        time.sleep(.6)
        meter.arm_combat_log(hotkey)
    else:
        meter.COMBATLOG_STATUS.update(armed=False, message="Type /CombatLog 1 in STO chat to start logging")

    store = HistoryStore(meter.ROOT / "data")
    state = ChromeState(
        character_name=character,
        player_handle=handle,
        idle_reset_seconds=float(cfg.get("idle_reset_seconds", 20)),
        spike_window_seconds=float(cfg.get("spike_window_seconds", 5)),
        store=store,
    )
    log_path = meter.find_log_path() or cfg.get("log_path") or ""
    if log_path:
        cfg["log_path"] = log_path
        meter.save_config(cfg)

    tailer = meter.LogTailer(log_path, state)
    tailer.start()
    watcher = None
    if cfg.get("hide_on_transfer", False):
        watcher = meter.TransferWatcher(
            hide_seconds=float(cfg.get("transfer_hide_seconds", 12)),
            on_transfer=state.freeze_sustained_for_warp,
        )
        watcher.start()

    server.RequestHandlerClass = make_handler(state, cfg)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    updates = UpdateChecker()
    if cfg.get("check_updates", True):
        updates.check()

    stop = threading.Event()

    def maintain():
        while not stop.wait(1):
            state.tick_idle()

    threading.Thread(target=maintain, daemon=True).start()

    url = f"http://127.0.0.1:{port}/"
    print(f"Carrier Command Chrome {VERSION}")
    print(f"Captain: {character}@{handle}" if handle else f"Captain: {character}")
    print(f"OBS URL: {url}")
    print("Right-click the meter for more options. Use X or right-click to close.")

    if cfg.get("open_browser", False):
        threading.Timer(.8, lambda: webbrowser.open(url)).start()

    stopped = False

    def shutdown():
        nonlocal stopped
        if stopped:
            return
        stopped = True
        stop.set()
        tailer.stop()
        tailer.join(timeout=2)
        if watcher:
            watcher.stop()
        state.save_current(final=True)
        server.shutdown()
        server.server_close()

    try:
        if cfg.get("float_window", True):
            from chrome_ui import ChromeUI
            ChromeUI(state, cfg, shutdown, updates).run()
        else:
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
