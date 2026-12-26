"""Desktop interface for Carrier Command Chrome."""
from __future__ import annotations

import ctypes
import io
import os
import time
import tkinter as tk
import traceback
from datetime import datetime
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable

from PIL import Image, ImageTk

import meter
from chrome_data import THEMES, VERSION, ChromeState, UpdateChecker, clamp, copy_report, theme_of
from chrome_render import BASE_W, logical_height, render_card, render_float, source_color


def copy_image_to_clipboard(root: tk.Tk, image: Image.Image) -> None:
    from ctypes import wintypes

    output = io.BytesIO()
    image.convert("RGB").save(output, "BMP")
    data = output.getvalue()[14:]
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    handle = kernel32.GlobalAlloc(0x0002, len(data))
    if not handle:
        raise OSError("Could not allocate clipboard memory")
    opened = False
    try:
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            raise OSError("Could not lock clipboard memory")
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.OpenClipboard(root.winfo_id()):
            raise OSError("Clipboard is busy")
        opened = True
        user32.EmptyClipboard()
        if not user32.SetClipboardData(8, handle):  # CF_DIB
            raise OSError("Could not copy image")
        handle = None
    finally:
        if opened:
            user32.CloseClipboard()
        if handle:
            kernel32.GlobalFree(handle)


class ChromeUI:
    def __init__(self, state: ChromeState, cfg: dict[str, Any], on_close: Callable[[], None],
                 updates: UpdateChecker):
        self.state = state
        self.cfg = cfg
        self.on_close = on_close
        self.updates = updates
        self.root = tk.Tk()
        self.root.title("Carrier Command · Chrome")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg="#080b11")
        self.closed = False
        self.windows: dict[str, tk.Toplevel] = {}
        self.hitboxes: list = []
        self.press: dict[str, Any] | None = None
        self.hover = ""
        self.photo = None
        self.last_peak = 0.0
        self.last_shimmer = 0.0
        self.shimmer_start = 0.0
        self.animation_pending = False
        self.selected_fight: str | None = None
        self.follow_current = True
        self.displayed: dict[str, Any] | None = None
        self.log_revision = -1

        scale = clamp(cfg.get("ui_scale", 1.0), .7, 2.0, 1.0)
        self.width = int(clamp(cfg.get("chrome_w", BASE_W * scale), 300, 1200, BASE_W))
        self.height = int(clamp(cfg.get("chrome_h", self.width * logical_height(cfg) / BASE_W), 300, 1600,
                                logical_height(cfg)))
        x = int(cfg.get("float_x", 40))
        y = int(cfg.get("float_y", 80))
        x, y = self._visible_position(x, y)
        self.root.geometry(f"{self.width}x{self.height}+{x}+{y}")

        self.canvas = tk.Canvas(self.root, bg="#080b11", highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.image_item = self.canvas.create_image(0, 0, anchor="nw")
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_motion)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Motion>", self.on_hover)
        self.canvas.bind("<Leave>", self.on_leave)
        self.canvas.bind("<Button-3>", self.context_menu)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        # Escape intentionally does not close the meter.
        self.root.bind("<Escape>", lambda _e: "break")
        self.root.report_callback_exception = self.report_error

        self.style = ttk.Style(self.root)
        self.apply_style()
        self.apply_alpha()
        self.tick()

    def _visible_position(self, x: int, y: int) -> tuple[int, int]:
        try:
            u = ctypes.windll.user32
            vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
            vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
            if vw <= 0 or vh <= 0:
                raise OSError
            # Keep the header reachable, including on monitors left of the primary one.
            if x + self.width < vx + 60 or x > vx + vw - 60:
                x = max(vx, min(x, vx + vw - self.width))
            if y < vy or y > vy + vh - 60:
                y = max(vy, min(y, vy + vh - self.height))
        except Exception:
            pass
        return x, y

    @property
    def theme(self):
        return theme_of(self.cfg)

    def report_error(self, exc, value, tb):
        traceback.print_exception(exc, value, tb)

    def apply_style(self):
        t = self.theme
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass
        self.style.configure("Chrome.Treeview", background=t["panel"], foreground="#e8eef4",
                             fieldbackground=t["panel"], borderwidth=0, rowheight=28, font=("Segoe UI", 10))
        self.style.configure("Chrome.Treeview.Heading", background=t["bg2"], foreground=t["accent"],
                             relief="flat", font=("Segoe UI", 9, "bold"), padding=6)
        self.style.map("Chrome.Treeview", background=[("selected", "#30445c")],
                       foreground=[("selected", "#ffffff")])
        self.style.configure("Chrome.TNotebook", background=t["bg"], borderwidth=0,
                             bordercolor=t["bg2"], lightcolor=t["bg2"], darkcolor=t["bg2"])
        self.style.configure("Chrome.Treeview", bordercolor=t["bg2"], lightcolor=t["bg2"],
                             darkcolor=t["bg2"])
        self.style.configure("Vertical.TScrollbar", background=t["bg2"], troughcolor=t["bg"],
                             bordercolor=t["bg"], arrowcolor="#a6b3c3",
                             lightcolor=t["bg2"], darkcolor=t["bg2"])
        self.style.configure("Chrome.TNotebook.Tab", background=t["panel"], foreground="#c5cfdb",
                             bordercolor=t["bg2"], lightcolor=t["bg2"], darkcolor=t["bg2"],
                             padding=(16, 8), font=("Segoe UI", 10, "bold"))
        self.style.map("Chrome.TNotebook.Tab", background=[("selected", t["bg2"])],
                       foreground=[("selected", t["accent"])])
        self.style.configure("Chrome.TCombobox", fieldbackground=t["panel"], background=t["bg2"],
                             foreground="#ffffff", arrowcolor=t["accent"])
        self.style.map("Chrome.TCombobox", fieldbackground=[("readonly", t["panel"])],
                       foreground=[("readonly", "#ffffff")], selectbackground=[("readonly", t["panel"])],
                       selectforeground=[("readonly", "#ffffff")])

    def save(self):
        try:
            self.cfg["float_x"] = self.root.winfo_x()
            self.cfg["float_y"] = self.root.winfo_y()
            self.cfg["chrome_w"] = self.width
            self.cfg["chrome_h"] = self.height
            meter.save_config(self.cfg)
        except (OSError, tk.TclError) as exc:
            print(f"[warn] Could not save settings: {exc}")

    def apply_alpha(self):
        if meter.transition_should_hide():
            alpha = 0.0
        elif self.cfg.get("float_faded"):
            alpha = clamp(self.cfg.get("fade_opacity", .34), .2, 1, .34)
        else:
            alpha = clamp(self.cfg.get("opacity", .96), .3, 1, .96)
        self.root.attributes("-alpha", alpha)

    def set_geometry(self, width: int, height: int):
        self.width = max(300, min(1200, int(width)))
        self.height = max(300, min(1600, int(height)))
        self.root.geometry(f"{self.width}x{self.height}")

    def draw(self):
        if self.closed:
            return
        snap = self.state.snapshot()
        now = time.time()
        peak = float(snap.get("peak_dps") or 0)
        if peak > self.last_peak + 1:
            if now - self.last_shimmer > 4:
                self.shimmer_start = now
                self.last_shimmer = now
            self.last_peak = peak
        elif peak == 0:
            self.last_peak = 0
        shimmer = None
        if self.shimmer_start:
            progress = (now - self.shimmer_start) / .9
            if progress < 1:
                shimmer = progress
            else:
                self.shimmer_start = 0
        with self.updates.lock:
            update = self.updates.available
        import json
        visible = {k: v for k, v in snap.items() if k != "updated"}
        key = json.dumps([visible, self.cfg, self.width, self.height, update, shimmer, self.hover],
                         sort_keys=True, default=str)
        if key == getattr(self, "_draw_key", None):
            return
        self._draw_key = key
        image, self.hitboxes = render_float(snap, self.cfg, self.width, self.height,
                                            update=update, shimmer=shimmer, hover=self.hover)
        self.photo = ImageTk.PhotoImage(image)
        self.canvas.itemconfigure(self.image_item, image=self.photo)
        if shimmer is not None and not self.animation_pending:
            self.animation_pending = True
            self.root.after(60, self.animate)

    def animate(self):
        self.animation_pending = False
        if not self.closed:
            self.draw()

    def tick(self):
        if self.closed:
            return
        try:
            self.state.tick_idle()
            self.draw()
            self.apply_alpha()
            if self.exists("log"):
                rev = self.state.store.revision
                if rev != self.log_revision:
                    self.log_revision = rev
                    self.refresh_history()
                    self.refresh_records()
        finally:
            if not self.closed:
                self.root.after(200, self.tick)

    def action_at(self, x, y):
        for x0, y0, x1, y1, action in reversed(self.hitboxes):
            if x0 <= x <= x1 and y0 <= y <= y1:
                return action
        return ""

    def on_hover(self, event):
        action = self.action_at(event.x, event.y)
        self.hover = action
        if action == "resize":
            cursor = "size_nw_se" if not self.cfg.get("float_locked") else ""
        else:
            cursor = "hand2" if action else ("fleur" if not self.cfg.get("float_locked") else "")
        self.canvas.configure(cursor=cursor)

    def on_leave(self, _event):
        self.hover = ""

    def on_press(self, event):
        self.press = {
            "action": self.action_at(event.x, event.y),
            "x": event.x_root, "y": event.y_root,
            "wx": self.root.winfo_x(), "wy": self.root.winfo_y(),
            "w": self.width, "h": self.height, "moved": False,
        }

    def on_motion(self, event):
        p = self.press
        if not p or self.cfg.get("float_locked"):
            return
        dx, dy = event.x_root - p["x"], event.y_root - p["y"]
        if abs(dx) + abs(dy) > 2:
            p["moved"] = True
        if p["action"] == "resize":
            self.set_geometry(p["w"] + dx, p["h"] + dy)
        elif not p["action"]:
            self.root.geometry(f"+{p['wx'] + dx}+{p['wy'] + dy}")

    def on_release(self, event):
        p = self.press
        self.press = None
        if not p:
            return
        action = p["action"]
        if action and action != "resize":
            if self.action_at(event.x, event.y) == action:
                self.dispatch(action)
        elif p["moved"]:
            self.save()
            self.draw()

    def dispatch(self, action):
        if action == "reset":
            self.state.hard_reset()
            self.last_peak = 0
            self.follow_current = True
            if self.exists("log"):
                self.refresh_detail()
            self.draw()
        elif action == "log":
            self.open_log("fight", current=True)
        elif action == "history":
            self.open_log("history")
        elif action == "compare":
            self.open_log("compare")
        elif action == "records":
            self.open_log("records")
        elif action == "fade":
            self.cfg["float_faded"] = not bool(self.cfg.get("float_faded"))
            self.apply_alpha()
            self.save()
            self.draw()
        elif action == "lock":
            self.cfg["float_locked"] = not bool(self.cfg.get("float_locked"))
            self.save()
            self.draw()
        elif action == "settings":
            self.open_settings()
        elif action == "card":
            fight = self.state.current_fight()
            if not fight:
                fights = self.state.store.list()
                fight = fights[0] if fights else None
            self.open_card(fight)
        elif action == "update":
            self.updates.open_page()
        elif action == "close":
            self.close()

    def context_menu(self, event):
        t = self.theme
        menu = tk.Menu(self.root, tearoff=0, bg=t["panel"], fg="#e8eef4",
                       activebackground=t["bg2"], activeforeground=t["accent"], font=("Segoe UI", 10))
        for label, action in [
            ("Current fight", "log"), ("Fight history", "history"), ("Compare builds", "compare"),
            ("Personal records", "records"), ("Create fight card", "card"),
        ]:
            menu.add_command(label=label, command=lambda a=action: self.dispatch(a))
        menu.add_separator()
        menu.add_command(label="Settings", command=lambda: self.dispatch("settings"))
        menu.add_command(label="Unlock position" if self.cfg.get("float_locked") else "Lock position",
                         command=lambda: self.dispatch("lock"))
        menu.add_command(label="Reset meter", command=lambda: self.dispatch("reset"))
        menu.add_separator()
        menu.add_command(label="Close Carrier Command", command=self.close)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def exists(self, name):
        win = self.windows.get(name)
        try:
            return win is not None and bool(win.winfo_exists())
        except tk.TclError:
            return False

    def window(self, name, title, geometry):
        if self.exists(name):
            win = self.windows[name]
            win.lift()
            win.focus_force()
            return win, False
        win = tk.Toplevel(self.root)
        self.windows[name] = win
        win.title(title)
        win.configure(bg=self.theme["bg"])
        win.geometry(geometry)
        win.attributes("-topmost", True)

        def destroy():
            self.windows.pop(name, None)
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", destroy)
        win.bind("<Escape>", lambda _e: (destroy(), "break")[-1])
        return win, True

    def button(self, parent, text, command, accent=False):
        t = self.theme
        b = tk.Button(parent, text=text, command=command, bg=t["bg2"],
                      fg=t["accent"] if accent else "#e8eef4",
                      activebackground="#30445c", activeforeground="#ffffff",
                      relief="flat", bd=0, padx=11, pady=6, cursor="hand2",
                      font=("Segoe UI", 9, "bold"), highlightthickness=1,
                      highlightbackground=t["bg2"], highlightcolor=t["accent"])
        b.pack(side="left", padx=(0, 6))
        return b

    def label(self, parent, text="", size=10, bold=False, muted=False, **kw):
        return tk.Label(parent, text=text, bg=self.theme["bg"],
                        fg="#a6b3c3" if muted else "#edf2f8",
                        font=("Segoe UI", size, "bold" if bold else "normal"),
                        anchor="w", justify="left", **kw)

    def tree(self, parent, columns, mode="browse", hierarchy=False):
        wrap = tk.Frame(parent, bg=self.theme["bg"])
        wrap.pack(fill="both", expand=True, pady=(6, 8))
        view = ttk.Treeview(wrap, columns=[c[0] for c in columns],
                            show="tree headings" if hierarchy else "headings",
                            style="Chrome.Treeview", selectmode=mode)
        if hierarchy:
            view.heading("#0", text="")
            view.column("#0", width=30, minwidth=25, stretch=False)
        for key, title, width, anchor in columns:
            view.heading(key, text=title)
            view.column(key, width=width, minwidth=45, anchor=anchor, stretch=(key in ("name", "source")))
        scroll = ttk.Scrollbar(wrap, orient="vertical", command=view.yview)
        view.configure(yscrollcommand=scroll.set)
        view.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        return view

    def open_log(self, tab="fight", current=False):
        if current:
            self.follow_current = True
            self.selected_fight = None
        win, created = self.window("log", "Carrier Command · Fight Log", "1040x720")
        if created:
            self.build_log(win)
        self.notebook.select(self.tabs[tab])
        self.refresh_detail()
        self.refresh_history()
        self.refresh_compare_choices()
        self.refresh_records()

    def build_log(self, win):
        t = self.theme
        win.minsize(850, 540)
        head = tk.Frame(win, bg=t["bg"])
        head.pack(fill="x", padx=18, pady=(14, 8))
        self.label(head, "CARRIER COMMAND", 18, True).pack(side="left")
        self.label(head, "   FIGHT LOG", 11, True, muted=True).pack(side="left", pady=(5, 0))

        bottom = tk.Frame(win, bg=t["bg"])
        bottom.pack(side="bottom", fill="x", padx=18, pady=(0, 14))
        self.log_status = self.label(bottom, "", 9, muted=True)
        self.log_status.pack(side="left", fill="x", expand=True)
        tk.Button(bottom, text="Close", command=lambda: self.close_window("log"),
                  bg=t["bg2"], fg="#e8eef4", relief="flat", padx=14, pady=5).pack(side="right")

        self.notebook = ttk.Notebook(win, style="Chrome.TNotebook")
        self.notebook.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        self.tabs = {}
        for key, title in [("fight", "Fight details"), ("history", "History"),
                           ("compare", "Compare builds"), ("records", "Personal records")]:
            frame = tk.Frame(self.notebook, bg=t["bg"], padx=10, pady=10)
            self.notebook.add(frame, text=title)
            self.tabs[key] = frame

        f = self.tabs["fight"]
        self.detail_title = self.label(f, "", 14, True)
        self.detail_title.pack(fill="x")
        self.detail_summary = self.label(f, "", 10, muted=True, wraplength=960)
        self.detail_summary.pack(fill="x", pady=(4, 8))
        bar = tk.Frame(f, bg=t["bg"])
        bar.pack(side="bottom", fill="x")
        self.button(bar, "Current fight", self.show_current)
        self.button(bar, "Refresh", self.refresh_detail)
        self.button(bar, "Save fight", self.save_displayed)
        self.button(bar, "Rename", lambda: self.rename(self.displayed))
        self.button(bar, "Copy", self.copy_detail)
        self.button(bar, "Fight card", lambda: self.open_card(self.displayed), accent=True)

        self.detail_tree = self.tree(f, [
            ("rank", "#", 42, "center"), ("source", "Craft / ability", 300, "w"),
            ("damage", "Damage", 100, "e"), ("dps", "DPS", 100, "e"),
            ("pct", "Share", 80, "e"), ("hits", "Hits", 70, "e"),
            ("avg", "Avg hit", 90, "e"), ("crit", "Crit %", 70, "e"),
        ], hierarchy=True)
        self.detail_tree.bind("<Button-1>", self.toggle_dog)

        h = self.tabs["history"]
        self.label(h, "Finished fights save automatically. Select two fights to compare them.", 10, muted=True).pack(fill="x")
        hb = tk.Frame(h, bg=t["bg"])
        hb.pack(side="bottom", fill="x")
        self.button(hb, "Open fight", self.open_selected_history, accent=True)
        self.button(hb, "Rename", self.rename_history)
        self.button(hb, "Compare selected", self.compare_selected)
        self.button(hb, "Fight card", self.card_history)
        self.button(hb, "Delete", self.delete_history)
        self.history_tree = self.tree(h, [
            ("date", "Date", 145, "w"), ("name", "Fight", 240, "w"),
            ("character", "Captain", 120, "w"), ("duration", "Run", 70, "e"),
            ("sustained", "Sustained", 100, "e"), ("peak", "Best", 90, "e"),
            ("total", "Total damage", 110, "e"),
        ], mode="extended")
        self.history_tree.bind("<Double-1>", lambda _e: self.open_selected_history())

        c = self.tabs["compare"]
        self.label(c, "Choose an earlier run as A and a later run as B. Rename fights to label your builds.",
                   10, muted=True).pack(fill="x", pady=(0, 8))
        choices = tk.Frame(c, bg=t["bg"])
        choices.pack(fill="x")
        self.compare_a = ttk.Combobox(choices, state="readonly", style="Chrome.TCombobox", font=("Segoe UI", 10))
        self.compare_b = ttk.Combobox(choices, state="readonly", style="Chrome.TCombobox", font=("Segoe UI", 10))
        for col, (name, combo) in enumerate([("A · Earlier run", self.compare_a), ("B · Later run", self.compare_b)]):
            choices.columnconfigure(col, weight=1)
            self.label(choices, name, 10, True).grid(row=0, column=col, sticky="w", padx=(0, 10))
            combo.grid(row=1, column=col, sticky="ew", padx=(0, 10), pady=(4, 8))
            combo.bind("<<ComboboxSelected>>", lambda _e: self.refresh_compare())
        self.compare_ids: list[str] = []
        self.compare_summary = self.label(c, "", 12, True, wraplength=950)
        self.compare_summary.pack(fill="x", pady=(4, 4))
        self.compare_tree = self.tree(c, [
            ("source", "Craft", 290, "w"), ("a", "A · DPS", 140, "e"),
            ("b", "B · DPS", 140, "e"), ("delta", "Difference", 140, "e"),
            ("pct", "Change", 110, "e"),
        ])
        self.compare_tree.tag_configure("up", foreground="#65e6a8")
        self.compare_tree.tag_configure("down", foreground="#ff8d98")

        r = self.tabs["records"]
        self.label(r, "Best saved results for each captain. Fights of at least 10 seconds count toward records.",
                   10, muted=True).pack(fill="x")
        self.records_tree = self.tree(r, [
            ("character", "Captain", 200, "w"), ("sustained", "Best sustained DPS", 170, "e"),
            ("peak", "Best burst DPS", 160, "e"), ("total", "Most damage in a fight", 180, "e"),
            ("date", "Sustained record date", 180, "w"),
        ])
        self.records_tree.bind("<Double-1>", self.open_record)

    def close_window(self, name):
        win = self.windows.pop(name, None)
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def show_current(self):
        self.follow_current = True
        self.selected_fight = None
        self.refresh_detail()

    def refresh_detail(self):
        if not self.exists("log"):
            return
        if self.follow_current:
            fight = self.state.current_fight()
            if fight is None:
                fights = self.state.store.list()
                fight = fights[0] if fights else None
        else:
            fight = self.state.store.get(self.selected_fight or "")
        self.displayed = fight
        tree = self.detail_tree
        opened = {tree.item(i, "values")[1] for i in tree.get_children("") if tree.item(i, "open")}
        tree.delete(*tree.get_children())
        if not fight:
            self.detail_title.configure(text="No fights yet")
            self.detail_summary.configure(text="Start a fight in STO. If the meter stays empty, type /CombatLog 1 in game chat.")
            self.log_status.configure(text=self.state.store.error)
            return
        fmt = meter.format_dps
        suffix = "   ★ New personal record" if fight.get("new_record") else ""
        self.detail_title.configure(text=str(fight["name"]) + suffix)
        self.detail_summary.configure(text=(
            f"{fight['player']}    ·    Sustained {fmt(fight['sustained'])} DPS    ·    "
            f"Best {fmt(fight['peak'])} DPS    ·    Total {fmt(fight['total'])}    ·    "
            f"Run {meter.format_duration(fight['duration'])}    ·    {fight['hits']} hits"
        ))

        def values(row, rank):
            return (rank, row["name"], fmt(row["damage"]), fmt(row["dps"]), f"{row['pct']:.1f}%",
                    row["hits"], fmt(row["avg"]), f"{row['crit_pct']:.1f}%")

        for i, dog in enumerate(fight["dogs"]):
            tag = f"dog{i}"
            tree.tag_configure(tag, foreground=source_color(dog, self.theme))
            parent = tree.insert("", "end", values=values(dog, i + 1),
                                 open=dog["name"] in opened, tags=(tag,))
            for child in dog.get("children", []):
                tree.insert(parent, "end", values=values(child, ""))
        self.log_status.configure(text=self.state.store.error or "Click a craft to show or hide its abilities and procs.")

    def toggle_dog(self, event):
        tree = self.detail_tree
        if tree.identify_region(event.x, event.y) not in ("cell", "tree"):
            return None
        row = tree.identify_row(event.y)
        if row and not tree.parent(row):
            if "indicator" not in str(tree.identify_element(event.x, event.y)):
                tree.item(row, open=not bool(tree.item(row, "open")))
                return "break"
        return None

    def save_displayed(self):
        fight = self.displayed
        if not fight:
            return
        current = self.state.current_fight()
        if current and current["id"] == fight["id"]:
            saved = self.state.save_current()
        else:
            saved = self.state.store.get(fight["id"])
        if saved and not self.state.store.error:
            self.log_status.configure(text="Fight saved to history.")
        else:
            self.log_status.configure(text=self.state.store.error or "Could not save this fight.")
        self.refresh_history()

    def rename(self, fight):
        if not fight:
            return
        parent = self.windows.get("log", self.root)
        name = simpledialog.askstring("Rename fight", "Name this fight or build:",
                                      initialvalue=fight["name"], parent=parent)
        if name is None or not name.strip():
            return
        if not self.state.store.get(fight["id"]):
            current = self.state.current_fight()
            if current and current["id"] == fight["id"]:
                self.state.save_current()
        self.state.store.rename(fight["id"], name)
        self.refresh_detail()
        self.refresh_history()
        self.refresh_compare_choices()

    def copy_detail(self):
        if not self.displayed:
            self.log_status.configure(text="Nothing to copy yet.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(copy_report(self.displayed))
        self.log_status.configure(text="Copied breakdown to clipboard.")

    def refresh_history(self):
        if not self.exists("log"):
            return
        tree = self.history_tree
        selected = tree.selection()
        tree.delete(*tree.get_children())
        fmt = meter.format_dps
        for fight in self.state.store.list():
            name = ("★ " if fight.get("new_record") else "") + str(fight["name"])
            tree.insert("", "end", iid=fight["id"], values=(
                fight["date"][:16].replace("T", " "), name, fight["character"],
                meter.format_duration(fight["duration"]), fmt(fight["sustained"]),
                fmt(fight["peak"]), fmt(fight["total"])))
        keep = [i for i in selected if tree.exists(i)]
        if keep:
            tree.selection_set(keep)
        self.refresh_compare_choices()

    def history_one(self):
        selected = self.history_tree.selection()
        if not selected:
            self.log_status.configure(text="Select a fight in History first.")
            return None
        return self.state.store.get(selected[0])

    def open_fight(self, fight_id):
        if self.state.store.get(fight_id):
            self.follow_current = False
            self.selected_fight = fight_id
            self.notebook.select(self.tabs["fight"])
            self.refresh_detail()

    def open_selected_history(self):
        fight = self.history_one()
        if fight:
            self.open_fight(fight["id"])

    def rename_history(self):
        self.rename(self.history_one())

    def card_history(self):
        fight = self.history_one()
        if fight:
            self.open_card(fight)

    def delete_history(self):
        selected = list(self.history_tree.selection())
        if not selected:
            return
        if not messagebox.askyesno("Delete saved fights",
                                   f"Delete {len(selected)} saved fight(s)? Personal records will remain.",
                                   parent=self.windows["log"]):
            return
        for fight_id in selected:
            self.state.store.delete(fight_id)
            if self.selected_fight == fight_id:
                self.follow_current = True
                self.selected_fight = None
        self.refresh_history()
        self.refresh_detail()

    def compare_selected(self):
        selected = list(self.history_tree.selection())
        if len(selected) != 2:
            self.log_status.configure(text="Select exactly two fights. Hold Ctrl to select the second.")
            return
        fights = [self.state.store.get(i) for i in selected]
        fights = sorted([f for f in fights if f], key=lambda f: f["date"])
        self.refresh_compare_choices()
        self.compare_a.current(self.compare_ids.index(fights[0]["id"]))
        self.compare_b.current(self.compare_ids.index(fights[1]["id"]))
        self.notebook.select(self.tabs["compare"])
        self.refresh_compare()

    def refresh_compare_choices(self):
        if not self.exists("log"):
            return
        def chosen(combo):
            i = combo.current()
            return self.compare_ids[i] if 0 <= i < len(self.compare_ids) else None
        a, b = chosen(self.compare_a), chosen(self.compare_b)
        fights = self.state.store.list()
        self.compare_ids = [f["id"] for f in fights]
        labels = [f"{f['name']}  |  {f['character']}  |  {meter.format_dps(f['sustained'])} DPS  |  {f['date'][5:16].replace('T', ' ')}"
                  for f in fights]
        self.compare_a.configure(values=labels)
        self.compare_b.configure(values=labels)
        for combo, wanted, fallback in [
            (self.compare_a, a, 1 if len(fights) > 1 else 0),
            (self.compare_b, b, 0),
        ]:
            if wanted in self.compare_ids:
                combo.current(self.compare_ids.index(wanted))
            elif fights:
                combo.current(fallback)
            else:
                combo.set("")
        self.refresh_compare()

    def refresh_compare(self):
        if not self.exists("log"):
            return
        tree = self.compare_tree
        tree.delete(*tree.get_children())
        ia, ib = self.compare_a.current(), self.compare_b.current()
        if ia < 0 or ib < 0 or len(self.compare_ids) < 2:
            self.compare_summary.configure(text="Save at least two fights to compare builds.")
            return
        a = self.state.store.get(self.compare_ids[ia])
        b = self.state.store.get(self.compare_ids[ib])
        if not a or not b:
            return
        fmt = meter.format_dps

        def change(x, y):
            if x > 0:
                return f"{(y - x) / x * 100:+.1f}%"
            return "New" if y > 0 else "—"

        def signed(v):
            return ("+" if v > 0 else "−" if v < 0 else "") + fmt(abs(v))

        self.compare_summary.configure(text=(
            f"Sustained DPS:  {fmt(a['sustained'])}  →  {fmt(b['sustained'])}    "
            f"({change(a['sustained'], b['sustained'])})\n"
            f"Best:  {fmt(a['peak'])}  →  {fmt(b['peak'])}      "
            f"Run:  {meter.format_duration(a['duration'])}  →  {meter.format_duration(b['duration'])}"
        ))
        am = {d["name"]: float(d["dps"]) for d in a["dogs"]}
        bm = {d["name"]: float(d["dps"]) for d in b["dogs"]}
        names = sorted(set(am) | set(bm), key=lambda n: max(am.get(n, 0), bm.get(n, 0)), reverse=True)
        for name in names:
            x, y = am.get(name, 0), bm.get(name, 0)
            tree.insert("", "end", values=(name, fmt(x), fmt(y), signed(y - x), change(x, y)),
                        tags=("up",) if y > x else ("down",) if y < x else ())

    def refresh_records(self):
        if not self.exists("log"):
            return
        tree = self.records_tree
        tree.delete(*tree.get_children())
        with self.state.store.lock:
            records = {k: dict(v) for k, v in self.state.store.records.items()}
        fmt = meter.format_dps
        for character, rec in sorted(records.items()):
            tree.insert("", "end", iid=str(rec.get("sustained_id") or character), values=(
                character, fmt(rec.get("sustained", 0)), fmt(rec.get("peak", 0)),
                fmt(rec.get("total", 0)), str(rec.get("date", ""))[:16].replace("T", " ")))

    def open_record(self, _event):
        selected = self.records_tree.selection()
        if selected:
            self.open_fight(selected[0])

    def open_card(self, fight):
        if not fight:
            messagebox.showinfo("Fight card", "Finish or start a fight before creating a card.", parent=self.root)
            return
        self.close_window("card")
        win, _ = self.window("card", "Carrier Command · Fight Card", "800x850")
        image = render_card(fight, self.cfg)
        t = self.theme
        bottom = tk.Frame(win, bg=t["bg"])
        bottom.pack(side="bottom", fill="x", padx=12, pady=12)
        status = self.label(win, "", 9, muted=True)
        status.pack(side="bottom", fill="x", padx=14)
        preview = tk.Label(win, bg=t["bg"], bd=0)
        preview.pack(fill="both", expand=True, padx=10, pady=10)

        def redraw(_event=None):
            w, h = max(100, preview.winfo_width()), max(100, preview.winfo_height())
            thumb = image.copy()
            thumb.thumbnail((w, h), Image.Resampling.LANCZOS)
            preview.image = ImageTk.PhotoImage(thumb)
            preview.configure(image=preview.image)

        preview.bind("<Configure>", redraw)

        def save_card():
            folder = self.state.store.folder / "fight-cards"
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                status.configure(text=f"Could not create folder: {exc}")
                return
            default = datetime.now().strftime("Carrier-Command-%Y-%m-%d-%H%M%S.png")
            path = filedialog.asksaveasfilename(parent=win, title="Save fight card", initialdir=str(folder),
                                                initialfile=default, defaultextension=".png",
                                                filetypes=[("PNG image", "*.png")])
            if path:
                try:
                    image.save(path, "PNG")
                    status.configure(text=f"Saved: {path}")
                except OSError as exc:
                    status.configure(text=f"Could not save image: {exc}")

        def copy_card():
            try:
                copy_image_to_clipboard(self.root, image)
                status.configure(text="Image copied. Paste it into Discord or another app.")
            except OSError as exc:
                status.configure(text=f"Could not copy image: {exc}. Use Save PNG instead.")

        self.button(bottom, "Save PNG", save_card, accent=True)
        self.button(bottom, "Copy image", copy_card)
        self.button(bottom, "Close", lambda: self.close_window("card"))

    def open_settings(self):
        win, created = self.window("settings", "Carrier Command · Settings", "510x690")
        if not created:
            return
        win.resizable(False, False)
        t = self.theme
        body = tk.Frame(win, bg=t["bg"], padx=22, pady=16)
        body.pack(fill="both", expand=True)
        self.label(body, "SETTINGS", 17, True).pack(fill="x", pady=(0, 12))

        theme_var = tk.StringVar(value=t["name"])
        self.label(body, "Theme", 10, True).pack(fill="x")
        combo = ttk.Combobox(body, textvariable=theme_var, values=[v["name"] for v in THEMES.values()],
                             state="readonly", style="Chrome.TCombobox", font=("Segoe UI", 10))
        combo.pack(fill="x", pady=(3, 10))

        def slider(text, lo, hi, value, resolution=1):
            self.label(body, text, 10, True).pack(fill="x")
            var = tk.DoubleVar(value=value)
            scale = tk.Scale(body, from_=lo, to=hi, resolution=resolution, orient="horizontal",
                             variable=var, bg=t["bg"], fg="#e8eef4", troughcolor=t["panel"],
                             activebackground=t["accent"], highlightthickness=0, bd=0,
                             font=("Segoe UI", 8))
            scale.pack(fill="x", pady=(0, 5))
            return var

        size = slider("Size (%)", 75, 175, round(self.width / BASE_W * 100), 5)
        opacity = slider("Opacity (%)", 30, 100, round(clamp(self.cfg.get("opacity", .96), .3, 1, .96) * 100))
        fade = slider("Opacity when FADE is on (%)", 20, 90,
                      round(clamp(self.cfg.get("fade_opacity", .34), .2, .9, .34) * 100))
        bars = slider("Damage bars", 3, 5, int(clamp(self.cfg.get("bar_count", 5), 3, 5, 5)))

        def check(text, key, default):
            var = tk.BooleanVar(value=bool(self.cfg.get(key, default)))
            tk.Checkbutton(body, text=text, variable=var, bg=t["bg"], fg="#e8eef4",
                           activebackground=t["bg"], activeforeground="#ffffff",
                           selectcolor=t["panel"], font=("Segoe UI", 10), anchor="w",
                           highlightthickness=0).pack(fill="x")
            return var

        graph = check("Show live DPS graph", "show_graph", True)
        group = check("Group damage by craft (your ship and each pet)", "group_sources", True)
        hide = check("Hide @handle on the floating meter and OBS", "hide_handle", False)
        card_handle = check("Include @handle on shared fight cards", "card_show_handle", False)
        updates = check("Check GitHub for updates when the meter starts", "check_updates", True)

        update_status = self.label(body, "", 9, muted=True, wraplength=460)
        update_status.pack(fill="x", pady=(8, 0))

        def poll_update():
            if not self.exists("settings"):
                return
            with self.updates.lock:
                msg = "Checking…" if self.updates.checking else self.updates.message
            update_status.configure(text=msg or f"Version {VERSION}")
            if self.updates.checking:
                win.after(200, poll_update)

        def check_now():
            self.updates.check()
            win.after(100, poll_update)

        def apply():
            selected = next((k for k, v in THEMES.items() if v["name"] == theme_var.get()), "chrome")
            old_theme = self.cfg.get("theme", "chrome")
            self.cfg.update({
                "theme": selected,
                "ui_scale": size.get() / 100,
                "opacity": opacity.get() / 100,
                "fade_opacity": fade.get() / 100,
                "bar_count": int(bars.get()),
                "show_graph": graph.get(),
                "group_sources": group.get(),
                "hide_handle": hide.get(),
                "card_show_handle": card_handle.get(),
                "check_updates": updates.get(),
            })
            scale = self.cfg["ui_scale"]
            self.set_geometry(round(BASE_W * scale), round(logical_height(self.cfg) * scale))
            self.save()
            self.apply_style()
            self.apply_alpha()
            self.draw()
            if old_theme != selected:
                self.close_window("log")
                self.close_window("card")
            self.close_window("settings")

        buttons = tk.Frame(body, bg=t["bg"])
        buttons.pack(side="bottom", fill="x", pady=(10, 0))
        self.button(buttons, "Apply", apply, accent=True)
        self.button(buttons, "Cancel", lambda: self.close_window("settings"))
        self.button(buttons, "Check for updates", check_now)
        poll_update()

    def close(self):
        if self.closed:
            return
        self.save()
        self.closed = True
        try:
            self.on_close()
        finally:
            self.root.destroy()

    def run(self):
        self.root.mainloop()
