"""
OpenClaw Voice Chat — Professional Office Edition.
Clean, minimal design suitable for office / workplace use.
"""

import asyncio
import json
import queue
import re
import threading
import time
import uuid
import webbrowser
import tkinter as tk
from tkinter import ttk
from pathlib import Path

import azure.cognitiveservices.speech as speechsdk
import websockets

# ── Config ──────────────────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent / "config.json"


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# ── Gateway WebSocket Client ────────────────────────────────────────────────

class GatewayClient:
    def __init__(self, url: str, token: str, session_key: str, loop: asyncio.AbstractEventLoop):
        self.url = url
        self.token = token
        self.session_key = session_key
        self._loop = loop
        self._req_id = 0
        self._send_queue: asyncio.Queue = asyncio.Queue()
        self.connected = False

        self.on_log = None
        self.on_chat_delta = None
        self.on_chat_final = None
        self.on_approval_requested = None  # fn(id, command_preview, expires_at_ms)
        self._ws = None  # live websocket reference

    def _next_id(self) -> str:
        self._req_id += 1
        return str(self._req_id)

    def enqueue_message(self, text: str):
        self._loop.call_soon_threadsafe(self._send_queue.put_nowait, text)

    def resolve_approval(self, approval_id: str, decision: str):
        """Send exec.approval.resolve — decision: allow-once | allow-always | deny"""
        async def _send(ws):
            await ws.send(json.dumps({
                "type": "req",
                "id": self._next_id(),
                "method": "exec.approval.resolve",
                "params": {"id": approval_id, "decision": decision},
            }))
        if self._ws:
            asyncio.run_coroutine_threadsafe(_send(self._ws), self._loop)

    def start(self):
        asyncio.run_coroutine_threadsafe(self._run(), self._loop)

    async def _run(self):
        self._log("Connecting to OpenClaw gateway...", "system")
        try:
            async with websockets.connect(
                self.url,
                additional_headers={"Origin": "http://127.0.0.1:18789"},
            ) as ws:
                raw = await ws.recv()
                frame = json.loads(raw)
                if frame.get("event") != "connect.challenge":
                    self._log(f"Unexpected first frame: {raw[:200]}", "system")
                    return

                await ws.send(json.dumps({
                    "type": "req",
                    "id": self._next_id(),
                    "method": "connect",
                    "params": {
                        "minProtocol": 3,
                        "maxProtocol": 3,
                        "client": {
                            "id": "openclaw-control-ui",
                            "version": "1.0.0",
                            "platform": "Win32",
                            "mode": "webchat",
                        },
                        "role": "operator",
                        "scopes": ["operator.read", "operator.write", "operator.approvals"],
                        "caps": [],
                        "commands": [],
                        "permissions": {},
                        "auth": {"token": self.token},
                        "locale": "vi-VN",
                        "userAgent": "openclaw-voice-chat/1.0.0",
                    },
                }))

                raw = await ws.recv()
                res = json.loads(raw)
                if not res.get("ok"):
                    self._log(f"Connect rejected: {res.get('error', res)}", "system")
                    return

                payload = res.get("payload", {})
                snapshot = payload.get("snapshot", {})
                main_key = snapshot.get("sessionDefaults", {}).get("mainSessionKey")
                if main_key:
                    self.session_key = main_key

                self.connected = True
                self._log(f"connected | session={self.session_key}", "connected")

                self._ws = ws
                await asyncio.gather(self._listen(ws), self._sender(ws))

        except Exception as exc:
            self.connected = False
            self._ws = None
            self._log(f"Gateway error: {exc}", "system")

    async def _sender(self, ws):
        while True:
            text = await self._send_queue.get()
            if text is None:
                break
            await ws.send(json.dumps({
                "type": "req",
                "id": self._next_id(),
                "method": "chat.send",
                "params": {
                    "sessionKey": self.session_key,
                    "message": text,
                    "idempotencyKey": str(uuid.uuid4()),
                },
            }))

    async def _listen(self, ws):
        response_buffer: dict[str, str] = {}
        async for raw in ws:
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                continue

            ftype = frame.get("type")
            fevent = frame.get("event", "")

            if ftype == "res" and not frame.get("ok"):
                err = frame.get("error", {})
                self._log(f"[req error] {err.get('message', err)}", "system")
                continue

            if ftype == "event" and fevent == "exec.approval.requested":
                payload = frame.get("payload", {})
                approval_id = payload.get("id", "")
                req = payload.get("request", {})
                preview = req.get("commandPreview") or " ".join(req.get("commandArgv") or [])
                expires_at = payload.get("expiresAtMs", 0)
                if self.on_approval_requested and approval_id:
                    self.on_approval_requested(approval_id, preview or "(unknown command)", expires_at)
                continue

            if ftype != "event" or fevent != "chat":
                continue

            payload = frame.get("payload", {})
            state   = payload.get("state")
            run_id  = payload.get("runId", "")
            message = payload.get("message")

            if state == "delta" and message is not None:
                text = self._extract_text(message)
                if text:
                    response_buffer.setdefault(run_id, "")
                    response_buffer[run_id] += text
                    if self.on_chat_delta:
                        self.on_chat_delta(None)

            elif state == "final":
                accumulated = response_buffer.pop(run_id, "")
                final_text = self._extract_text(message) if message is not None else ""
                full = final_text or accumulated
                if full and self.on_chat_final:
                    self.on_chat_final(full)

            elif state in ("error", "aborted"):
                response_buffer.pop(run_id, None)
                self._log(f"[chat {state}] {payload.get('errorMessage', '')}", "system")

    @staticmethod
    def _extract_text(message) -> str:
        if isinstance(message, str):
            return message
        if isinstance(message, dict):
            if "text" in message:
                return str(message["text"])
            content = message.get("content", [])
            if isinstance(content, list):
                return "".join(
                    b.get("text", "") for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
        if isinstance(message, list):
            return "".join(
                b.get("text", "") if isinstance(b, dict) else str(b)
                for b in message
                if not isinstance(b, dict) or b.get("type") == "text"
            )
        return str(message) if message else ""

    def _log(self, text: str, tag: str):
        if self.on_log:
            self.on_log(text, tag)


# ── Professional Palette ─────────────────────────────────────────────────────
#
#  Light, neutral, corporate feel:
#  - Background:  crisp white / very light gray
#  - Sidebar:     soft slate (#F0F2F5)
#  - Accent:      professional blue (#2563EB)
#  - Text:        near-black (#111827) + mid-gray (#6B7280)
#  - Borders:     light (#E5E7EB)
#  - Success dot: #16A34A  |  Error dot: #DC2626
#
BG          = "#F9FAFB"   # page background
SIDEBAR     = "#F0F2F5"   # header / footer strip
CARD_USER   = "#EFF6FF"   # user bubble  (very light blue)
CARD_BOT    = "#FFFFFF"   # bot bubble   (white card)
BORDER      = "#E5E7EB"   # dividers / outlines
ACCENT      = "#2563EB"   # primary blue
ACCENT_HVR  = "#1D4ED8"   # darker blue on hover
ACCENT_LITE = "#DBEAFE"   # light-blue tint for active states
TEXT_PRI    = "#111827"   # primary text
TEXT_SEC    = "#6B7280"   # secondary / muted
TEXT_USER   = "#1E40AF"   # user message text
TEXT_BOT    = "#1F2937"   # bot message text
TEXT_SYS    = "#9CA3AF"   # system / meta info
COL_OK      = "#16A34A"   # connected green
COL_ERR     = "#DC2626"   # error / disconnected red
COL_WARN    = "#D97706"   # warning amber
WHITE       = "#FFFFFF"

FONT_UI     = "Segoe UI"
FONT_HEAD   = (FONT_UI + " Semibold", 10)
FONT_TITLE  = (FONT_UI + " Semibold", 11)
FONT_SMALL  = (FONT_UI, 8)
FONT_BTN    = (FONT_UI + " Semibold", 9)
FONT_MSG    = (FONT_UI, 9)
FONT_INPUT  = (FONT_UI, 10)
FONT_BADGE  = (FONT_UI, 8)


def _rr(canvas, x1, y1, x2, y2, r=6, **kw):
    """Draw a rounded rectangle on a canvas."""
    pts = [
        x1+r, y1,   x2-r, y1,
        x2,   y1,   x2,   y1+r,
        x2,   y2-r, x2,   y2,
        x2-r, y2,   x1+r, y2,
        x1,   y2,   x1,   y2-r,
        x1,   y1+r, x1,   y1,
        x1+r, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, **kw)


# ── App ──────────────────────────────────────────────────────────────────────

class VoiceChatApp:
    def __init__(self):
        self.config = load_config()
        self.listening = False
        self.speaking  = False

        self.speech_config = None
        self.recognizer    = None
        self.synthesizer   = None

        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._run_loop, daemon=True).start()

        self.gateway = GatewayClient(
            url=self.config["gateway_url"],
            token=self.config["gateway_token"],
            session_key=self.config["session_key"],
            loop=self.loop,
        )
        self.gateway.on_log               = self._gw_log
        self.gateway.on_chat_delta        = self._on_response_delta
        self.gateway.on_chat_final        = self._on_response_final
        self.gateway.on_approval_requested = self._on_approval_requested

        self._current_response = ""
        self._build_ui()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    # ── UI construction ──────────────────────────────────────────────────

    def _build_ui(self):
        self.root = tk.Tk()
        self.root.title("OpenClaw — Voice Assistant")
        self.root.geometry("400x620")
        self.root.resizable(False, False)
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", True)

        # Custom title bar
        self._build_titlebar()
        # Thin separator
        tk.Frame(self.root, bg=BORDER, height=1).pack(fill="x")
        # Chat area
        self._build_chat()
        # Bottom controls (packed from bottom up)
        self._build_input_row()
        self._build_controls()
        # Footer status bar
        self._build_status_bar()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ── Title bar ────────────────────────────────────────────────────────

    def _build_titlebar(self):
        bar = tk.Frame(self.root, bg=WHITE, height=44)
        bar.pack(fill="x")
        bar.pack_propagate(False)

        # Left: logo + name
        left = tk.Frame(bar, bg=WHITE)
        left.pack(side="left", padx=12, fill="y")

        logo_canvas = tk.Canvas(left, width=24, height=24, bg=WHITE,
                                highlightthickness=0)
        logo_canvas.pack(side="left", pady=10)
        logo_canvas.create_oval(2, 2, 22, 22, fill=ACCENT, outline="")
        logo_canvas.create_text(12, 12, text="⬡", fill=WHITE,
                                font=(FONT_UI, 10, "bold"))

        tk.Label(left, text="OpenClaw", bg=WHITE, fg=TEXT_PRI,
                 font=(FONT_UI + " Semibold", 11)).pack(side="left", padx=8)

        # Connection badge (right side)
        self._conn_dot_var = tk.StringVar(value="●")
        self._conn_text_var = tk.StringVar(value="Disconnected")
        badge = tk.Frame(bar, bg=WHITE)
        badge.pack(side="right", padx=12, fill="y")
        self._conn_dot_lbl = tk.Label(badge, textvariable=self._conn_dot_var,
                                      bg=WHITE, fg=COL_ERR, font=(FONT_UI, 8))
        self._conn_dot_lbl.pack(side="left")
        self._conn_text_lbl = tk.Label(badge, textvariable=self._conn_text_var,
                                       bg=WHITE, fg=TEXT_SEC, font=FONT_BADGE)
        self._conn_text_lbl.pack(side="left", padx=(3, 0))

        # Window controls
        wc = tk.Frame(bar, bg=WHITE)
        wc.pack(side="right", fill="y")
        for sym, cmd in [("✕", self.root.destroy), ("—", self.root.iconify)]:
            b = tk.Label(wc, text=sym, bg=WHITE, fg=TEXT_SEC,
                         font=(FONT_UI, 10), cursor="hand2", padx=8)
            b.pack(side="right", fill="y")
            b.bind("<Enter>", lambda e, w=b: w.configure(bg="#F3F4F6", fg=TEXT_PRI))
            b.bind("<Leave>", lambda e, w=b: w.configure(bg=WHITE, fg=TEXT_SEC))
            b.bind("<Button-1>", lambda e, c=cmd: c())

        bar.bind("<ButtonPress-1>", self._drag_start)
        bar.bind("<B1-Motion>",     self._drag_motion)

    def _set_connected(self, connected: bool):
        if connected:
            self._conn_dot_var.set("●")
            self._conn_text_var.set("Connected")
            self._conn_dot_lbl.configure(fg=COL_OK)
            self._conn_text_lbl.configure(fg=COL_OK)
        else:
            self._conn_dot_var.set("●")
            self._conn_text_var.set("Disconnected")
            self._conn_dot_lbl.configure(fg=COL_ERR)
            self._conn_text_lbl.configure(fg=TEXT_SEC)

    def _drag_start(self, e):
        self._dx = e.x_root - self.root.winfo_x()
        self._dy = e.y_root - self.root.winfo_y()

    def _drag_motion(self, e):
        self.root.geometry(f"+{e.x_root-self._dx}+{e.y_root-self._dy}")

    # ── Chat area ────────────────────────────────────────────────────────

    def _build_chat(self):
        wrap = tk.Frame(self.root, bg=BG)
        wrap.pack(fill="both", expand=True)

        self.chat_canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0, bd=0)
        self.chat_canvas.pack(side="left", fill="both", expand=True)

        sb = ttk.Scrollbar(wrap, orient="vertical",
                           command=self.chat_canvas.yview)
        sb.pack(side="right", fill="y")
        self.chat_canvas.configure(yscrollcommand=sb.set)

        self.msg_frame = tk.Frame(self.chat_canvas, bg=BG)
        self._chat_win = self.chat_canvas.create_window(
            (0, 0), window=self.msg_frame, anchor="nw")

        self.msg_frame.bind("<Configure>", self._on_frame_configure)
        self.chat_canvas.bind("<Configure>", self._on_canvas_configure)
        self.chat_canvas.bind_all(
            "<MouseWheel>",
            lambda e: self.chat_canvas.yview_scroll(-1*(e.delta//120), "units"))

        # Welcome hint
        hint = tk.Label(self.msg_frame,
                        text="Start speaking or type a message below.",
                        bg=BG, fg=TEXT_SYS, font=(FONT_UI, 9, "italic"))
        hint.pack(pady=(20, 0))

    def _on_frame_configure(self, _):
        self.chat_canvas.configure(scrollregion=self.chat_canvas.bbox("all"))

    def _on_canvas_configure(self, e):
        self.chat_canvas.itemconfig(self._chat_win, width=e.width)

    # ── Status bar ────────────────────────────────────────────────────────

    def _build_status_bar(self):
        self._status_var = tk.StringVar(value="Ready")
        self._status_icon_var = tk.StringVar(value="○")
        bar = tk.Frame(self.root, bg=SIDEBAR, height=26)
        bar.pack(fill="x", side="bottom")
        bar.pack_propagate(False)

        inner = tk.Frame(bar, bg=SIDEBAR)
        inner.pack(side="left", padx=10, fill="y")

        self._status_icon_lbl = tk.Label(inner,
            textvariable=self._status_icon_var,
            bg=SIDEBAR, fg=TEXT_SEC, font=(FONT_UI, 7))
        self._status_icon_lbl.pack(side="left")

        tk.Label(inner, textvariable=self._status_var,
                 bg=SIDEBAR, fg=TEXT_SEC, font=(FONT_UI, 8)).pack(side="left", padx=4)

    def _set_status(self, msg: str, icon: str = "○", color: str = TEXT_SEC):
        self._status_var.set(msg)
        self._status_icon_var.set(icon)
        self._status_icon_lbl.configure(fg=color)

    # ── Controls (mic + secondary buttons) ───────────────────────────────

    def _build_controls(self):
        ctrl = tk.Frame(self.root, bg=WHITE, pady=8)
        ctrl.pack(fill="x", side="bottom")

        tk.Frame(ctrl, bg=BORDER, height=1).pack(fill="x", pady=(0, 8))

        # Primary: mic button
        self._mic_btn = tk.Button(
            ctrl,
            text="🎤  Start Listening",
            bg=ACCENT, fg=WHITE,
            activebackground=ACCENT_HVR, activeforeground=WHITE,
            font=FONT_HEAD, relief="flat", bd=0,
            cursor="hand2", padx=0, pady=10,
            command=self._toggle_listening,
        )
        self._mic_btn.pack(fill="x", padx=16, pady=(0, 6))
        self._mic_btn.bind("<Enter>", lambda e: self._mic_btn.configure(bg=ACCENT_HVR))
        self._mic_btn.bind("<Leave>", lambda e: self._update_mic_btn_color())

        # Secondary row
        sec = tk.Frame(ctrl, bg=WHITE)
        sec.pack(fill="x", padx=16)

        self._stop_btn = tk.Button(
            sec,
            text="⏹  Stop Speaking",
            bg=SIDEBAR, fg=TEXT_SEC,
            activebackground=BORDER, activeforeground=TEXT_PRI,
            font=FONT_BTN, relief="flat", bd=0,
            cursor="hand2", padx=0, pady=7,
            command=self._stop_speaking,
        )
        self._stop_btn.pack(side="left", fill="x", expand=True, padx=(0, 4))

        tk.Button(
            sec,
            text="↺  Clear Chat",
            bg=SIDEBAR, fg=TEXT_SEC,
            activebackground=BORDER, activeforeground=TEXT_PRI,
            font=FONT_BTN, relief="flat", bd=0,
            cursor="hand2", padx=0, pady=7,
            command=self._clear_chat,
        ).pack(side="right", fill="x", expand=True, padx=(4, 0))

    def _update_mic_btn_color(self):
        if self.listening:
            self._mic_btn.configure(bg="#B91C1C")  # red when active
        else:
            self._mic_btn.configure(bg=ACCENT)

    def _update_mic_btn(self):
        if self.listening:
            self._mic_btn.configure(
                text="⏹  Stop Listening",
                bg="#DC2626",
                activebackground="#B91C1C",
            )
        else:
            self._mic_btn.configure(
                text="🎤  Start Listening",
                bg=ACCENT,
                activebackground=ACCENT_HVR,
            )

    # ── Input row ────────────────────────────────────────────────────────

    def _build_input_row(self):
        row = tk.Frame(self.root, bg=WHITE, pady=6)
        row.pack(fill="x", side="bottom")
        tk.Frame(row, bg=BORDER, height=1).pack(fill="x")

        inner = tk.Frame(row, bg=WHITE)
        inner.pack(fill="x", padx=10, pady=(6, 0))

        self.entry_var = tk.StringVar()
        self.entry = tk.Entry(
            inner,
            textvariable=self.entry_var,
            bg="#F9FAFB", fg=TEXT_PRI,
            insertbackground=ACCENT,
            relief="solid", bd=1, font=FONT_INPUT,
            highlightthickness=1,
            highlightcolor=ACCENT,
            highlightbackground=BORDER,
        )
        self.entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 6))
        self.entry.bind("<Return>", self._on_text_send)

        tk.Button(
            inner,
            text="Send",
            bg=ACCENT, fg=WHITE,
            activebackground=ACCENT_HVR, activeforeground=WHITE,
            font=FONT_BTN, relief="flat", bd=0,
            cursor="hand2", padx=14, pady=6,
            command=self._on_text_send,
        ).pack(side="right")

    # ── Message helpers ──────────────────────────────────────────────────

    def _add_message(self, role: str, text: str):
        is_bot    = role == "bot"
        is_system = role == "system"

        if is_system:
            row = tk.Frame(self.msg_frame, bg=BG)
            row.pack(fill="x", pady=1, padx=16)
            tk.Label(row, text=text, bg=BG, fg=TEXT_SYS,
                     font=(FONT_UI, 8, "italic"),
                     wraplength=340, justify="left").pack(anchor="w")
            self.root.after(50, self._scroll_bottom)
            return

        bubble_bg = CARD_BOT  if is_bot else CARD_USER
        txt_col   = TEXT_BOT  if is_bot else TEXT_USER
        anchor    = "w"       if is_bot else "e"
        padx      = (8, 8)    if is_bot else (60, 8)

        row = tk.Frame(self.msg_frame, bg=BG)
        row.pack(fill="x", pady=3, padx=8)

        bubble = tk.Frame(row, bg=bubble_bg,
                          padx=10, pady=6,
                          highlightbackground=BORDER,
                          highlightthickness=1)
        # Bot bubbles fill the full available width; user bubbles stay right-aligned
        if is_bot:
            bubble.pack(fill="x", padx=padx)
        else:
            bubble.pack(anchor=anchor, padx=padx)

        sender     = "OpenClaw AI" if is_bot else "You"
        sender_col = ACCENT        if is_bot else "#1E40AF"

        # ── Header row: sender name + copy button (bot only) ──
        header = tk.Frame(bubble, bg=bubble_bg)
        header.pack(fill="x", anchor="w")
        tk.Label(header, text=sender, bg=bubble_bg,
                 fg=sender_col, font=(FONT_UI + " Semibold", 8)).pack(side="left")
        if is_bot:
            copy_lbl = tk.Label(header, text="⧉ Copy", bg=bubble_bg, fg=TEXT_SYS,
                                font=(FONT_UI, 7), cursor="hand2")
            copy_lbl.pack(side="right")
            copy_lbl.bind("<Button-1>", lambda e, t=text: self._copy_to_clipboard(t, copy_lbl))
            copy_lbl.bind("<Enter>", lambda e: copy_lbl.configure(fg=ACCENT))
            copy_lbl.bind("<Leave>", lambda e: copy_lbl.configure(fg=TEXT_SYS))

        # ── Message body ──
        display = text.replace("**", "")
        if is_bot:
            self._add_bot_text(bubble, display, txt_col, bubble_bg)
        else:
            tk.Label(bubble, text=display, bg=bubble_bg,
                     fg=txt_col, font=FONT_MSG,
                     wraplength=260, justify="left").pack(anchor="w", pady=(2, 0))

        tk.Label(bubble, text=time.strftime("%H:%M"), bg=bubble_bg,
                 fg=TEXT_SYS, font=(FONT_UI, 7)).pack(anchor="e")

        self.root.after(50, self._scroll_bottom)

    # URL pattern for link detection
    _URL_RE = re.compile(r'https?://[^\s<>"\)\]\}]+')

    def _add_bot_text(self, bubble, text: str, txt_col: str, bubble_bg: str):
        """Render bot message text with selectable content and clickable URLs."""
        text_w = tk.Text(
            bubble, wrap="word",
            bd=0, relief="flat",
            bg=bubble_bg, fg=txt_col,
            font=FONT_MSG,
            state="normal",
            cursor="arrow",
            padx=0, pady=2,
            width=1, height=1,
            highlightthickness=0,
            selectbackground=ACCENT_LITE,
            selectforeground=TEXT_PRI,
            inactiveselectbackground=ACCENT_LITE,
            spacing1=2, spacing3=2,
        )

        text_w.tag_configure("link", foreground=ACCENT, underline=True)

        last = 0
        for m in self._URL_RE.finditer(text):
            if m.start() > last:
                text_w.insert("end", text[last:m.start()])
            url = m.group(0)
            tag = f"url_{m.start()}"
            text_w.insert("end", url, (tag, "link"))
            text_w.tag_bind(tag, "<Button-1>",
                lambda e, u=url: webbrowser.open(u))
            text_w.tag_bind(tag, "<Enter>",
                lambda e, tw=text_w, tn=tag: (
                    text_w.tag_configure(tn, foreground=ACCENT_HVR),
                    tw.configure(cursor="hand2")))
            text_w.tag_bind(tag, "<Leave>",
                lambda e, tw=text_w, tn=tag: (
                    text_w.tag_configure(tn, foreground=ACCENT),
                    tw.configure(cursor="arrow")))
            last = m.end()
        if last < len(text):
            text_w.insert("end", text[last:])

        text_w.configure(state="disabled")
        text_w.pack(anchor="w", pady=(2, 0), fill="x")

        # Auto-size height using count("displaylines") — works even when
        # the widget height is 1 and lines aren't yet visible.
        def _autosize():
            text_w.update_idletasks()
            try:
                result = text_w.count("1.0", "end-1c", "displaylines")
                n = int(result[0]) if result and result[0] else 1
            except Exception:
                n = 1
            text_w.configure(height=max(1, n))
            self._scroll_bottom()
        bubble.after(20, _autosize)

    def _copy_to_clipboard(self, text: str, btn: tk.Label):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        btn.configure(text="✓ Copied!", fg=COL_OK)
        self.root.after(1500, lambda: btn.configure(text="⧉ Copy", fg=TEXT_SYS))

    def _scroll_bottom(self):
        self.chat_canvas.yview_moveto(1.0)

    def _clear_chat(self):
        for w in self.msg_frame.winfo_children():
            w.destroy()

    # ── Gateway callbacks ────────────────────────────────────────────────

    def _gw_log(self, text: str, tag: str):
        if tag == "connected":
            self.root.after(0, lambda: self._set_connected(True))
        else:
            self.root.after(0, lambda t=text: self._add_message("system", t))

    def _on_approval_requested(self, approval_id: str, preview: str, expires_at_ms: int):
        """Called from gateway thread — schedule approval dialog on UI thread."""
        self.root.after(0, lambda: self._show_approval_dialog(approval_id, preview))

    def _show_approval_dialog(self, approval_id: str, preview: str):
        """Modal dialog asking the user to approve/deny an exec request."""
        dlg = tk.Toplevel(self.root)
        dlg.title("Yêu cầu xác nhận")
        dlg.configure(bg=SIDEBAR)
        dlg.resizable(False, False)
        dlg.grab_set()
        dlg.attributes("-topmost", True)

        # Center over main window
        self.root.update_idletasks()
        x = self.root.winfo_x() + (self.root.winfo_width() - 360) // 2
        y = self.root.winfo_y() + (self.root.winfo_height() - 200) // 2
        dlg.geometry(f"360x200+{x}+{y}")

        tk.Label(dlg, text="⚠  OpenClaw muốn chạy lệnh:",
                 bg=SIDEBAR, fg=TEXT_PRI,
                 font=FONT_HEAD).pack(anchor="w", padx=16, pady=(14, 4))

        preview_fr = tk.Frame(dlg, bg=ACCENT_LITE, bd=0)
        preview_fr.pack(fill="x", padx=16, pady=(0, 12))
        tk.Label(preview_fr, text=preview[:120] + ("…" if len(preview) > 120 else ""),
                 bg=ACCENT_LITE, fg=ACCENT,
                 font=("Cascadia Code", 9), wraplength=320,
                 justify="left").pack(padx=10, pady=8)

        btn_fr = tk.Frame(dlg, bg=SIDEBAR)
        btn_fr.pack(fill="x", padx=16, pady=(0, 14))

        def decide(decision):
            dlg.destroy()
            self.gateway.resolve_approval(approval_id, decision)
            self._add_message("system",
                f"Phê duyệt: {decision.replace('-', ' ')} — {preview[:60]}")

        tk.Button(btn_fr, text="Cho phép lần này",
                  bg=ACCENT, fg=WHITE, relief="flat", cursor="hand2",
                  font=FONT_BTN, padx=8, pady=6,
                  command=lambda: decide("allow-once")).pack(side="left", expand=True, fill="x", padx=(0, 4))
        tk.Button(btn_fr, text="Luôn cho phép",
                  bg=COL_OK, fg=WHITE, relief="flat", cursor="hand2",
                  font=FONT_BTN, padx=8, pady=6,
                  command=lambda: decide("allow-always")).pack(side="left", expand=True, fill="x", padx=(0, 4))
        tk.Button(btn_fr, text="Từ chối",
                  bg=COL_ERR, fg=WHITE, relief="flat", cursor="hand2",
                  font=FONT_BTN, padx=8, pady=6,
                  command=lambda: decide("deny")).pack(side="left", expand=True, fill="x")

    def _on_response_delta(self, _):
        self.root.after(0, lambda: self._set_status("OpenClaw is thinking…", "⏳", COL_WARN))

    def _on_response_final(self, text: str):
        self._current_response = ""
        self.root.after(0, lambda t=text: self._show_final(t))

    def _show_final(self, text: str):
        self._add_message("bot", text)
        self._set_status("Ready", "○", TEXT_SEC)
        threading.Thread(target=self._speak_response, args=(text,), daemon=True).start()

    # ── Azure Speech ─────────────────────────────────────────────────────

    def _init_speech(self) -> bool:
        key    = self.config.get("azure_speech_key", "")
        region = self.config.get("azure_speech_region", "southeastasia")
        if not key:
            self._add_message("system", "ERROR: azure_speech_key is empty in config.json")
            return False

        self.speech_config = speechsdk.SpeechConfig(subscription=key, region=region)
        self.speech_config.speech_recognition_language = self.config["stt_language"]
        self.speech_config.speech_synthesis_voice_name = self.config["tts_voice"]
        self.speech_config.set_property(
            speechsdk.PropertyId.Speech_SegmentationSilenceTimeoutMs, "2000"
        )

        audio_out = speechsdk.audio.AudioOutputConfig(use_default_speaker=True)
        self.synthesizer = speechsdk.SpeechSynthesizer(
            speech_config=self.speech_config, audio_config=audio_out,
        )

        audio_in = speechsdk.audio.AudioConfig(use_default_microphone=True)
        self.recognizer = speechsdk.SpeechRecognizer(
            speech_config=self.speech_config, audio_config=audio_in,
        )
        self.recognizer.recognized.connect(self._on_speech_recognized)
        self.recognizer.recognizing.connect(self._on_speech_recognizing)
        self.recognizer.session_stopped.connect(
            lambda e: self.root.after(0, lambda: self._set_status("Session stopped", "○"))
        )
        self.recognizer.canceled.connect(self._on_speech_canceled)
        return True

    def _on_speech_recognizing(self, evt):
        if self.speaking:
            return
        text = evt.result.text
        if text:
            self.root.after(0, lambda t=text: self._set_status(
                f"Hearing: …{t[-50:]}", "🎤", ACCENT))

    def _on_speech_recognized(self, evt):
        if self.speaking:
            return
        text = evt.result.text.strip()
        if not text:
            return
        self.root.after(0, lambda t=text: self._handle_recognized(t))

    def _handle_recognized(self, text: str):
        self._add_message("user", text)
        self._set_status("Sending…", "↗", ACCENT)
        self.gateway.enqueue_message(text)

    def _on_speech_canceled(self, evt):
        details = evt.result.cancellation_details
        self.root.after(0, lambda: self._add_message(
            "system", f"STT canceled: {details.reason} — {details.error_details}"))

    def _stop_speaking(self):
        self.speaking = False   # signal chunk loop to exit immediately
        if self.synthesizer:
            self.synthesizer.stop_speaking_async()

    # Sentence splitter — break on . ! ? followed by whitespace, or newlines
    _SENT_RE = re.compile(r'(?<=[.!?])\s+|\n+')

    def _speak_response(self, text: str):
        self.speaking = True
        self.root.after(0, lambda: (
            self._set_status("Speaking…", "🔊", ACCENT),
            self._stop_btn.configure(bg="#FEF2F2", fg="#DC2626"),
        ))
        try:
            # Split into sentence chunks so stop is nearly instant
            sentences = [s.strip() for s in self._SENT_RE.split(text) if s.strip()]
            if not sentences:
                sentences = [text]
            for chunk in sentences:
                if not self.speaking:
                    break
                result = self.synthesizer.speak_text_async(chunk).get()
                if result.reason == speechsdk.ResultReason.Canceled:
                    details = result.cancellation_details
                    err = str(details.error_details)
                    if "Operation was cancelled" not in err and "Synthesis was cancelled" not in err:
                        self.root.after(0, lambda e=err: self._add_message(
                            "system", f"TTS error: {e}"))
                    break
        finally:
            self.speaking = False
            self.root.after(0, lambda: self._stop_btn.configure(
                bg=SIDEBAR, fg=TEXT_SEC))
            if self.listening:
                self.root.after(0, lambda: self._set_status(
                    "Listening…", "🎤", ACCENT))
            else:
                self.root.after(0, lambda: self._set_status("Ready", "○", TEXT_SEC))

    # ── Toggle listening ─────────────────────────────────────────────────

    def _ensure_gateway(self):
        if not self.gateway.connected:
            self.gateway.start()

    def _toggle_listening(self):
        if not self.listening:
            self._start_listening()
        else:
            self._stop_listening()

    def _start_listening(self):
        if not self.speech_config:
            if not self._init_speech():
                return
        self._ensure_gateway()
        self.recognizer.start_continuous_recognition()
        self.listening = True
        self._update_mic_btn()
        self._set_status("Listening…", "🎤", ACCENT)
        self._add_message("system", "Listening for speech…")

    def _stop_listening(self):
        if self.recognizer:
            self.recognizer.stop_continuous_recognition()
        self.listening = False
        self._update_mic_btn()
        self._set_status("Ready", "○", TEXT_SEC)
        self._add_message("system", "Mic off.")

    def _on_text_send(self, _event=None):
        text = self.entry_var.get().strip()
        if not text:
            return
        self.entry_var.set("")
        self._ensure_gateway()
        self._add_message("user", text)
        self.gateway.enqueue_message(text)

    # ── Lifecycle ────────────────────────────────────────────────────────

    def _on_close(self):
        if self.listening:
            self._stop_listening()
        self.loop.call_soon_threadsafe(self.gateway._send_queue.put_nowait, None)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.root.destroy()

    def run(self):
        if not self.config.get("azure_speech_key"):
            self._add_message("system", "WARNING: Set azure_speech_key in config.json")
        if not self.config.get("gateway_token"):
            self._add_message("system", "WARNING: Set gateway_token in config.json")
        self.root.mainloop()


# ── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = VoiceChatApp()
    app.run()