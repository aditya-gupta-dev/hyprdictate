#!/usr/bin/env python3
"""dictate: press a key, talk, press again -> text is typed into the focused window.

One short-lived process per dictation, so nothing sits in RAM/VRAM while idle:

    key press -> start mic (pw-record) + overlay (quickshell) immediately
              -> load whisper model in a background thread *while you talk*
    key press -> stop mic, transcribe (GPU ~0.2-0.5 s), type text, exit

Control (see the `dictate` wrapper script):
    SIGUSR1 -> stop and transcribe     SIGUSR2 / SIGTERM / SIGINT -> cancel
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time

# ---------------------------------------------------------------- start the mic first
# Everything below is ordered so audio capture starts within a few ms of the key press:
# heavy imports (numpy, faster_whisper, CUDA) happen after pw-record is already running.

RATE = 16000
HERE = os.path.dirname(os.path.realpath(__file__))
RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/dictate-{os.getuid()}"
LOCK_PATH = os.path.join(RUNTIME, "dictate.lock")
FIFO_PATH = os.path.join(RUNTIME, f"dictate-{os.getpid()}.fifo")
CONFIG_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "dictate", "config.toml"
)

DEFAULTS = {
    "model": "small.en",  # tiny.en | base.en | small.en | medium.en | distil-small.en | path to a CT2 model dir
    "device": "auto",  # auto (cuda, fall back to cpu) | cuda | cpu
    "compute_type": "auto",  # auto -> int8_float16 on cuda, int8 on cpu
    "cpu_threads": 4,
    "language": "en",
    "beam_size": 5,  # for each phrase's final pass; live partial passes are always greedy
    "initial_prompt": "",  # vocabulary hint, e.g. "Hyprland, Quickshell, Arch Linux"
    "output": "type",  # type (wtype) | paste (clipboard + ctrl+v, restores clipboard)
    "type_delay_ms": 0,
    "append_space": True,
    "max_seconds": 120,
    "silence_stop_seconds": 0,  # >0: auto-stop after this much silence once you've spoken
    # live transcription while you talk:
    #   type    = words are typed as soon as they're stable, each phrase corrected when it ends
    #   preview = live text only in the overlay; everything is typed when you stop (but instantly)
    #   off     = transcribe once after you stop
    "live": "type",
    "live_interval": 0.5,  # seconds between live passes (a pass takes ~0.5 s with small.en on a GTX 1650)
    "phrase_pause": 0.6,  # a pause this long ends a phrase, which then gets its final, careful pass
    "audio_target": "",  # pw-record --target (empty = default mic)
    "bottom_margin": 56,
    # matugen/material-style JSON (keys: primary, surface_container, on_surface, error, ...);
    # default is where end-4's "ii" Quickshell writes it. Missing file -> built-in dark theme.
    "theme_colors": "~/.local/state/quickshell/user/generated/colors.json",
    # glow colours come from the wallpaper's most vivid hues. "auto" reads the path end-4's
    # "ii" writes; or give an image path; "" = derive the glow from theme_colors instead.
    "wallpaper": "auto",
    "glow": True,
    "warmup": True,
}

DEBUG = bool(os.environ.get("DICTATE_DEBUG"))
DRY_RUN = bool(os.environ.get("DICTATE_DRY_RUN"))  # print text instead of typing it


def log(*a):
    if DEBUG:
        print(f"[dictate {time.monotonic():.3f}]", *a, file=sys.stderr, flush=True)


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        import tomllib

        with open(CONFIG_PATH, "rb") as f:
            cfg.update(tomllib.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:  # bad config should not kill dictation
        print(f"dictate: ignoring config ({e})", file=sys.stderr)
    return cfg


def acquire_lock():
    os.makedirs(RUNTIME, exist_ok=True)
    fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd  # kept open for the life of the process; the kernel releases it on exit


def start_recorder(cfg) -> subprocess.Popen:
    test = os.environ.get("DICTATE_TEST_AUDIO")  # raw s16le 16 kHz mono file, streamed in real time
    if test:
        cmd = ["sh", "-c", 'pv -qL 32000 "$0" 2>/dev/null || cat "$0"', test]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    cmd = ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16",
           "--latency", "30ms"]
    if cfg["audio_target"]:
        cmd += ["--target", str(cfg["audio_target"])]
    cmd.append("-")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    try:  # 1 MiB pipe = ~32 s of audio, so a GIL stall can never drop samples
        fcntl.fcntl(p.stdout.fileno(), 1031, 1 << 20)  # F_SETPIPE_SZ
    except OSError:
        pass
    return p


# ---------------------------------------------------------------- wallpaper glow colours

GLOW_CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                          "dictate", "glow.json")


def wallpaper_colors(setting: str, n: int = 3) -> list[str]:
    """The wallpaper's n most prominent vivid hues as hex, brightened for a glow.
    Cached per (path, mtime): only the first run after a wallpaper change decodes the image."""
    path = str(setting)
    if path == "auto":
        state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        with open(os.path.join(state, "quickshell/user/generated/wallpaper/path.txt")) as f:
            path = f.read().strip()
    path = os.path.expanduser(path)
    key = f"v2:{path}:{os.stat(path).st_mtime_ns}"  # bump vN when the extraction changes
    try:
        with open(GLOW_CACHE) as f:
            cached = json.load(f)
        if cached.get("key") == key:
            return cached["colors"]
    except (OSError, ValueError):
        pass

    import colorsys
    import numpy as np

    raw = subprocess.run(["magick", path + "[0]", "-resize", "96x96!", "-depth", "8", "rgb:-"],
                         capture_output=True, timeout=10, check=True).stdout
    px = np.frombuffer(raw, np.uint8).reshape(-1, 3).astype(np.float32) / 255
    mx, mn = px.max(1), px.min(1)
    sat = (mx - mn) / np.maximum(mx, 1e-6)
    keep = (sat > 0.12) & (mx > 0.25)  # ignore greys and near-black
    if keep.sum() < 20:
        keep = mx > 0.15  # monochrome wallpaper: use whatever tint there is
    px, sat = px[keep], sat[keep]
    hue = np.array([colorsys.rgb_to_hsv(*p)[0] for p in px])
    bins = (hue * 18).astype(int) % 18
    weight = np.bincount(bins, sat**2 * mx[keep], 18)  # favour vivid accents over large dull areas

    picked: list[int] = []
    for b in np.argsort(weight)[::-1]:  # strongest hue bins, at least 2 bins (40 deg) apart
        if weight[b] <= 0 or len(picked) == n:
            break
        if all(min(abs(b - q), 18 - abs(b - q)) >= 2 for q in picked):
            picked.append(int(b))
    out = []
    for b in picked:
        sel = bins == b
        r, g, bl = np.average(px[sel], axis=0, weights=sat[sel] + 0.05)
        h, l, s_ = colorsys.rgb_to_hls(r, g, bl)
        r, g, bl = colorsys.hls_to_rgb(h, min(max(l, 0.68), 0.78), max(s_, 0.75))
        out.append("#%02x%02x%02x" % tuple(round(c * 255) for c in (r, g, bl)))
    while out and len(out) < n:
        out.append(out[len(out) % len(picked)])

    os.makedirs(os.path.dirname(GLOW_CACHE), exist_ok=True)
    with open(GLOW_CACHE, "w") as f:
        json.dump({"key": key, "colors": out}, f)
    return out


# ---------------------------------------------------------------- overlay (quickshell)

class Overlay:
    """Separate quickshell instance (qs -p), never touches the user's main shell config.
    Messages are JSON lines written to a FIFO that the overlay reads with `cat`."""

    def __init__(self, cfg):
        self.fd = None
        self.proc = None
        if os.environ.get("DICTATE_NO_OVERLAY"):
            return
        try:
            os.mkfifo(FIFO_PATH, 0o600)
            # O_RDWR never blocks on a FIFO; O_NONBLOCK means a slow/dead overlay can't stall us
            self.fd = os.open(FIFO_PATH, os.O_RDWR | os.O_NONBLOCK)
            env = {k: v for k, v in os.environ.items()
                   if k not in ("QS_CONFIG_NAME", "QS_CONFIG_PATH", "QS_MANIFEST")}
            env.update(DICTATE_FIFO=FIFO_PATH, DICTATE_PID=str(os.getpid()),
                       DICTATE_MARGIN=str(cfg["bottom_margin"]),
                       DICTATE_COLORS=os.path.expanduser(str(cfg["theme_colors"])))
            if not cfg["glow"]:
                env["DICTATE_GLOW"] = "0"
            self.proc = subprocess.Popen(
                ["qs", "-p", os.path.join(HERE, "overlay", "shell.qml")],
                env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if not DEBUG else None,
                stderr=subprocess.DEVNULL if not DEBUG else None,
            )
            if cfg["glow"] and cfg["wallpaper"]:
                threading.Thread(target=self._send_glow, args=(cfg["wallpaper"],), daemon=True).start()
        except Exception as e:
            log("overlay disabled:", e)

    def _send_glow(self, wallpaper):
        try:
            colors = wallpaper_colors(wallpaper)
        except Exception as e:
            log("wallpaper colours:", e)
            return
        if colors:
            self.send(g=colors)

    def send(self, **msg):
        if self.fd is None:
            return
        try:
            os.write(self.fd, (json.dumps(msg, separators=(",", ":")) + "\n").encode())
        except (BlockingIOError, BrokenPipeError, OSError):
            pass  # drop frames rather than block

    def close(self, linger: float = 0.0):
        if linger:
            time.sleep(linger)
        if self.fd is not None:
            os.close(self.fd)  # reader gets EOF -> overlay fades out and quits
            self.fd = None
        if self.proc:
            try:
                self.proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        try:
            os.unlink(FIFO_PATH)
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------- model loading (background)

class ModelLoader(threading.Thread):
    def __init__(self, cfg):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.model = None
        self.error = None
        self.desc = ""

    @staticmethod
    def _preload_cublas() -> bool:
        """ctranslate2 dlopen()s libcublas.so.12; load the pip-wheel copy first so no
        system CUDA toolkit is needed."""
        import ctypes

        try:
            import nvidia.cublas as c

            lib = os.path.join(list(c.__path__)[0], "lib")
            for name in ("libcublasLt.so.12", "libcublas.so.12"):
                ctypes.CDLL(os.path.join(lib, name), mode=ctypes.RTLD_GLOBAL)
            return True
        except Exception as e:
            log("cublas preload failed:", e)
            return False

    def run(self):
        try:
            os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
            os.environ.setdefault("HF_HUB_OFFLINE", "1")  # never hit the network on a key press
            cfg = self.cfg
            want = cfg["device"]
            if want in ("auto", "cuda") and self._preload_cublas():
                devices = ["cuda", "cpu"] if want == "auto" else ["cuda"]
            else:
                devices = ["cpu"]
            import ctranslate2
            from faster_whisper import WhisperModel

            if "cuda" in devices and ctranslate2.get_cuda_device_count() == 0:
                devices = ["cpu"]
            last = None
            for dev in devices:
                ct = cfg["compute_type"]
                if ct == "auto":
                    ct = "int8_float16" if dev == "cuda" else "int8"
                try:
                    t = time.monotonic()
                    m = WhisperModel(cfg["model"], device=dev, compute_type=ct,
                                     cpu_threads=int(cfg["cpu_threads"]), num_workers=1,
                                     local_files_only=_is_cached(cfg["model"]))
                    if cfg["warmup"]:  # first CUDA decode pays kernel/cuBLAS init; do it now
                        import numpy as np

                        list(m.transcribe(np.zeros(RATE // 2, np.float32), language=cfg["language"] or None,
                                          beam_size=1, without_timestamps=True)[0])
                    self.model, self.desc = m, f"{cfg['model']} {dev}/{ct}"
                    log(f"model ready: {self.desc} in {time.monotonic() - t:.2f}s")
                    return
                except Exception as e:  # CUDA OOM / driver trouble -> try next device
                    last = e
                    log(f"load on {dev} failed: {e}")
            raise last or RuntimeError("no device")
        except Exception as e:
            self.error = e


def _is_cached(model: str) -> bool:
    if os.path.isdir(model):
        return True
    try:
        from faster_whisper.utils import download_model

        download_model(model, local_files_only=True)
        return True
    except Exception:
        return False  # first run: allow a one-time download


# ---------------------------------------------------------------- key-state guard

def wait_for_modifiers_released(timeout=1.5):
    """Typing while Super/Ctrl/Alt is still physically held would turn the text into
    shortcuts (Super+Q...). Read key state straight from evdev (needs `input` group)."""
    import glob

    mods = (29, 97, 42, 54, 56, 100, 125, 126)  # ctrl, shift, alt, meta (L/R)
    paths = {os.path.realpath(p) for p in
             glob.glob("/dev/input/by-path/*-event-kbd") + glob.glob("/dev/input/by-id/*-event-kbd")}
    fds = []
    for p in paths:
        try:
            fds.append(os.open(p, os.O_RDONLY | os.O_NONBLOCK))
        except OSError:
            pass
    if not fds:
        time.sleep(0.15)
        return
    eviocgkey = (2 << 30) | (96 << 16) | (ord("E") << 8) | 0x18
    buf = bytearray(96)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            held = False
            for fd in fds:
                try:
                    fcntl.ioctl(fd, eviocgkey, buf)
                except OSError:
                    continue
                if any(buf[k // 8] >> (k % 8) & 1 for k in mods):
                    held = True
                    break
            if not held:
                return
            time.sleep(0.02)
    finally:
        for fd in fds:
            os.close(fd)


# ---------------------------------------------------------------- output

TERMINALS = {"kitty", "foot", "alacritty", "wezterm", "org.wezfurlong.wezterm", "ghostty",
             "com.mitchellh.ghostty", "konsole", "org.kde.konsole", "xterm", "st",
             "org.gnome.terminal", "gnome-terminal-server", "tilix", "terminator"}


def output_text(text: str, cfg):
    if DRY_RUN:
        print(text, flush=True)
        return
    wait_for_modifiers_released()
    if cfg["output"] == "paste":
        _paste(text)
    else:
        cmd = ["wtype"]
        if int(cfg["type_delay_ms"]):
            cmd += ["-d", str(int(cfg["type_delay_ms"]))]
        subprocess.run(cmd + ["-"], input=text.encode(), check=False, timeout=30)


def type_keys(text: str = "", backspaces: int = 0, cfg=None):
    """Live typing: erase `backspaces` characters, then type `text`."""
    if DRY_RUN:
        if backspaces:
            print(f"<BS*{backspaces}>", end="", flush=True)
        print(text, end="", flush=True)
        return
    wait_for_modifiers_released()
    if backspaces:
        subprocess.run(["wtype"] + ["-k", "BackSpace"] * backspaces, check=False, timeout=10)
    if text:
        cmd = ["wtype"]
        if cfg and int(cfg["type_delay_ms"]):
            cmd += ["-d", str(int(cfg["type_delay_ms"]))]
        subprocess.run(cmd + ["-"], input=text.encode(), check=False, timeout=30)


def _paste(text: str):
    old = None
    try:
        types = subprocess.run(["wl-paste", "--list-types"], capture_output=True, timeout=1).stdout.decode()
        if "text/plain" in types:
            old = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, timeout=1).stdout
    except Exception:
        pass
    subprocess.run(["wl-copy"], input=text.encode(), check=False, timeout=2)
    try:
        cls = json.loads(subprocess.run(["hyprctl", "activewindow", "-j"], capture_output=True,
                                        timeout=1).stdout or b"{}").get("class", "")
    except Exception:
        cls = ""
    keys = ["-M", "ctrl"] + (["-M", "shift"] if cls.lower() in TERMINALS else [])
    time.sleep(0.04)
    subprocess.run(["wtype", *keys, "-k", "v", "-m", "ctrl"] + (["-m", "shift"] if len(keys) > 2 else []),
                   check=False, timeout=3)
    if old is not None:
        time.sleep(0.3)  # let the app read the clipboard before restoring it
        subprocess.run(["wl-copy"], input=old, check=False, timeout=2)


# ---------------------------------------------------------------- live transcription

class Live:
    """Audio shared between record() (writer) and the Streamer (reader)."""

    def __init__(self):
        self.buf = bytearray()  # s16le mono, everything recorded so far
        self.last_speech = -1  # sample index of the last frame that was clearly speech
        self.stopped = threading.Event()  # recording has ended; buf is complete


def _norm(word: str) -> str:
    return "".join(c for c in word.lower() if c.isalnum())


class Streamer(threading.Thread):
    """Transcribes while you talk. The audio is cut into phrases at pauses. While a phrase is
    being spoken it is re-decoded every pass (greedy), and the words two consecutive passes
    agree on (LocalAgreement) are committed: typed straight away in live="type" mode. When the
    phrase ends, one careful pass (beam search, earlier phrases as context) gives its final
    text, and any typed word it disagrees with is fixed with backspaces."""

    MAX_PHRASE = 24.0  # whisper sees 30 s at most; force a phrase break before that

    def __init__(self, loader, live, overlay, cfg, cancel, np):
        super().__init__(daemon=True)
        self.loader, self.live, self.overlay, self.cfg, self.cancel, self.np = loader, live, overlay, cfg, cancel, np
        self.typing = cfg["live"] == "type" and cfg["output"] != "paste"
        self.finals: list[str] = []  # final text of each finished phrase
        self.seg_start = 0  # first sample of the phrase being spoken
        self.typed = ""  # what is on screen for the current phrase (with its leading space)
        self.prev: list[str] | None = None  # previous pass's words for the current phrase
        self.error = None

    @property
    def text(self) -> str:
        return " ".join(self.finals)

    def on_screen(self) -> int:
        return len(self.text) + len(self.typed) if self.typing else 0

    def run(self):
        try:
            self._run()
        except Exception as e:  # never leave the main thread hanging
            self.error = e
            log("streamer failed:", repr(e))

    def _audio(self, a: int, b: int):
        raw = bytes(self.live.buf[a * 2: b * 2])
        return self.np.frombuffer(raw, self.np.int16).astype(self.np.float32) / 32768.0

    def _context(self) -> str:
        return " ".join(" ".join(self.finals).split()[-40:])

    def _run(self):
        self.loader.join()  # the model loads while you start talking
        if self.loader.model is None:
            return
        live, interval = self.live, float(self.cfg["live_interval"])
        pause = int(float(self.cfg["phrase_pause"]) * RATE)
        while not self.cancel.is_set():
            done = live.stopped.is_set()
            n = len(live.buf) // 2
            ls = live.last_speech
            if ls < self.seg_start:  # nothing said in this phrase yet: drop leading silence
                if done:
                    return
                if n - self.seg_start > RATE:
                    self.seg_start = n - RATE // 4
                time.sleep(0.05)
                continue
            if done:
                self._finish(min(n, ls + int(0.35 * RATE)))
                return
            if n - ls > pause:
                self._finish(min(n, ls + int(0.35 * RATE)))
                continue
            if n - self.seg_start > self.MAX_PHRASE * RATE:
                self._finish(n)
                continue
            t = time.monotonic()
            if n - self.seg_start > 0.4 * RATE:
                self._partial(n)
            live.stopped.wait(max(0.05, interval - (time.monotonic() - t)))

    def _lead(self) -> str:
        return " " if self.finals else ""

    def _partial(self, n: int):
        audio = self._audio(self.seg_start, n)
        words = transcribe(self.loader.model, audio, self.cfg, beam=1, context=self._context()).split()
        if self.cancel.is_set() or not words:
            return
        agree = 0
        if self.prev:
            for a, b in zip(self.prev, words):
                if _norm(a) != _norm(b):
                    break
                agree += 1
        self.prev = words
        stable = words[: min(agree, len(words) - 1)]  # the last word is still being spoken
        committed = self._lead() + " ".join(stable) if stable else ""
        if self.typing and len(committed) > len(self.typed) and committed.startswith(self.typed):
            type_keys(committed[len(self.typed):], cfg=self.cfg)
            self.typed = committed
        self._caption(" ".join(stable), " ".join(words[len(stable):]))

    def _finish(self, end: int):
        audio = self._audio(self.seg_start, end)
        text = ""
        if trim_to_speech(audio, self.np) is not None:
            t = time.monotonic()
            text = transcribe(self.loader.model, audio, self.cfg, context=self._context())
            log(f"phrase {len(audio) / RATE:.1f}s -> {time.monotonic() - t:.2f}s: {text!r}")
        if self.cancel.is_set():
            return
        final = self._lead() + text if text else ""
        if self.typing and final != self.typed:
            keep = 0
            for a, b in zip(self.typed, final):
                if a != b:
                    break
                keep += 1
            type_keys(final[keep:], backspaces=len(self.typed) - keep, cfg=self.cfg)
        if text:
            self.finals.append(text)
        self.typed, self.prev, self.seg_start = "", None, end
        self._caption("", "")

    def _caption(self, stable: str, tentative: str):
        done = self.text
        conf = (done + " " + stable).strip() if stable else done
        tail = (conf + " " + tentative).strip()
        cut = max(0, len(tail) - 90)  # the overlay shows the last ~90 characters
        if cut:
            cut = tail.find(" ", cut) + 1 or cut
        self.overlay.send(c=conf[cut:] if cut < len(conf) else "", h=tail[max(cut, len(conf)):].strip())


# ---------------------------------------------------------------- main

def main() -> int:
    cfg = load_config()
    lock = acquire_lock()
    if lock is None:
        print("dictate: already running (use `dictate stop`)", file=sys.stderr)
        return 1

    stop = threading.Event()
    cancel = threading.Event()
    signal.signal(signal.SIGUSR1, lambda *_: stop.set())
    for s in (signal.SIGUSR2, signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: (cancel.set(), stop.set()))

    rec = start_recorder(cfg)
    overlay = Overlay(cfg)
    loader = ModelLoader(cfg)
    loader.start()

    import numpy as np  # after the mic is already capturing

    live = Live()
    streamer = None
    if cfg["live"] in ("type", "preview"):
        streamer = Streamer(loader, live, overlay, cfg, cancel, np)
        streamer.start()

    try:
        audio = record(rec, overlay, cfg, stop, cancel, np, live)
        live.stopped.set()
        if cancel.is_set():
            overlay.send(s="cancelled")
            if streamer:  # discard means discard: erase what was typed live
                streamer.join(timeout=3)
                if streamer.on_screen():
                    type_keys(backspaces=streamer.on_screen())
            return 0
        overlay.send(s="transcribing")

        if streamer:
            return finish_live(streamer, loader, overlay, cfg, cancel)

        speech = trim_to_speech(audio, np)
        if speech is None:
            overlay.send(s="empty", msg="No speech heard")
            overlay.close(linger=0.6)
            return 0

        loader.join()
        if loader.model is None:
            overlay.send(s="error", msg=f"Model failed: {loader.error}")
            print(f"dictate: model failed: {loader.error}", file=sys.stderr)
            overlay.close(linger=2.0)
            return 2

        t = time.monotonic()
        text = transcribe(loader.model, speech, cfg)
        log(f"transcribed {len(speech) / RATE:.1f}s in {time.monotonic() - t:.2f}s ({loader.desc}): {text!r}")
        if cancel.is_set():
            return 0
        if not text:
            overlay.send(s="empty", msg="No speech heard")
            overlay.close(linger=0.6)
            return 0

        overlay.send(s="done", text=text)
        output_text(text + (" " if cfg["append_space"] else ""), cfg)
        return 0
    finally:
        if rec.poll() is None:
            rec.terminate()
        overlay.close()


def finish_live(streamer, loader, overlay, cfg, cancel) -> int:
    streamer.join()  # only the last phrase is left to decode
    if loader.model is None or streamer.error:
        err = loader.error or streamer.error
        overlay.send(s="error", msg=f"Model failed: {err}")
        print(f"dictate: model failed: {err}", file=sys.stderr)
        overlay.close(linger=2.0)
        return 2
    text = streamer.text
    log(f"live result ({loader.desc}): {text!r}")
    if cancel.is_set():
        return 0
    if not text:
        overlay.send(s="empty", msg="No speech heard")
        overlay.close(linger=0.6)
        return 0
    overlay.send(s="done", text=text)
    tail = " " if cfg["append_space"] else ""
    if streamer.typing:
        if tail:
            type_keys(tail, cfg=cfg)
    else:
        output_text(text + tail, cfg)
    if DRY_RUN:
        print(flush=True)
    return 0


def record(rec, overlay, cfg, stop, cancel, np, live=None):
    chunk = 512  # 32 ms
    nbands = 16
    win = np.hanning(chunk).astype(np.float32)
    freqs = np.fft.rfftfreq(chunk, 1 / RATE)
    edges = np.geomspace(90, 7000, nbands + 1)
    band_idx = [np.where((freqs >= lo) & (freqs < hi))[0] for lo, hi in zip(edges[:-1], edges[1:])]
    band_idx = [ix if len(ix) else np.array([np.argmin(abs(freqs - lo))]) for ix, lo in zip(band_idx, edges)]
    floor = None
    shown = np.zeros(nbands, np.float32)
    noise_db = None  # adaptive background level, for the overlay's speaking indicator
    last_speech = -1.0
    loud = 0.0

    buf = live.buf if live is not None else bytearray()
    t0 = time.monotonic()
    overlay.send(s="listening")
    last_voice = None
    voiced = False
    fd = rec.stdout.fileno()
    pending = b""
    max_bytes = int(cfg["max_seconds"]) * RATE * 2

    while not stop.is_set():
        try:
            data = os.read(fd, 4096)
        except InterruptedError:
            continue
        if not data:
            break  # recorder died
        buf += data
        pending += data
        if len(pending) < chunk * 2:
            continue
        frame = np.frombuffer(pending[-chunk * 2:], np.int16).astype(np.float32) / 32768.0
        pending = b""

        spec = np.abs(np.fft.rfft(frame * win))
        db = 20 * np.log10(np.array([spec[ix].mean() for ix in band_idx]) + 1e-6)
        floor = db.copy() if floor is None else np.minimum(db, floor + 0.04)  # slow-rising noise floor
        v = np.clip((db - floor - 4) / 32, 0, 1)
        shown = np.where(v > shown, v, shown * 0.78 + v * 0.22)

        rms_db = 20 * np.log10(np.sqrt(np.mean(frame**2)) + 1e-9)
        now = time.monotonic()
        if rms_db > -45:
            voiced, last_voice = True, now
        # speaking = clearly above the room's own noise; held 350 ms so pauses between words don't flicker
        noise_db = rms_db if noise_db is None else min(rms_db, noise_db + 0.03)
        if rms_db > max(noise_db + 9, -52):
            last_speech = now
            if live is not None:
                live.last_speech = len(buf) // 2
        speaking = last_speech >= 0 and now - last_speech < 0.35
        target = float(np.clip((rms_db - noise_db - 6) / 28, 0, 1)) if speaking else 0.0
        loud = target if target > loud else loud * 0.8 + target * 0.2
        overlay.send(b=[round(float(x), 2) for x in shown], t=round(now - t0, 1),
                     v=int(speaking), l=round(loud, 2))

        if len(buf) >= max_bytes:
            break
        sil = float(cfg["silence_stop_seconds"])
        if sil > 0 and voiced and now - last_voice > sil:
            break

    if rec.poll() is None:
        rec.terminate()
    if not cancel.is_set():  # grab whatever is still sitting in the pipe
        try:
            rec.wait(timeout=0.3)
            buf += rec.stdout.read() or b""
        except Exception:
            pass
    return np.frombuffer(bytes(buf[: len(buf) // 2 * 2]), np.int16).astype(np.float32) / 32768.0


def trim_to_speech(audio, np):
    """Energy gate: skip whisper entirely on silence (that's where it hallucinates
    "Thank you."), and trim leading/trailing silence so decoding is shorter."""
    n = 320  # 20 ms
    if len(audio) < RATE // 4:
        return None
    frames = audio[: len(audio) // n * n].reshape(-1, n)
    db = 20 * np.log10(np.sqrt((frames**2).mean(axis=1)) + 1e-9)
    noise = np.percentile(db, 10)
    voiced = np.where(db > max(noise + 12, -50))[0]
    if len(voiced) < 6:  # < 120 ms of anything louder than the room
        return None
    a = max(0, voiced[0] * n - int(0.25 * RATE))
    b = min(len(audio), (voiced[-1] + 1) * n + int(0.35 * RATE))
    return audio[a:b]


HALLUCINATIONS = {"thank you.", "thanks for watching!", "thank you for watching.", "you", "bye.", "."}


def transcribe(model, audio, cfg, beam=None, context="") -> str:
    prompt = " ".join(p for p in (cfg["initial_prompt"], context) if p)
    segments, _ = model.transcribe(
        audio,
        language=cfg["language"] or None,
        beam_size=int(cfg["beam_size"]) if beam is None else beam,
        best_of=1,
        temperature=0.0,  # no fallback re-decodes: predictable latency
        without_timestamps=True,
        condition_on_previous_text=False,
        vad_filter=False,
        initial_prompt=prompt or None,
    )
    parts = []
    for s in segments:
        if s.no_speech_prob > 0.6 and s.avg_logprob < -1.0:
            continue
        parts.append(s.text.strip())
    text = " ".join(p for p in parts if p).strip()
    text = " ".join(text.split())
    if text.lower() in HALLUCINATIONS and len(audio) < 1.5 * RATE:
        return ""
    return text


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # Hard exit: the model thread may still be inside ctranslate2/CUDA (e.g. "no speech" right
    # after start), and normal interpreter teardown would abort there. It's also faster.
    os._exit(code)
