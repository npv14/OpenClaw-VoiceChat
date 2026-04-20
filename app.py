"""
OpenClaw Voice Chat — floating desktop app.
Always listens for Vietnamese speech, sends to OpenClaw, speaks response back.
"""

import asyncio
import json
import queue
import threading
import uuid
import tkinter as tk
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
    """
    Single-coroutine gateway client.
    Call start() to begin; use enqueue_message() to send from any thread.
    """

    def __init__(self, url: str, token: str, session_key: str, loop: asyncio.AbstractEventLoop):
        self.url = url
        self.token = token
        self.session_key = session_key
        self._loop = loop
        self._req_id = 0
        self._send_queue: asyncio.Queue = asyncio.Queue()
        self.connected = False

        # Callbacks (set by app)
        self.on_log = None          # on_log(text, tag)
        self.on_chat_delta = None   # on_chat_delta(text)
        self.on_chat_final = None   # on_chat_final(text)

    def _next_id(self) -> str:
        self._req_id += 1
        return str(self._req_id)

    def enqueue_message(self, text: str):
        """Thread-safe: schedule a chat.send from any thread."""
        self._loop.call_soon_threadsafe(self._send_queue.put_nowait, text)

    def start(self):
        """Schedule the run coroutine on the event loop (non-blocking)."""
        asyncio.run_coroutine_threadsafe(self._run(), self._loop)

    async def _run(self):
        """Single coroutine: connect, handshake, then listen+send concurrently."""
        self._log("Connecting to OpenClaw gateway...", "system")
        try:
            async with websockets.connect(
                self.url,
                additional_headers={"Origin": "http://127.0.0.1:18789"},
            ) as ws:
                # ── Handshake ──────────────────────────────────────────────
                # 1) challenge
                raw = await ws.recv()
                frame = json.loads(raw)
                if frame.get("event") != "connect.challenge":
                    self._log(f"Unexpected first frame: {raw[:200]}", "system")
                    return

                # 2) connect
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
                        "scopes": ["operator.read", "operator.write"],
                        "caps": [],
                        "commands": [],
                        "permissions": {},
                        "auth": {"token": self.token},
                        "locale": "vi-VN",
                        "userAgent": "openclaw-voice-chat/1.0.0",
                    },
                }))

                # 3) hello-ok
                raw = await ws.recv()
                res = json.loads(raw)
                if not res.get("ok"):
                    self._log(f"Connect rejected: {res.get('error', res)}", "system")
                    return

                # Extract session key from snapshot
                payload = res.get("payload", {})
                snapshot = payload.get("snapshot", {})
                main_key = snapshot.get("sessionDefaults", {}).get("mainSessionKey")
                if main_key:
                    self.session_key = main_key

                self.connected = True
                self._log(f"connected | session={self.session_key}", "connected")

                # ── Concurrent listen + send ────────────────────────────────
                await asyncio.gather(
                    self._listen(ws),
                    self._sender(ws),
                )

        except Exception as exc:
            self.connected = False
            self._log(f"Gateway error: {exc}", "system")

    async def _sender(self, ws):
        """Drain the send queue and forward chat.send requests."""
        while True:
            text = await self._send_queue.get()
            if text is None:            # shutdown sentinel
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
        """Receive all gateway frames and dispatch."""
        response_buffer: dict[str, str] = {}

        async for raw in ws:
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                continue

            ftype = frame.get("type")
            fevent = frame.get("event", "")

            # Errors on any request
            if ftype == "res" and not frame.get("ok"):
                err = frame.get("error", {})
                self._log(f"[req error] {err.get('message', err)}", "system")
                continue

            if ftype != "event" or fevent != "chat":
                # Uncomment to debug non-chat frames:
                # self._log(f"[frame] {fevent} {raw[:120]}", "system")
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


# ── Voice Chat App ──────────────────────────────────────────────────────────

