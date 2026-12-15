#!/usr/bin/env python3
"""
remote_gui.py - a desktop remote for G-MScreen-compatible set-top boxes.

Talks the real device protocol, not the HiSilicon UPnP layer:

    discovery  UDP 25860 broadcast, 108-byte obfuscated record
    login      TCP 20001, ASCII "HANDSHAKE_MOBILE", then request 998
    format     login flags byte bit 6: 0 = XML, 1 = compact JSON
    commands   "Start" + %07d length + "End" + body (XML or JSON)
    replies    "GCDH" + len + type + status (16-byte LE header) + zlib body
    keepalive  request 26 every ~10 s

Key codes below are lifted from mktvsmart.screen.GsRemoteControlFragment
(the standard map, used by every platform except 30).

    python remote_gui.py
    python remote_gui.py --ip 192.168.100.6

Keys can also be sent from the keyboard: arrows, Enter, Backspace, digits,
+ / - for volume, PageUp / PageDown for channel, H home, M mute, N menu.
"""

from __future__ import annotations

import argparse
import queue
import re
import socket
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stb_device import (  # noqa: E402
    Device,
    Session,
    DISCOVERY_PORT,
    LOGIN_PORT,
    RECORD_LEN,
)

# ---------------------------------------------------------------- palette

BG = "#0e1117"
CARD = "#171c26"
CARD_LINE = "#222a39"
BTN = "#252d3d"
BTN_HOVER = "#303a4e"
BTN_PRESS = "#1a2130"
TEXT = "#e7ecf5"
MUTED = "#8b94a8"
ACCENT = "#4c8df6"
ACCENT_HOVER = "#6ba3ff"
GREEN = "#43d17f"
AMBER = "#e6b450"
RED = "#e2574f"
COLOR_KEYS = {"red": "#d94f4a", "green": "#3fae6a", "yellow": "#d8a93a", "blue": "#3f74d6"}

# ------------------------------------------------------------- key maps

# Standard map: mktvsmart.screen.GsRemoteControlFragment -> class a / b.
STANDARD_KEYS = {
    "power": 42,
    "menu": 6,
    "back": 7,
    "red": 8,
    "green": 9,
    "yellow": 10,
    "blue": 11,
    "left": 3,
    "right": 4,
    "up": 1,
    "down": 2,
    "ok": 5,
    "home": 82,
    "mute": 23,
    "0": 12,
    "1": 13,
    "2": 14,
    "3": 15,
    "4": 16,
    "5": 17,
    "6": 18,
    "7": 19,
    "8": 20,
    "9": 21,
    "recall": 29,
    "tvradio": 22,
    "pageup": 37,
    "pagedown": 38,
    "voldown": 36,
    "volup": 35,
    "epg": 32,
    "txt": 34,
    "sub": 31,
    "usb": 43,
    "record": 58,
    "play": 61,
    "stop": 62,
    "pause": 63,
    "prev": 64,
    "next": 65,
    "rew": 59,
    "ff": 60,
}

# platform_id == 30 uses a different remote layout in the app.
P30_KEYS = {
    "power": 44,
    "menu": 20,
    "back": 21,
    "red": 16,
    "green": 17,
    "yellow": 18,
    "blue": 19,
    "left": 22,
    "right": 23,
    "up": 24,
    "down": 25,
    "ok": 27,
    "home": 82,
    "mute": 12,
    "0": 10,
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "recall": 58,
    "tvradio": 11,
    "pageup": 34,
    "pagedown": 35,
    "voldown": 57,
    "volup": 56,
    "epg": 29,
    "txt": 30,
    "sub": 28,
    "usb": 46,
    "record": 43,
    "play": 38,
    "stop": 39,
    "pause": 42,
    "prev": 40,
    "next": 41,
    "rew": 36,
    "ff": 37,
}

PRETTY = {
    "power": "Power", "menu": "Menu", "back": "Back", "home": "Home",
    "mute": "Mute", "ok": "OK", "up": "Up", "down": "Down", "left": "Left",
    "right": "Right", "recall": "Recall", "tvradio": "TV/Radio",
    "pageup": "CH+", "pagedown": "CH-", "volup": "VOL+", "voldown": "VOL-",
    "epg": "EPG", "txt": "TXT", "sub": "SUB", "usb": "USB",
    "record": "Record", "play": "Play", "stop": "Stop", "pause": "Pause",
    "prev": "Previous", "next": "Next", "rew": "Rewind", "ff": "Forward",
    "red": "Red", "green": "Green", "yellow": "Yellow", "blue": "Blue",
}


def keys_for(platform_id: int | None) -> dict[str, int]:
    if platform_id == 30:
        return dict(P30_KEYS)
    return dict(STANDARD_KEYS)


def pretty(name: str) -> str:
    if name in PRETTY:
        return PRETTY[name]
    return f"Key {name}"


# ------------------------------------------------------------ networking


