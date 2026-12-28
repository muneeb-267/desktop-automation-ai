"""Always-on Google/Chrome Web Speech listener for DAI (does not close after each phrase)."""

from __future__ import annotations

import json
import queue
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from PyQt5.QtCore import QThread, pyqtSignal

from src.speech.browser_bridge import find_chromium_browser

_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>DAI Google Mic</title>
  <style>
    :root { color-scheme: light; }
    * { box-sizing: border-box; }
    body {
      margin: 0; font-family: "Segoe UI", system-ui, sans-serif;
      background: #0f172a; color: #e2e8f0;
      min-height: 100vh; display: grid; place-items: center;
    }
    .card { padding: 12px 14px; text-align: center; width: 100%; }
    h1 { font-size: 15px; margin: 0 0 4px; }
    p, #status { font-size: 12px; margin: 0; color: #94a3b8; }
    #heard { margin-top: 8px; font-size: 13px; color: #f8fafc; min-height: 1.3em; }
    button {
      margin-top: 10px; border: 0; border-radius: 8px; padding: 8px 12px;
      background: #4f46e5; color: #fff; font-weight: 700; cursor: pointer;
    }
  </style>
</head>
<body>
  <div class="card">
    <h1>AI · Google mic</h1>
    <p>Keep this window open. Chrome hears you while AI sleeps and after wakeup.</p>
    <div id="status">Starting…</div>
    <div id="heard">Say “AI” or “AI, open Chrome”</div>
    <button id="retry" type="button">Start mic</button>
  </div>
  <script>
    const statusEl = document.getElementById("status");
    const heardEl = document.getElementById("heard");
    const retryBtn = document.getElementById("retry");
    const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
    let recognition = null;
    let stopped = false;
    let lastPartialAt = 0;
    let running = false;
    let lastEventAt = Date.now();
    let networkErrors = 0;
    let missedPosts = 0;

    async function post(payload) {
      try {
        const res = await fetch("/event", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        missedPosts = 0;
        const reply = await res.json();
        if (reply && reply.restart) startRec();
      } catch (err) {
        // The app was closed: do not keep holding the microphone.
        missedPosts += 1;
        if (missedPosts > 15) {
          stopped = true;
          if (recognition) { try { recognition.abort(); } catch (e) {} }
          window.close();
        }
      }
    }

    function setMic(on) {
      running = on;
      lastEventAt = Date.now();
      post({kind: on ? "ready" : "off"});
    }

    function startRec() {
      if (!SpeechRec) {
        statusEl.textContent = "This browser has no Web Speech API. Use Chrome.";
        post({kind: "error", error: "no-speech-api"});
        return;
      }
      const old = recognition;
      const rec = new SpeechRec();
      recognition = rec;
      running = false;
      lastEventAt = Date.now();
      if (old) {
        try { old.abort(); } catch (e) {}
      }
      rec.continuous = true;
      rec.interimResults = true;
      rec.maxAlternatives = 5;
      rec.lang = "__LANG__";
      rec.onstart = function () {
        if (rec !== recognition) return;
        statusEl.textContent = "Google mic is on";
        setMic(true);
      };
      rec.onspeechstart = function () {
        if (rec !== recognition) return;
        lastEventAt = Date.now();
        post({kind: "speech"});
      };
      rec.onresult = function (event) {
        if (rec !== recognition) return;
        lastEventAt = Date.now();
        networkErrors = 0;
        let interim = "";
        for (let i = event.resultIndex; i < event.results.length; i++) {
          const result = event.results[i];
          const text = (result[0] && result[0].transcript || "").trim();
          if (result.isFinal) {
            const alts = [];
            for (let j = 0; j < result.length; j++) {
              const piece = (result[j].transcript || "").trim();
              if (piece) alts.push(piece);
            }
            heardEl.textContent = text || "…";
            post({kind: "final", text: text, alternatives: alts});
          } else if (text) {
            interim = text;
          }
        }
        if (interim) {
          const now = Date.now();
          if (now - lastPartialAt > 160) {
            lastPartialAt = now;
            heardEl.textContent = interim;
            post({kind: "partial", text: interim});
          }
        }
      };
      rec.onerror = function (event) {
        if (rec !== recognition) return;
        const err = (event && event.error) || "error";
        statusEl.textContent = "Mic: " + err;
        if (err === "network") networkErrors += 1;
        post({kind: "error", error: err, count: networkErrors});
      };
      rec.onend = function () {
        if (rec !== recognition) return;
        setMic(false);
        if (stopped) return;
        statusEl.textContent = "Restarting Google mic…";
        setTimeout(function () {
          if (stopped || rec !== recognition) return;
          startRec();
        }, networkErrors ? 1000 : 150);
      };
      try {
        rec.start();
      } catch (e) {
        statusEl.textContent = "Click Start mic, then Allow";
      }
    }

    retryBtn.addEventListener("click", function () {
      stopped = false;
      startRec();
    });
    startRec();
    // Chrome can stop listening without telling the page. Restart it when that happens.
    setInterval(function () {
      post({kind: "ping"});
      if (stopped) return;
      const quiet = Date.now() - lastEventAt;
      if ((!running && quiet > 4000) || (running && quiet > 30000)) startRec();
    }, 1000);
  </script>
</body>
</html>
"""


def chrome_available() -> bool:
    return bool(find_chromium_browser())


class DaiChromeThread(QThread):
    """Persistent Chrome page posting partial/final transcripts to a local server."""

    heard_final = pyqtSignal(str, list)
    heard_partial = pyqtSignal(str)
    engine_ready = pyqtSignal()
    failed = pyqtSignal(str)
    status = pyqtSignal(str)
    mic_changed = pyqtSignal(bool)  # True only while Chrome is really listening
    speech_started = pyqtSignal()

    def __init__(self, parent=None, host: str = "127.0.0.1", port: int = 8766,
                 language: str = "en-IN") -> None:
        super().__init__(parent)
        self.language = language
        self.host = host
        self.port = port
        self._stop = False
        self._session_active = False
        self._q: queue.Queue = queue.Queue()
        self._server: Optional[ThreadingHTTPServer] = None
        self._proc: Optional[subprocess.Popen] = None
        self._ready_emitted = False
        self.mic_on = False
        self.last_sound = 0.0
        self._last_seen = 0.0
        self._off_since = time.monotonic()
        self._restart = threading.Event()

    def _set_mic(self, on: bool) -> None:
        if on == self.mic_on:
            return
        self.mic_on = on
        if not on:
            self._off_since = time.monotonic()
        self.mic_changed.emit(on)

    def refresh_mic(self) -> None:
        """Start a fresh Google session (used when the user taps the pill)."""
        self._set_mic(False)
        self._restart.set()

    def stop(self) -> None:
        self._stop = True
        self._q.put({"kind": "stop"})
        self._kill_chrome()
        server = self._server
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass

    def set_session_active(self, active: bool) -> None:
        self._session_active = bool(active)

    def _kill_chrome(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        self._proc = None

    def run(self) -> None:
        chrome = find_chromium_browser()
        if not chrome:
            self.failed.emit(
                "Google Chrome / Edge not found. Install Chrome for DAI listening."
            )
            return
        try:
            self._start_server()
        except Exception as exc:
            self.failed.emit(f"Could not start DAI Google mic server: {exc}")
            return
        self.status.emit("Opening Google mic in Chrome…")
        try:
            self._start_chrome(chrome)
        except Exception as exc:
            self.failed.emit(str(exc))
            self._shutdown_server()
            return

        started = time.monotonic()
        self._last_seen = 0.0  # last message from the page
        self._off_since = started
        relaunches = 0
        while not self._stop:
            try:
                item = self._q.get(timeout=0.25)
            except queue.Empty:
                item = {}
            now = time.monotonic()
            kind = str(item.get("kind") or "")
            if kind == "stop":
                break
            if kind:
                self._last_seen = now

            silent_page = now - (self._last_seen or started)
            exited = self._proc is not None and self._proc.poll() is not None
            # Chrome may hand the page to a process that is already open, so an exit
            # only matters when the page has also gone quiet.
            if (exited and silent_page > 6) or silent_page > 20:
                if relaunches >= 2:
                    self.failed.emit("Chrome Google-mic window closed.")
                    break
                relaunches += 1
                self._set_mic(False)
                self.status.emit("Restarting the Google mic…")
                self._kill_chrome()
                try:
                    self._start_chrome(chrome)
                except Exception as exc:
                    self.failed.emit(str(exc))
                    break
                started = self._off_since = now
                self._last_seen = 0.0
                continue
            if not self.mic_on and now - self._off_since > 18:
                self.failed.emit(
                    "The Google mic did not start. Using the offline mic instead."
                )
                break

            if kind == "error":
                err = str(item.get("error") or "error")
                if err in ("not-allowed", "service-not-allowed"):
                    self.failed.emit(
                        "Chrome blocked the mic. Allow microphone for localhost, then retry."
                    )
                    break
                if err == "no-speech-api":
                    self.failed.emit("This browser cannot use Google speech. Install Chrome.")
                    break
                if err == "network" and int(item.get("count") or 0) >= 3:
                    self.failed.emit("No internet for Google speech. Using the offline mic.")
                    break
                continue
            if kind == "ready":
                relaunches = 0
                self._set_mic(True)
                if not self._ready_emitted:
                    self._ready_emitted = True
                    self.engine_ready.emit()
                continue
            if kind == "off":
                self._set_mic(False)
                continue
            if kind == "speech":
                self.last_sound = now
                self.speech_started.emit()
                continue
            if kind == "partial":
                text = " ".join(str(item.get("text") or "").split())
                if text:
                    self.last_sound = now
                    self.heard_partial.emit(text)
                continue
            if kind == "final":
                text = " ".join(str(item.get("text") or "").split())
                alts = []
                for piece in item.get("alternatives") or []:
                    cleaned = " ".join(str(piece or "").split())
                    if cleaned:
                        alts.append(cleaned)
                if text:
                    self.last_sound = now
                    self.heard_final.emit(text, alts)
                continue

        self._kill_chrome()
        self._shutdown_server()

    def _start_server(self) -> None:
        html = _HTML.replace("__LANG__", self.language).encode("utf-8")
        q = self._q
        thread = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: A003
                return

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path in ("/", "/index.html"):
                    body = html
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if path == "/health":
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                if path == "/event":
                    try:
                        payload = json.loads(raw.decode("utf-8") or "{}")
                    except Exception:
                        payload = {}
                    if not thread._stop:
                        q.put(payload)
                    body = b'{"ok":true}'
                    if thread._restart.is_set():
                        thread._restart.clear()
                        body = b'{"ok":true,"restart":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        server = None
        last_exc = None
        for offset in range(0, 8):
            port = self.port + offset
            try:
                server = ThreadingHTTPServer((self.host, port), Handler)
                self.port = port
                break
            except OSError as exc:
                last_exc = exc
        if server is None:
            raise RuntimeError(f"Could not bind DAI Google mic port ({last_exc})")
        self._server = server
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

    def _shutdown_server(self) -> None:
        server = self._server
        self._server = None
        if server is None:
            return
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass

    def _chrome_corner(self) -> tuple:
        try:
            import ctypes

            height = int(ctypes.windll.user32.GetSystemMetrics(1))
            return 12, max(48, height - 168)
        except Exception:
            return 12, 720

    def _start_chrome(self, chrome: str) -> None:
        profile = Path(tempfile.gettempdir()) / "automate-ai-dai-chrome-v2"
        profile.mkdir(parents=True, exist_ok=True)
        url = f"http://{self.host}:{self.port}/"
        pos_x, pos_y = self._chrome_corner()
        self._proc = subprocess.Popen(
            [
                chrome,
                "--new-window",
                f"--app={url}",
                "--disable-features=TranslateUI",
                "--autoplay-policy=no-user-gesture-required",
                "--use-fake-ui-for-media-stream",
                # Keep listening while the window is small, covered or off-screen
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-session-crashed-bubble",
                "--window-size=320,120",
                f"--window-position={pos_x},{pos_y}",
                f"--user-data-dir={profile}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


_DAI_CHROME_RECTS = {}


def set_dai_chrome_minimized(minimized: bool) -> int:
    """Park the DAI Google Mic window off-screen so Web Speech keeps running."""
    if platform_name() != "windows":
        return 0
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return 0

    user32 = ctypes.windll.user32
    SWP_NOSIZE = 0x0001
    SWP_NOZORDER = 0x0004
    RECT = wintypes.RECT
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lp):
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value or ""
        if "DAI Google Mic" in title or "AI Google Mic" in title:
            found.append(hwnd)
        return True

    user32.EnumWindows(_enum, 0)
    for hwnd in found:
        if minimized:
            rect = RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                _DAI_CHROME_RECTS[int(hwnd)] = (rect.left, rect.top)
            user32.SetWindowPos(hwnd, 0, -640, -360, 0, 0, SWP_NOSIZE | SWP_NOZORDER)
        else:
            pos = _DAI_CHROME_RECTS.pop(int(hwnd), (12, 720))
            user32.SetWindowPos(hwnd, 0, int(pos[0]), int(pos[1]), 0, 0, SWP_NOSIZE | SWP_NOZORDER)
    return len(found)


def platform_name() -> str:
    import sys

    return "windows" if sys.platform == "win32" else sys.platform