class VoiceChatApp:
    def __init__(self):
        self.config = load_config()
        self.listening = False
        self.speaking = False

        # Azure Speech objects (created on first use)
        self.speech_config = None
        self.recognizer = None
        self.synthesizer = None

        # Async event loop in background thread
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._run_loop, daemon=True).start()

        # Gateway client
        self.gateway = GatewayClient(
            url=self.config["gateway_url"],
            token=self.config["gateway_token"],
            session_key=self.config["session_key"],
            loop=self.loop,
        )
        self.gateway.on_log = self._gw_log
        self.gateway.on_chat_delta = self._on_response_delta
        self.gateway.on_chat_final = self._on_response_final

        self._current_response = ""

        self._build_ui()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    # ── UI ──────────────────────────────────────────────────────────────

    def _build_ui(self):
        self.root = tk.Tk()
        self.root.title("OpenClaw Voice Chat")
        self.root.geometry("380x520")
        self.root.configure(bg="#1a1a2e")
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)

        # Title bar
        title_frame = tk.Frame(self.root, bg="#16213e", pady=8)
        title_frame.pack(fill=tk.X)
        tk.Label(
            title_frame, text="OpenClaw Voice Chat",
            fg="#e94560", bg="#16213e",
            font=("Segoe UI", 13, "bold"),
        ).pack(side=tk.LEFT, padx=12)

        self.status_label = tk.Label(
            title_frame, text="Disconnected",
            fg="#888", bg="#16213e", font=("Segoe UI", 9),
        )
        self.status_label.pack(side=tk.RIGHT, padx=12)

        # ── Bottom widgets (packed first so chat log fills remaining space)

        input_frame = tk.Frame(self.root, bg="#1a1a2e")
        input_frame.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(0, 10))

        self.text_input = tk.Entry(
            input_frame, bg="#0f3460", fg="#eee",
            font=("Consolas", 10), relief=tk.FLAT,
            insertbackground="#e94560",
        )
        self.text_input.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(0, 6))
        self.text_input.bind("<Return>", self._on_text_send)

        tk.Button(
            input_frame, text="Send",
            bg="#533483", fg="white",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT, padx=12, pady=4,
            cursor="hand2",
            command=lambda: self._on_text_send(None),
        ).pack(side=tk.RIGHT)

        btn_frame = tk.Frame(self.root, bg="#1a1a2e")
        btn_frame.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(0, 6))

        self.start_btn = tk.Button(
            btn_frame, text="Start Listening",
            bg="#e94560", fg="white",
            font=("Segoe UI", 11, "bold"),
            relief=tk.FLAT, padx=20, pady=8,
            cursor="hand2",
            command=self._toggle_listening,
        )
        self.start_btn.pack(fill=tk.X, ipady=2)

        self.stop_speak_btn = tk.Button(
            btn_frame, text="\u23F9  Stop Speaking",
            bg="#1a1a2e", fg="#888",
            font=("Segoe UI", 9),
            relief=tk.FLAT, padx=12, pady=3,
            cursor="hand2",
            state=tk.DISABLED,
            command=self._stop_speaking,
        )
        self.stop_speak_btn.pack(fill=tk.X, pady=(4, 0))

        self.mic_frame = tk.Frame(self.root, bg="#1a1a2e")
        self.mic_frame.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(4, 0))

        self.mic_status = tk.Label(
            self.mic_frame,
            text="\U0001F3A4  Ready",
            fg="#888", bg="#1a1a2e",
            font=("Segoe UI", 11),
        )
        self.mic_status.pack()

        # ── Chat log (fills remaining space)

        log_frame = tk.Frame(self.root, bg="#1a1a2e")
        log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(8, 4))

        self.chat_log = tk.Text(
            log_frame, bg="#0f3460", fg="#eee",
            font=("Consolas", 10), wrap=tk.WORD,
            state=tk.DISABLED, relief=tk.FLAT,
            padx=8, pady=8, spacing3=4,
        )
        self.chat_log.pack(fill=tk.BOTH, expand=True)

        self.chat_log.tag_configure("user",      foreground="#e94560", font=("Consolas", 10, "bold"))
        self.chat_log.tag_configure("assistant", foreground="#53d8fb", font=("Consolas", 10, "bold"))
        self.chat_log.tag_configure("system",    foreground="#888",    font=("Consolas", 9, "italic"))
        self.chat_log.tag_configure("delta",     foreground="#aaa")

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ── Log helpers ─────────────────────────────────────────────────────

    def _log(self, text: str, tag: str = "system"):
        self.chat_log.config(state=tk.NORMAL)
        self.chat_log.insert(tk.END, text + "\n", tag)
        self.chat_log.see(tk.END)
        self.chat_log.config(state=tk.DISABLED)

    def _log_clear_delta(self):
        self.chat_log.config(state=tk.NORMAL)
        ranges = self.chat_log.tag_ranges("delta")
        if ranges:
            self.chat_log.delete(ranges[0], ranges[-1])
        self.chat_log.config(state=tk.DISABLED)

    def _gw_log(self, text: str, tag: str):
        """Called from async thread — must schedule on main thread."""
        if tag == "connected":
            self.root.after(0, lambda: (
                self.status_label.config(text="Connected", fg="#4ecca3"),
            ))
        else:
            self.root.after(0, lambda t=text, g=tag: self._log(t, g))

    # ── Gateway callbacks ───────────────────────────────────────────────

    def _on_response_delta(self, _):
        self.root.after(0, lambda: self.mic_status.config(
            text="\U0001F4AC  Thinking...", fg="#888"
        ))

    def _on_response_final(self, text: str):
        self._current_response = ""
        self.root.after(0, lambda t=text: self._show_final(t))

    def _show_final(self, text: str):
        self._log_clear_delta()
        self._log(f"OpenClaw: {text}", "assistant")
        threading.Thread(target=self._speak_response, args=(text,), daemon=True).start()

    # ── Azure Speech ────────────────────────────────────────────────────

    def _init_speech(self) -> bool:
        key    = self.config.get("azure_speech_key", "")
        region = self.config.get("azure_speech_region", "southeastasia")
        if not key:
            self._log("ERROR: azure_speech_key is empty in config.json", "system")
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
            lambda e: self.root.after(0, lambda: self.mic_status.config(
                text="\U0001F3A4  Session stopped", fg="#888"))
        )
        self.recognizer.canceled.connect(self._on_speech_canceled)
        return True

    def _on_speech_recognizing(self, evt):
        if self.speaking:
            return
        text = evt.result.text
        if text:
            self.root.after(0, lambda: self.mic_status.config(
                text=f"\U0001F3A4  ...{text[-50:]}", fg="#53d8fb",
            ))

    def _on_speech_recognized(self, evt):
        if self.speaking:
            return
        text = evt.result.text.strip()
        if not text:
            return
        self.root.after(0, lambda t=text: self._handle_recognized(t))

    def _handle_recognized(self, text: str):
        self._log(f"You: {text}", "user")
        self.mic_status.config(text="\U0001F3A4  Sending...", fg="#e94560")
        self.gateway.enqueue_message(text)

    def _on_speech_canceled(self, evt):
        details = evt.result.cancellation_details
        self.root.after(0, lambda: self._log(
            f"STT canceled: {details.reason} — {details.error_details}", "system",
        ))

    def _stop_speaking(self):
        if self.synthesizer:
            self.synthesizer.stop_speaking_async()

    def _speak_response(self, text: str):
        self.speaking = True
        self.root.after(0, lambda: (
            self.mic_status.config(text="\U0001F50A  Speaking...", fg="#53d8fb"),
            self.stop_speak_btn.config(state=tk.NORMAL, bg="#533483", fg="white"),
        ))
        try:
            result = self.synthesizer.speak_text_async(text).get()
            if result.reason == speechsdk.ResultReason.Canceled:
                details = result.cancellation_details
                if "Operation was cancelled" not in str(details.error_details):
                    self.root.after(0, lambda: self._log(
                        f"TTS error: {details.error_details}", "system",
                    ))
        finally:
            self.speaking = False
            self.root.after(0, lambda: self.stop_speak_btn.config(
                state=tk.DISABLED, bg="#1a1a2e", fg="#888",
            ))
            if self.listening:
                self.root.after(0, lambda: self.mic_status.config(
                    text="\U0001F3A4  Listening...", fg="#4ecca3",
                ))

    # ── Controls ────────────────────────────────────────────────────────

    def _ensure_gateway(self):
        """Start gateway if not yet connected."""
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
        self.start_btn.config(text="Stop Listening", bg="#533483")
        self.mic_status.config(text="\U0001F3A4  Listening...", fg="#4ecca3")
        self._log("Listening for Vietnamese speech...", "system")

    def _stop_listening(self):
        if self.recognizer:
            self.recognizer.stop_continuous_recognition()
        self.listening = False
        self.start_btn.config(text="Start Listening", bg="#e94560")
        self.mic_status.config(text="\U0001F3A4  Stopped", fg="#888")
        self._log("Stopped listening.", "system")

    def _on_text_send(self, _event):
        text = self.text_input.get().strip()
        if not text:
            return
        self.text_input.delete(0, tk.END)
        self._ensure_gateway()
        self._log(f"You: {text}", "user")
        self.gateway.enqueue_message(text)

    # ── Lifecycle ───────────────────────────────────────────────────────

    def _on_close(self):
        if self.listening:
            self._stop_listening()
        # Signal sender to stop
        self.loop.call_soon_threadsafe(self.gateway._send_queue.put_nowait, None)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.root.destroy()

    def run(self):
        self._log("OpenClaw Voice Chat ready.", "system")
        self._log("Click 'Start Listening' or type below.", "system")

        if not self.config.get("azure_speech_key"):
            self._log("WARNING: Set azure_speech_key in config.json", "system")
        if not self.config.get("gateway_token"):
            self._log("WARNING: Set gateway_token in config.json", "system")

        self.root.mainloop()


# ── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = VoiceChatApp()
    app.run()