class Net(threading.Thread):
    """Owns the socket. All socket work happens on this thread."""

    def __init__(self, events: queue.Queue, port: int = LOGIN_PORT):
        super().__init__(daemon=True, name="stb-net")
        self.jobs: queue.Queue = queue.Queue()
        self.events = events
        self.port = port
        self.session: Session | None = None
        self.ip: str | None = None

    def submit(self, job: tuple) -> None:
        self.jobs.put(job)

    def stop(self) -> None:
        self.jobs.put(("quit",))
        self.join(timeout=2.0)

    # -- thread ---------------------------------------------------------
    def run(self) -> None:
        while True:
            job = self.jobs.get()
            kind = job[0]
            if kind == "quit":
                break
            try:
                if kind == "connect":
                    self._connect(job[1])
                elif kind == "disconnect":
                    self._disconnect(True)
                elif kind == "key":
                    self._key(job[1], job[2])
                elif kind == "raw":
                    self._raw(*job[1:])
            except Exception as ex:  # never kill the worker
                self.events.put(("error", f"{type(ex).__name__}: {ex}"))
                self._disconnect(False)
        self._disconnect(False)

    # -- operations -----------------------------------------------------
    def _connect(self, ip: str) -> None:
        self._disconnect(False)
        self.events.put(("busy", f"Connecting to {ip}:{self.port} ..."))
        session = Session(ip, self.port,
                          on_lost=lambda reason: self.events.put(("lost", reason)))
        dev = session.login()
        self.session, self.ip = session, ip
        self.events.put(("connected", dev))

    def _disconnect(self, notify: bool) -> None:
        session, self.session = self.session, None
        self.ip = None
        if session is not None:
            session.close()
        if notify:
            self.events.put(("disconnected", None))

    def _key(self, code: int, name: str) -> None:
        if self.session is None:
            self.events.put(("key_error", "not connected"))
            return
        try:
            self.session.key(code)
        except Exception as ex:
            self.events.put(("lost", str(ex)))
            self._disconnect(False)
            return
        self.events.put(("sent", (code, name)))

    def _raw(self, rid: int, body: str, read: bool) -> None:
        if self.session is None:
            self.events.put(("console", "! not connected\n"))
            return
        try:
            payload, reply = self.session.send_raw(rid, body, read=read, timeout=1.0)
        except ValueError as ex:
            self.events.put(("console", f"! {ex}\n\n"))
            return
        except Exception as ex:
            self.events.put(("lost", str(ex)))
            self._disconnect(False)
            return
        self.events.put((
            "console",
            f">> {payload.decode('utf-8', 'replace')}\n",
        ))
        if not read:
            return
        if reply is None:
            self.events.put(("console", "<< (no reply within 1 s)\n\n"))
            return
        status, wire, decoded = reply
        self.events.put(("console", format_reply(status, wire, decoded)))


def format_reply(status: int, wire: bytes, body: bytes) -> str:
    """Format a GCDH reply frame (header + optional decompressed body)."""
    text = body if body else wire
    try:
        shown = text[:400].decode("utf-8", "replace")
    except Exception:
        shown = repr(text[:400])
    status_name = {
        0: "OK", 1: "failed", 2: "format error", 3: "out of memory",
        5: "timeout", 9: "wrong password", 16: "channel is being recorded",
        17: "receiver is showing a menu",
    }.get(status, "unknown")
    return (
        f"<< {len(wire)} bytes  status={status} ({status_name})\n"
        f"   hex: {wire.hex(' ')}\n"
        f"   txt: {shown!r}\n\n"
    )


def discover_worker(events: queue.Queue, seconds: float = 6.0) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", DISCOVERY_PORT))
    except OSError as ex:
        events.put(("scan_error", f"UDP {DISCOVERY_PORT}: {ex}"))
        sock.close()
        return
    sock.settimeout(0.5)
    found: dict[str, Device] = {}
    deadline = time.time() + seconds
    try:
        while time.time() < deadline:
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) != RECORD_LEN:
                continue
            try:
                dev = Device(data)
            except ValueError:
                continue
            ip = addr[0]
            if ip not in found:
                found[ip] = dev
                events.put(("found", dev, ip))
    finally:
        sock.close()
    events.put(("scan_done", found))


# --------------------------------------------------------------- widgets


def _round_rect(canvas: tk.Canvas, x1, y1, x2, y2, r, **kw):
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, **kw)


class PillButton(tk.Canvas):
    """Rounded/circular button with hover and optional press-and-hold."""

    def __init__(
        self,
        master,
        text: str,
        command=None,
        *,
        width: int = 56,
        height: int = 36,
        radius: int = 10,
        shape: str = "rect",
        fill: str = BTN,
        hover: str = BTN_HOVER,
        active_fill: str = BTN_PRESS,
        fg: str = TEXT,
        font=("Segoe UI", 9, "bold"),
        repeat: bool = False,
        parent_bg: str = CARD,
    ):
        super().__init__(
            master, width=width, height=height, bg=parent_bg,
            highlightthickness=0, bd=0, cursor="hand2",
        )
        self._cw, self._ch = width, height
        self._radius = radius
        self._shape = shape
        self._text = text
        self._command = command
        self._fill = fill
        self._hover = hover
        self._active = active_fill
        self._fg = fg
        self._font = font
        self._repeat = repeat
        self._enabled = True
        self._inside = False
        self._pressed = False
        self._repeat_job = None
        self._draw()
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Destroy>", self._on_destroy)

    # -- drawing --------------------------------------------------------
    def _draw(self) -> None:
        self.delete("all")
        if not self._enabled:
            fill, fg = BTN_PRESS, "#5c6578"
        elif self._pressed:
            fill, fg = self._active, self._fg
        elif self._inside:
            fill, fg = self._hover, self._fg
        else:
            fill, fg = self._fill, self._fg
        if self._shape == "circle":
            d = min(self._cw, self._ch)
            x = (self._cw - d) / 2 + 1
            y = (self._ch - d) / 2 + 1
            self.create_oval(x, y, x + d - 2, y + d - 2, fill=fill, outline="")
        else:
            _round_rect(self, 1, 1, self._cw - 1, self._ch - 1,
                        self._radius, fill=fill, outline="")
        self.create_text(
            self._cw / 2, self._ch / 2 + (1 if self._pressed else 0),
            text=self._text, fill=fg, font=self._font,
        )

    # -- events ---------------------------------------------------------
    def _can_fire(self) -> bool:
        return self._enabled

    def _on_enter(self, _event) -> None:
        self._inside = True
        self._draw()

    def _on_leave(self, _event) -> None:
        self._inside = False
        self._draw()

    def _on_press(self, _event) -> None:
        if not self._can_fire():
            return
        self._pressed = True
        self._draw()
        if self._repeat:
            self._fire()
            self._repeat_job = self.after(450, self._repeat_tick)

    def _on_release(self, event) -> None:
        if not self._pressed:
            return
        self._pressed = False
        self._draw()
        if self._repeat_job is not None:
            try:
                self.after_cancel(self._repeat_job)
            except tk.TclError:
                pass
            self._repeat_job = None
        else:
            inside = 0 <= event.x <= self._cw and 0 <= event.y <= self._ch
            if inside:
                self._fire()

    def _repeat_tick(self) -> None:
        self._repeat_job = None
        if not self._pressed or not self._can_fire():
            return
        self._fire()
        self._repeat_job = self.after(300, self._repeat_tick)

    def _fire(self) -> None:
        if self._command is not None:
            self._command()

    def _on_destroy(self, _event) -> None:
        if self._repeat_job is not None:
            try:
                self.after_cancel(self._repeat_job)
            except tk.TclError:
                pass
            self._repeat_job = None

    # -- api ------------------------------------------------------------
    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        self.configure(cursor="hand2" if enabled else "arrow")
        self._draw()


class DPad(tk.Canvas):
    """Round D-pad: arrows around a central OK button."""

    SIZE = 200

    def __init__(self, master, on_press, on_release, parent_bg: str = CARD):
        super().__init__(
            master, width=self.SIZE, height=self.SIZE, bg=parent_bg,
            highlightthickness=0, bd=0, cursor="hand2",
        )
        self.on_press = on_press
        self.on_release = on_release
        self.hover: str | None = None
        self.pressed: str | None = None
        self._draw()
        self.bind("<Motion>", self._on_motion)
        self.bind("<Button-1>", self._on_button_press)
        self.bind("<ButtonRelease-1>", self._on_button_release)
        self.bind("<Leave>", self._on_leave)

    def _draw(self) -> None:
        self.delete("all")
        c = self.SIZE / 2
        r = self.SIZE / 2 - 2
        self.create_oval(2, 2, self.SIZE - 2, self.SIZE - 2,
                         fill=CARD_LINE, outline="")
        self.create_oval(5, 5, self.SIZE - 5, self.SIZE - 5,
                         fill="#202736", outline="")

        def color(part: str) -> str:
            if self.pressed == part:
                return ACCENT_HOVER
            if self.hover == part:
                return "#aebbd2"
            return "#cfd8e8"

        # arrows
        self.create_polygon(c, c - r + 10, c - 12, c - r + 30, c + 12, c - r + 30,
                            fill=color("up"), outline="")
        self.create_polygon(c, c + r - 10, c - 12, c + r - 30, c + 12, c + r - 30,
                            fill=color("down"), outline="")
        self.create_polygon(c - r + 10, c, c - r + 30, c - 12, c - r + 30, c + 12,
                            fill=color("left"), outline="")
        self.create_polygon(c + r - 10, c, c + r - 30, c - 12, c + r - 30, c + 12,
                            fill=color("right"), outline="")

        # centre OK
        if self.pressed == "ok":
            fill = ACCENT_HOVER
        elif self.hover == "ok":
            fill = "#5b9bff"
        else:
            fill = ACCENT
        self.create_oval(c - 56, c - 56, c + 56, c + 56, fill=fill, outline="")
        self.create_text(c, c, text="OK", fill="#ffffff",
                         font=("Segoe UI", 12, "bold"))

    def _part_at(self, x: float, y: float) -> str | None:
        c = self.SIZE / 2
        dx, dy = x - c, y - c
        dist = (dx * dx + dy * dy) ** 0.5
        if dist <= 56:
            return "ok"
        if dist <= self.SIZE / 2 - 4:
            if abs(dx) > abs(dy):
                return "right" if dx > 0 else "left"
            return "down" if dy > 0 else "up"
        return None

    def _on_motion(self, event) -> None:
        if self.pressed is not None:
            return
        part = self._part_at(event.x, event.y)
        if part != self.hover:
            self.hover = part
            self._draw()

    def _on_leave(self, _event) -> None:
        if self.pressed is None and self.hover is not None:
            self.hover = None
            self._draw()

    def _on_button_press(self, event) -> None:
        part = self._part_at(event.x, event.y)
        if part is None:
            return
        self.pressed = part
        self._draw()
        self.on_press(part)

    def _on_button_release(self, event) -> None:
        if self.pressed is None:
            return
        part = self.pressed
        self.pressed = None
        self.hover = self._part_at(event.x, event.y)
        self._draw()
        self.on_release()
        if self._part_at(event.x, event.y) == part:
            pass  # key was already sent on press


class ConsoleWindow(tk.Toplevel):
    def __init__(self, app: "RemoteApp"):
        super().__init__(app.root)
        self.app = app
        self.title("Command console")
        self.configure(bg=BG)
        self.geometry("640x460")
        self.minsize(520, 360)
        self.transient(app.root)

        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=12, pady=(12, 6))

        tk.Label(top, text="request", bg=BG, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side="left")
        self.rid = tk.Entry(top, width=7, bg=CARD, fg=TEXT, insertbackground=TEXT,
                            relief="flat", font=("Consolas", 11))
        self.rid.insert(0, "998")
        self.rid.pack(side="left", padx=(6, 14), ipady=3)

        self.read_reply = tk.BooleanVar(value=True)
        tk.Checkbutton(
            top, text="read reply (1 s)", variable=self.read_reply,
            bg=BG, fg=TEXT, selectcolor=CARD, activebackground=BG,
            activeforeground=TEXT, font=("Segoe UI", 9),
        ).pack(side="left")

        send = tk.Button(top, text="Send frame", command=self._send,
                         bg=ACCENT, fg="#ffffff", activebackground=ACCENT_HOVER,
                         activeforeground="#ffffff", relief="flat", bd=0,
                         font=("Segoe UI", 9, "bold"), padx=14, pady=4,
                         cursor="hand2")
        send.pack(side="right")

        self.body_label = tk.Label(self, bg=BG, fg=MUTED, font=("Segoe UI", 9))
        self.body_label.pack(anchor="w", padx=12)
        self.body = tk.Text(self, height=4, bg=CARD, fg=TEXT, insertbackground=TEXT,
                            relief="flat", font=("Consolas", 10), padx=8, pady=6)
        self.body.pack(fill="x", padx=12, pady=(4, 8))
        self._set_mode(self.app.mode)

        tk.Label(self, text="traffic", bg=BG, fg=MUTED,
                 font=("Segoe UI", 9)).pack(anchor="w", padx=12)
        wrap = tk.Frame(self, bg=BG)
        wrap.pack(fill="both", expand=True, padx=12, pady=(4, 12))
        self.out = tk.Text(wrap, bg="#0b0e14", fg="#c7d2e5", relief="flat",
                           font=("Consolas", 9), wrap="word", padx=8, pady=6)
        scroll = tk.Scrollbar(wrap, command=self.out.yview)
        self.out.configure(yscrollcommand=scroll.set)
        self.out.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.out.insert("end", "Frames are sent on the live control socket.\n"
                               "The box answers some request ids and ignores others.\n\n")
        self.out.configure(state="disabled")
        self.protocol("WM_DELETE_WINDOW", self._close)

    def _set_mode(self, mode: str) -> None:
        if mode == "json":
            self.body_label.configure(
                text='JSON fields (inside { ... }), e.g. "array":[{"KeyValue":"5"}]')
        else:
            self.body_label.configure(text="body XML (inside <Command>)")

    def _send(self) -> None:
        try:
            rid = int(self.rid.get().strip())
        except ValueError:
            self.write("! request id must be a number\n\n")
            return
        body = self.body.get("1.0", "end").strip()
        self.app.net.submit(("raw", rid, body, self.read_reply.get()))
        self.write(f".. request {rid}\n")

    def write(self, text: str) -> None:
        self.out.configure(state="normal")
        self.out.insert("end", text)
        self.out.see("end")
        self.out.configure(state="disabled")

    def _close(self) -> None:
        self.app.console = None
        self.destroy()


# -------------------------------------------------------------- main app


class RemoteApp:
    def __init__(self, root: tk.Tk, initial_ip: str = "", port: int = LOGIN_PORT,
                 autoconnect: bool = True):
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.net = Net(self.events, port)
        self.keys = keys_for(None)
        self.state = "idle"          # idle | busy | connected
        self.mode = "xml"            # body format advertised by the receiver
        self.connected_dev: Device | None = None
        self.console: ConsoleWindow | None = None
        self.log_win: tk.Toplevel | None = None
        self.log_lines: list[str] = []
        self._repeat_job = None
        self._repeat_name: str | None = None
        self._held: set[str] = set()
        self._auto_connect = autoconnect
        self._device_ips: dict[str, str] = {}

        root.title("Harrix STB-Mote")
        root.configure(bg=BG)
        root.geometry("520x600+40+40")
        root.minsize(500, 560)

        self._build(initial_ip)
        self._bind_keyboard()

        self.net.start()
        threading.Thread(target=discover_worker, args=(self.events, 6.0),
                         daemon=True, name="stb-discovery").start()
        self.root.after(50, self._poll)
        self.root.protocol("WM_DELETE_WINDOW", self._shutdown)

        if initial_ip.strip():
            self._auto_connect = False
            self.state = "busy"
            self._set_status(f"Connecting to {initial_ip.strip()} ...", "busy")
            self.connect_btn.set_enabled(False)
            self.net.submit(("connect", initial_ip.strip()))

    # -- construction ---------------------------------------------------
    def _build(self, initial_ip: str) -> None:
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=18, pady=(16, 0))

        title_row = tk.Frame(header, bg=BG)
        title_row.pack(fill="x")
        tk.Label(title_row, text="Harrix STB-Mote", bg=BG, fg=TEXT,
                 font=("Segoe UI", 18, "bold")).pack(side="left")
        tk.Label(title_row, text="UDP 25860  ·  TCP 20001", bg=BG, fg=MUTED,
                 font=("Segoe UI", 8)).pack(side="right", pady=(8, 0))

        controls = tk.Frame(header, bg=BG)
        controls.pack(fill="x", pady=(10, 0))

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Dark.TCombobox",
            fieldbackground=CARD, background=CARD, foreground=TEXT,
            arrowcolor=MUTED, bordercolor=CARD_LINE, lightcolor=CARD,
            darkcolor=CARD, padding=5,
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", CARD), ("focus", CARD)],
            foreground=[("readonly", TEXT)],
            bordercolor=[("focus", ACCENT)],
        )

        self.device_var = tk.StringVar(value=initial_ip)
        self.device_box = ttk.Combobox(
            controls, textvariable=self.device_var, style="Dark.TCombobox",
            font=("Segoe UI", 10), width=30,
        )
        self.device_box.pack(side="left", fill="x", expand=True, ipady=2)
        self.device_box.bind("<Return>", lambda _e: self._connect_clicked())

        self.scan_btn = PillButton(
            controls, "Scan", command=self._scan_clicked,
            width=58, height=32, parent_bg=BG,
        )
        self.scan_btn.pack(side="left", padx=(8, 0))

        self.connect_btn = PillButton(
            controls, "Connect", command=self._connect_clicked,
            width=92, height=32, fill=ACCENT, hover=ACCENT_HOVER,
            parent_bg=BG,
        )
        self.connect_btn.pack(side="left", padx=(8, 0))

        self.device_label = tk.Label(
            header, text="Not connected", bg=BG, fg=MUTED,
            font=("Segoe UI", 8), anchor="w",
        )
        self.device_label.pack(fill="x", pady=(6, 0))

        # ---- remote card
        card = tk.Frame(self.root, bg=CARD, highlightbackground=CARD_LINE,
                        highlightthickness=1)
        card.pack(fill="both", expand=True, padx=18, pady=12)

        top = tk.Frame(card, bg=CARD)
        top.pack(pady=(14, 0))

        self._top_button(top, "PWR", "power", 44, circle=True, fill=RED,
                         hover="#ef6b64", fg="#ffffff")
        self._top_button(top, "MUTE", "mute", 56)
        self._top_button(top, "HOME", "home", 56)
        self._top_button(top, "MENU", "menu", 56)
        self._top_button(top, "BACK", "back", 56)

        middle = tk.Frame(card, bg=CARD)
        middle.pack(pady=(12, 0))

        left = tk.Frame(middle, bg=CARD)
        left.pack(side="left", padx=(0, 18))

        numbers = tk.Frame(left, bg=CARD)
        numbers.pack()
        for digit in range(1, 10):
            row, col = divmod(digit - 1, 3)
            b = PillButton(
                numbers, str(digit),
                command=lambda d=digit: self.tap(str(d)),
                width=56, height=38, font=("Segoe UI", 12, "bold"),
            )
            b.grid(row=row, column=col, padx=3, pady=3)
        zero = PillButton(
            numbers, "0", command=lambda: self.tap("0"),
            width=56, height=38, font=("Segoe UI", 12, "bold"),
        )
        zero.grid(row=3, column=1, padx=3, pady=3)
        for c in (0, 2):
            tk.Frame(numbers, bg=CARD, width=56, height=38).grid(
                row=3, column=c, padx=3, pady=3)

        colors = tk.Frame(left, bg=CARD)
        colors.pack(pady=(8, 0))
        for name in ("red", "green", "yellow", "blue"):
            b = PillButton(
                colors, name[0].upper(),
                command=lambda n=name: self.tap(n),
                width=30, height=30, shape="circle",
                fill=COLOR_KEYS[name], hover=self._lighten(COLOR_KEYS[name]),
                font=("Segoe UI", 8, "bold"),
            )
            b.pack(side="left", padx=4)

        self.dpad = DPad(middle, self._dpad_press, self._dpad_release)
        self.dpad.pack(side="left")

        # ---- volume / channel / extras
        row3 = tk.Frame(card, bg=CARD)
        row3.pack(pady=(10, 0))
        for text, name, width in (
            ("VOL -", "voldown", 58),
            ("VOL +", "volup", 58),
            ("CH -", "pagedown", 58),
            ("CH +", "pageup", 58),
            ("EPG", "epg", 84),
            ("RECALL", "recall", 84),
        ):
            b = PillButton(row3, text, command=lambda n=name: self.tap(n),
                           width=width, height=34)
            b.pack(side="left", padx=3)

        # ---- media transport
        media = tk.Frame(card, bg=CARD)
        media.pack(pady=(8, 0))
        for text, name in (
            ("|◀", "prev"),
            ("◀◀", "rew"),
            ("▶", "play"),
            ("▮▮", "pause"),
            ("■", "stop"),
            ("▶|", "next"),
            ("▶▶", "ff"),
            ("●", "record"),
        ):
            fill = RED if name == "record" else BTN
            b = PillButton(media, text, command=lambda n=name: self.tap(n),
                           width=44, height=32, fill=fill,
                           font=("Segoe UI Symbol", 9, "bold"))
            b.pack(side="left", padx=3)

        # ---- utility row
        utils = tk.Frame(card, bg=CARD)
        utils.pack(pady=(8, 0))
        for text, name in (
            ("TXT", "txt"),
            ("SUB", "sub"),
            ("USB", "usb"),
            ("TV / RADIO", "tvradio"),
        ):
            b = PillButton(utils, text, command=lambda n=name: self.tap(n),
                           width=106, height=32)
            b.pack(side="left", padx=3)

        # ---- status strip
        status = tk.Frame(card, bg=CARD)
        status.pack(fill="x", side="bottom", padx=14, pady=(10, 10))

        self.dot = tk.Canvas(status, width=12, height=12, bg=CARD,
                             highlightthickness=0)
        self.dot.pack(side="left", pady=2)
        self.dot_id = self.dot.create_oval(2, 2, 10, 10, fill=MUTED, outline="")

        self.status_label = tk.Label(
            status, text="Starting ...", bg=CARD, fg=MUTED,
            font=("Segoe UI", 9), anchor="w",
        )
        self.status_label.pack(side="left", padx=(8, 0))

        self.last_label = tk.Label(
            status, text="", bg=CARD, fg=MUTED, font=("Segoe UI", 8),
        )
        self.last_label.pack(side="left", padx=(12, 0))

        self.console_btn = PillButton(
            status, "Console", command=self._open_console,
            width=64, height=24, parent_bg=CARD, font=("Segoe UI", 8),
        )
        self.console_btn.pack(side="right", padx=(6, 0))
        self.console_btn.set_enabled(False)

        self.log_btn = PillButton(
            status, "Log", command=self._open_log,
            width=46, height=24, parent_bg=CARD, font=("Segoe UI", 8),
        )
        self.log_btn.pack(side="right")

    def _top_button(self, parent, text, name, width, circle=False,
                    fill=BTN, hover=BTN_HOVER, fg=TEXT):
        b = PillButton(
            parent, text, command=lambda: self.tap(name),
            width=width, height=44 if not circle else 44,
            radius=12, shape="circle" if circle else "rect",
            fill=fill, hover=hover, fg=fg,
            font=("Segoe UI", 9 if not circle else 8, "bold"),
        )
        b.pack(side="left", padx=4)
        return b

    @staticmethod
    def _lighten(hex_color: str) -> str:
        r = int(hex_color[1:3], 16)
        g = int(hex_color[3:5], 16)
        b = int(hex_color[5:7], 16)
        mix = lambda v: min(255, int(v + (255 - v) * 0.22))
        return f"#{mix(r):02x}{mix(g):02x}{mix(b):02x}"

    # -- keyboard -------------------------------------------------------
    def _bind_keyboard(self) -> None:
        mapping = {
            "up": "up", "down": "down", "left": "left", "right": "right",
            "return": "ok", "kp_enter": "ok", "space": "ok",
            "backspace": "back", "escape": "back",
            "m": "mute", "h": "home", "n": "menu",
            "plus": "volup", "equal": "volup", "kp_add": "volup",
            "minus": "voldown", "kp_subtract": "voldown",
            "prior": "pageup", "next": "pagedown",
        }
        for digit in range(10):
            mapping[str(digit)] = str(digit)
            mapping[f"kp_{digit}"] = str(digit)
        self._keymap = mapping

        self.root.bind("<KeyPress>", self._on_key_press)
        self.root.bind("<KeyRelease>", self._on_key_release)

    def _typing(self) -> bool:
        w = self.root.focus_get()
        if w is None:
            return False
        try:
            return w.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox")
        except tk.TclError:
            return False

    def _on_key_press(self, event) -> None:
        if self._typing():
            return
        name = self._keymap.get(event.keysym.lower())
        if name is None or name in self._held:
            return
        self._held.add(name)
        self.begin_repeat(name)

    def _on_key_release(self, event) -> None:
        if self._typing():
            return
        name = self._keymap.get(event.keysym.lower())
        if name is None:
            return
        self._held.discard(name)
        if self._repeat_name == name:
            self.end_repeat()

    # -- key sending ----------------------------------------------------
    def tap(self, name: str) -> None:
        self.root.focus_set()
        if not self._send_named(name):
            return

    def _send_named(self, name: str) -> bool:
        if self.state != "connected":
            self._set_status("Not connected - press Connect", "err")
            return False
        code = self.keys.get(name)
        if code is None:
            self._set_status(f"Key '{name}' is not mapped for this platform", "err")
            return False
        self.net.submit(("key", code, name))
        return True

    def begin_repeat(self, name: str) -> None:
        if not self._send_named(name):
            return
        self.end_repeat()
        self._repeat_name = name
        self._repeat_job = self.root.after(450, self._repeat_tick)

    def _repeat_tick(self) -> None:
        self._repeat_job = None
        name = self._repeat_name
        if name is None:
            return
        if self.state != "connected":
            self.end_repeat()
            return
        code = self.keys.get(name)
        if code is not None:
            self.net.submit(("key", code, name))
        self._repeat_job = self.root.after(300, self._repeat_tick)

    def end_repeat(self) -> None:
        if self._repeat_job is not None:
            try:
                self.root.after_cancel(self._repeat_job)
            except tk.TclError:
                pass
            self._repeat_job = None
        self._repeat_name = None

    def _dpad_press(self, part: str) -> None:
        self.root.focus_set()
        self.begin_repeat(part)

    def _dpad_release(self) -> None:
        self.end_repeat()

    # -- connection -----------------------------------------------------
    def _connect_clicked(self) -> None:
        if self.state == "busy":
            return
        if self.state == "connected":
            self.state = "busy"
            self._set_status("Disconnecting ...", "busy")
            self.connect_btn.set_enabled(False)
            self.net.submit(("disconnect",))
            return
        text = self.device_var.get().strip()
        match = re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text)
        if not match:
            self._set_status("Enter a device IP or pick one from Scan", "err")
            return
        ip = match.group(0)
        self._auto_connect = False
        self.state = "busy"
        self._set_status(f"Connecting to {ip} ...", "busy")
        self.connect_btn.set_enabled(False)
        self.net.submit(("connect", ip))
        self.root.focus_set()

    def _scan_clicked(self) -> None:
        self.scan_btn.set_enabled(False)
        self._set_status("Scanning UDP 25860 for device broadcasts ...", "busy")
        self._log("scan started")
        threading.Thread(target=discover_worker, args=(self.events, 6.0),
                         daemon=True, name="stb-discovery").start()

    # -- event pump -----------------------------------------------------
    def _poll(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                self._handle(event)
        except queue.Empty:
            pass
        self.root.after(50, self._poll)

    def _handle(self, event) -> None:
        kind = event[0]

        if kind == "busy":
            self.state = "busy"
            self._set_status(event[1], "busy")
            self.connect_btn.set_enabled(False)
            self.connect_btn._text = "Connect"
            self.connect_btn._draw()
            return

        if kind == "connected":
            dev: Device = event[1]
            self.connected_dev = dev
            self.state = "connected"
            self.mode = "json" if dev.use_json else "xml"
            self.keys = keys_for(dev.platform_id)
            self.device_label.configure(
                text=f"{dev.model}  ·  SN {dev.sn}  ·  platform {dev.platform_id}"
                     f"  ·  sw {dev.sw_version}  ·  {dev.ip}  ·  {self.mode.upper()}",
                fg=TEXT,
            )
            self.connect_btn._text = "Disconnect"
            self.connect_btn.set_enabled(True)
            self.console_btn.set_enabled(True)
            if self.console is not None and self.console.winfo_exists():
                self.console._set_mode(self.mode)
            profile = "platform-30" if dev.platform_id == 30 else "standard"
            self._set_status(
                f"Connected · {dev.model} ({profile} key map, {self.mode.upper()})",
                "ok",
            )
            self._log(f"connected: {dev}")
            return

        if kind == "disconnected":
            self._reset_connection("Disconnected", "idle")
            self._log("disconnected by user")
            return

        if kind == "error":
            self._reset_connection(f"Connection failed: {event[1]}")
            self._log(f"error: {event[1]}")
            return

        if kind == "lost":
            self._reset_connection(f"Connection lost: {event[1]}")
            self._log(f"lost: {event[1]}")
            return

        if kind == "key_error":
            self._set_status(f"Key failed: {event[1]}", "err")
            self._log(f"key error: {event[1]}")
            return

        if kind == "sent":
            code, name = event[1]
            self.last_label.configure(text=f"sent {pretty(name)} ({code})")
            return

        if kind == "found":
            dev: Device = event[1]
            ip: str = event[2]
            if ip not in self._device_ips:
                self._device_ips[ip] = f"{ip}   ·  {dev.model} {dev.sn}"
                values = list(self.device_box.cget("values"))
                values.append(self._device_ips[ip])
                self.device_box.configure(values=values)
                if not self.device_var.get().strip():
                    self.device_var.set(self._device_ips[ip])
                self._log(f"found {dev.model} {dev.sn} at {ip}")
            return

        if kind == "scan_done":
            found = event[1]
            self.scan_btn.set_enabled(True)
            if not found:
                self._set_status(
                    "No broadcasts found - enter IP (check firewall)", "err")
                self._log("scan finished: no devices")
                return
            if len(found) == 1 and self.state == "idle" and self._auto_connect:
                ip = next(iter(found))
                self._auto_connect = False
                self.state = "busy"
                self._set_status(f"Found 1 device - connecting to {ip} ...", "busy")
                self.connect_btn.set_enabled(False)
                self.net.submit(("connect", ip))
            elif self.state == "idle":
                self._set_status(
                    f"{len(found)} device(s) found - pick one and press Connect", "ok")
            return

        if kind == "scan_error":
            self.scan_btn.set_enabled(True)
            self._set_status(f"Scan failed: {event[1]}", "err")
            self._log(f"scan error: {event[1]}")
            return

        if kind == "console":
            if self.console is not None and self.console.winfo_exists():
                self.console.write(event[1])
            return

    def _reset_connection(self, message: str, kind: str = "err") -> None:
        self.state = "idle"
        self.connected_dev = None
        self.mode = "xml"
        self.keys = keys_for(None)
        self.end_repeat()
        self.connect_btn._text = "Connect"
        self.connect_btn.set_enabled(True)
        self.console_btn.set_enabled(False)
        self.device_label.configure(text="Not connected", fg=MUTED)
        self.last_label.configure(text="")
        self._set_status(message, kind)

    # -- status and logs ------------------------------------------------
    def _set_status(self, text: str, kind: str = "idle") -> None:
        colors = {"idle": MUTED, "busy": AMBER, "ok": GREEN, "err": RED}
        if len(text) > 58:
            text = text[:55].rstrip() + "..."
        self.status_label.configure(text=text, fg=colors.get(kind, MUTED))
        self.dot.itemconfigure(self.dot_id, fill=colors.get(kind, MUTED))

    def _log(self, text: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {text}"
        self.log_lines.append(line)
        if self.log_win is not None and self.log_win.winfo_exists():
            text_widget = getattr(self.log_win, "text", None)
            if text_widget is not None:
                text_widget.configure(state="normal")
                text_widget.insert("end", line + "\n")
                text_widget.see("end")
                text_widget.configure(state="disabled")

    def _open_log(self) -> None:
        if self.log_win is not None and self.log_win.winfo_exists():
            self.log_win.lift()
            return
        win = tk.Toplevel(self.root)
        self.log_win = win
        win.title("Activity log")
        win.configure(bg=BG)
        win.geometry("560x360")
        win.transient(self.root)
        wrap = tk.Frame(win, bg=BG)
        wrap.pack(fill="both", expand=True, padx=10, pady=10)
        text = tk.Text(wrap, bg="#0b0e14", fg="#c7d2e5", relief="flat",
                       font=("Consolas", 9), state="normal", padx=8, pady=6)
        scroll = tk.Scrollbar(wrap, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        text.insert("end", "\n".join(self.log_lines) + "\n")
        text.configure(state="disabled")
        win.text = text

    def _open_console(self) -> None:
        if self.console is not None and self.console.winfo_exists():
            self.console.lift()
            return
        self.console = ConsoleWindow(self)

    # -- shutdown -------------------------------------------------------
    def _shutdown(self) -> None:
        self.end_repeat()
        self.net.stop()
        self.root.destroy()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="GUI remote for G-MScreen STBs")
    ap.add_argument("--ip", default="", help="prefill / auto-connect to this IP")
    ap.add_argument("--port", type=int, default=LOGIN_PORT)
    ap.add_argument("--selftest", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    root = tk.Tk()
    app = RemoteApp(root, initial_ip=args.ip, port=args.port,
                    autoconnect=not args.ip)

    if args.selftest:
        deadline = time.time() + 6.0
        while time.time() < deadline and app.state != "connected" and args.ip:
            root.update()
            time.sleep(0.05)
        root.update_idletasks()
        root.update()
        print(f"UI ok: state={app.state} size={root.winfo_width()}x{root.winfo_height()}")
        app._shutdown()
        return 0

    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
