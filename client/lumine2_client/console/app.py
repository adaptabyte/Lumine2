"""Lumine2 Console: start, pause and watch the agent from a browser.

    python -m lumine2_client.console                 # serves http://<this PC>:8790
    python -m lumine2_client.console --server URL    # remember the model server
    python -m lumine2_client.console --demo FRAMES   # no game: replay screenshots

The agent runs inside this process (the same code as run.py), so the page
sees every step as it happens: the frame the model saw, its thoughts, the
six action slices and where each step's time went.
"""

import argparse
import base64
from collections import OrderedDict, deque
from datetime import datetime
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import socket
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from lumine2_client.paths import CLIENT_ROOT

STATIC_ROOT = Path(__file__).resolve().with_name("static")
SETTINGS_PATH = CLIENT_ROOT / "console.json"
DEFAULT_PORT = 8790
FRAME_SIZES = ("640x360", "864x480", "960x540", "1280x720")
MOUSE_PAUSE_MS = 750
SERVER_HELP_MAX = 1500  # characters of "how to start the server" notes shown in How to Start
MAX_STEPS = 600
MAX_LOGS = 500
RECENT_FRAMES = 48
THOUGHT_FRAMES = 120
STEP_LINE = re.compile(r"^\[[^\]]{8,40}\] Step: \d+")
# Fixed types: Windows can map .js to text/plain in the registry, and with
# nosniff a browser would then refuse to run the page's script.
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
    ".webmanifest": "application/manifest+json", ".json": "application/json; charset=utf-8",
}


# --------------------------------------------------------------------------
# Settings

def _default_game(games):
    for name in ("genshin_impact_en", "genshin_impact_cn"):
        if name in games:
            return name
    return games[0] if games else None


def load_settings(games):
    settings = {"server_url": "", "game": _default_game(games), "frame_size": "960x540",
                "mouse_pause": False, "instruction": "", "recent": [], "server_help": ""}
    try:
        stored = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            settings.update({k: v for k, v in stored.items() if k in settings})
    except (OSError, ValueError):
        pass
    if settings["game"] not in games:
        settings["game"] = _default_game(games)
    if settings["frame_size"] not in FRAME_SIZES:
        settings["frame_size"] = "960x540"
    if not isinstance(settings["server_help"], str):
        settings["server_help"] = ""
    return settings


def save_settings(settings):
    try:
        SETTINGS_PATH.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"Console: cannot save settings to {SETTINGS_PATH}: {exc}", flush=True)


def effective_server_url(settings):
    from lumine2_client.model import client as model_client

    if settings.get("server_url"):
        return settings["server_url"]
    model_client._load_dotenv()
    return model_client._getenv("MODEL_API_URL", "MODEL_BASE_URL", default=model_client.DEFAULT_BASE_URL)


def game_instructions(games):
    """Each game's default instruction: config.json, then the custom game's own."""
    from lumine2_client.games import user_game_settings

    try:
        from lumine2_client.config import read_config

        config = read_config(None, games)
    except Exception:
        return {}
    defaults = {}
    for game in games:
        try:
            custom = user_game_settings(game)
        except (OSError, ValueError):
            custom = {}
        defaults[game] = config["games"].get(game, {}).get(
            "instruction", custom.get("instruction", config["default_instruction"]))
    return defaults


_BUILTIN_NAMES = {"genshin_impact": "Genshin Impact", "cyberpunk_2077": "Cyberpunk 2077",
                  "spider_man_2": "Spider-Man 2", "hollow_knight": "Hollow Knight"}


def game_info(games):
    """Display name, language and kind of every game, for the page."""
    from lumine2_client.games import has_edited_prompt, is_user_game, load_user_game

    info = {}
    for game in games:
        match = re.fullmatch(r"(.*?)[_-](en|cn|zh)", game)
        base, lang = (match.group(1), match.group(2)) if match else (game, "")
        entry = {"lang": "English" if lang == "en" else "Chinese" if lang in ("cn", "zh") else "",
                 "custom": False, "editable": lang == "en", "prompt_edited": has_edited_prompt(game)}
        if is_user_game(game):
            try:
                entry.update(name=load_user_game(game)["name"], custom=True, editable=True)
            except (OSError, ValueError):
                entry.update(name=game, custom=True, broken=True)
        else:
            entry["name"] = _BUILTIN_NAMES.get(base) or base.replace("_", " ").title()
        info[game] = entry
    return info


def game_details(game, games):
    """Everything the page's game editor shows: a custom game, or a built-in
    English game as the start of a custom copy."""
    from lumine2_client.cli import GAME_ROOT
    from lumine2_client.games import builtin_game_details, is_user_game, load_user_game, user_game_settings

    if game not in games:
        raise ConsoleError("Unknown game", 404)
    if is_user_game(game):
        data = load_user_game(game)
        data.setdefault("process_name", "")
        data.setdefault("instruction", "")
        return dict(data, game=game, custom=True)
    details = builtin_game_details((GAME_ROOT / f"{game}.txt").read_text(encoding="utf-8-sig"))
    if details is None:
        raise ConsoleError("This game's prompt can't be edited here", 404)
    from lumine2_client.config import read_config

    section = read_config(None, games)["games"].get(game, {})
    return dict(details, game=game, custom=False, process_name=section.get("process_name", ""),
                instruction=game_instructions(games).get(game, ""))


def prompt_details(game, games):
    """A game's prompt for the page's prompt editor: what the model reads now,
    and the original it came from."""
    from lumine2_client.games import MAX_PROMPT, game_prompt, original_game_prompt

    if game not in games:
        raise ConsoleError("Unknown game", 404)
    text, path, edited = game_prompt(game)
    try:
        original, _ = original_game_prompt(game)
    except ValueError:
        original = ""
    try:
        path = path.relative_to(CLIENT_ROOT)  # games/prompts/<game>.txt, as the user finds it
    except ValueError:
        pass
    return {"game": game, "text": text, "original": original, "edited": edited,
            "path": str(path), "max_length": MAX_PROMPT}


# Windows that are never games, left out of the program picker.
_NOT_GAMES = {
    "explorer.exe", "applicationframehost.exe", "textinputhost.exe", "systemsettings.exe", "searchhost.exe",
    "startmenuexperiencehost.exe", "shellexperiencehost.exe", "lockapp.exe", "conhost.exe",
    "windowsterminal.exe", "openconsole.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "python.exe",
    "pythonw.exe", "taskmgr.exe", "nvidia overlay.exe", "nvidia share.exe", "gamebar.exe",
    "widgets.exe", "tailscale-ipn.exe",
}


def running_programs():
    """Programs with a visible window on this PC, for picking a game's process name.
    Returns None where this is not supported (anything but Windows)."""
    if sys.platform != "win32":
        return None
    import psutil
    import win32gui
    import win32process

    found = {}

    def visit(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd).strip()
            if not title:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid == os.getpid():
                return True
            name = psutil.Process(pid).name()
        except Exception:
            return True
        if name.casefold() not in _NOT_GAMES:
            found.setdefault(name, title)
        return True

    win32gui.EnumWindows(visit, None)
    return [{"process": name, "title": title} for name, title in sorted(found.items(), key=lambda kv: kv[0].casefold())]


# --------------------------------------------------------------------------
# Hub: recent steps, frames and log lines, pushed to every open page

class Subscriber:
    def __init__(self):
        self.queue = queue.Queue(maxsize=4000)
        self.alive = True


class Hub:
    def __init__(self):
        self.lock = threading.Lock()
        self.steps = OrderedDict()
        self.logs = deque(maxlen=MAX_LOGS)
        self.recent_frames = OrderedDict()
        self.thought_frames = OrderedDict()
        self.subscribers = set()
        self.run = 0

    # Subscribers -----------------------------------------------------------
    def subscribe(self):
        sub = Subscriber()
        with self.lock:
            self.subscribers.add(sub)
        return sub

    def unsubscribe(self, sub):
        sub.alive = False
        with self.lock:
            self.subscribers.discard(sub)

    def publish(self, event, data):
        payload = f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'), ensure_ascii=False)}\n\n"
        payload = payload.encode("utf-8")
        with self.lock:
            subs = list(self.subscribers)
        for sub in subs:
            try:
                sub.queue.put_nowait(payload)
            except queue.Full:
                self.unsubscribe(sub)  # A stalled page reconnects and gets a fresh snapshot.

    # Data --------------------------------------------------------------------
    def new_run(self, run):
        with self.lock:
            self.run = run
            self.steps.clear()
            self.recent_frames.clear()
            self.thought_frames.clear()
        self.publish("reset", {"run": run})

    def log(self, text, level=None):
        text = text.rstrip()
        if not text:
            return
        if level is None:
            lowered = text.lower()
            if "traceback" in lowered or "error" in lowered or "failed" in lowered:
                level = "error"
            elif lowered.startswith(("warning", "[paused")) or "stale" in lowered:
                level = "warn"
            else:
                level = "info"
        line = {"t": time.time(), "text": text, "level": level}
        with self.lock:
            self.logs.append(line)
        self.publish("log", line)

    def frame(self, run, index):
        with self.lock:
            key = (run, index)
            return self.recent_frames.get(key) or self.thought_frames.get(key)

    def upsert_step(self, run, step, frame=None):
        with self.lock:
            if run != self.run:
                return None
            key = step["i"]
            merged = dict(self.steps.get(key, {}), **step)
            self.steps[key] = merged
            self.steps.move_to_end(key)
            while len(self.steps) > MAX_STEPS:
                self.steps.popitem(last=False)
            if frame is not None:
                store = self.thought_frames if merged.get("think") else self.recent_frames
                store[(run, key)] = frame
                limit = THOUGHT_FRAMES if store is self.thought_frames else RECENT_FRAMES
                while len(store) > limit:
                    store.popitem(last=False)
        self.publish("step", merged)
        return merged

    def snapshot(self):
        with self.lock:
            return {"run": self.run, "steps": list(self.steps.values()), "logs": list(self.logs)}


class TerminalWriter:
    """Write to the terminal from a background thread.

    A Windows console window stops every write to it while text is selected
    in it (QuickEdit), until Esc. Writing directly would freeze the agent
    mid-step; this way only the terminal falls behind, and output that piles
    up meanwhile is dropped."""

    MAX_PENDING = 2000

    def __init__(self, stream):
        self.stream = stream
        self.pending = queue.Queue(self.MAX_PENDING)
        self.dropped = 0
        threading.Thread(target=self._drain, name="lumine2-console-terminal", daemon=True).start()

    def write(self, text):
        if self.stream is None or not text:
            return len(text or "")
        try:
            self.pending.put_nowait(text)
        except queue.Full:
            self.dropped += 1
        return len(text)

    def flush(self):
        pass  # the writer flushes after every write

    def _drain(self):
        while True:
            text = self.pending.get()
            if self.dropped:
                text = f"[{self.dropped} lines not shown here while the window was paused]\n" + text
                self.dropped = 0
            try:
                self.stream.write(text)
                self.stream.flush()
            except Exception:
                pass

    def __getattr__(self, name):
        return getattr(self.stream, name)


class LogTee:
    """Copy the agent's console output to the page, line by line."""

    def __init__(self, stream, hub):
        self.stream = stream if isinstance(stream, TerminalWriter) or stream is None else TerminalWriter(stream)
        self.hub = hub
        self.buffer = ""
        self.lock = threading.Lock()

    def write(self, text):
        if self.stream is not None:
            self.stream.write(text)
        with self.lock:
            self.buffer += text
            lines = self.buffer.split("\n")
            self.buffer = lines.pop()
        for line in lines:
            # Per-step lines duplicate the Steps tab; keep them in the terminal only.
            if not STEP_LINE.match(line):
                self.hub.log(line)
        return len(text)

    def flush(self):
        pass  # TerminalWriter flushes as it writes

    def __getattr__(self, name):
        return getattr(self.stream, name)


# --------------------------------------------------------------------------
# Steps

def _number(value, digits=1):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), digits)


def _actions(action):
    slices = []
    for item in action or []:
        try:
            (dx, dy, wheel), keys = item
            slices.append([[int(dx), int(dy), int(wheel)], [str(key) for key in keys]])
        except (TypeError, ValueError):
            continue
    return slices


def response_step(record):
    timing = record.get("transport_timing") or {}
    server = timing.get("server_timing") or {}
    metrics = timing.get("server_metrics") or {}
    received = record.get("response_received_at_unix") or record.get("inference_finished_at_unix")
    step = {
        "i": record.get("observation_index"),
        "t": _number(received, 3) or round(time.time(), 3),
        "lat": _number(record.get("inference_latency_ms")),
        "think": bool(record.get("reasoning_emitted")),
        "thought": record.get("thought") or "",
        "act": _actions(record.get("action_string")),
        "raw": record.get("raw_output"),
        "status": record.get("action_status"),
        "err": record.get("error"),
        "srv": _number(server.get("server_total_ms")),
        "pre": _number(metrics.get("preprocess_ms")),
        "prefill": _number(metrics.get("prefill_ms")),
        "decode": _number(metrics.get("decode_ms")),
        "gpu": _number(metrics.get("gpu_wall_ms")),
        "tin": metrics.get("n_prefill_tok"),
        "timg": metrics.get("n_image_tok"),
        "tout": metrics.get("n_generated"),
        "dsteps": metrics.get("decode_steps"),
        "accept": _number(metrics.get("accept_rate"), 3),
        "kv": metrics.get("kv"),
        "forced": metrics.get("forced_thinking"),
        "age": _number(record.get("observation_age_ms")),
    }
    return step


def action_step(record):
    return {
        "i": record.get("observation_index"),
        "status": record.get("action_status"),
        "act_ms": _number(record.get("action_slices_duration_ms")),
        "overrun": _number(record.get("action_overrun_ms")),
        "grace": _number(record.get("action_input_grace_ms")),
        "aerr": record.get("action_error"),
    }


# --------------------------------------------------------------------------
# Session: one agent run at a time

class ConsoleError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class Session:
    def __init__(self, hub, settings, games, demo_frames=None):
        self.hub = hub
        self.settings = settings
        self.games = games
        self.demo_frames = demo_frames
        self.lock = threading.Lock()
        self.control = threading.Event()
        self.thread = None
        self.stop_controller = None
        self.stop_requested = False
        self.phase = "idle"
        self.error = None
        self.run = 0
        self.started_at = None
        self.paused_by = None
        self.paused_since = None
        self.paused_total = 0.0
        self.instruction = None
        self.game = None
        self.log_path = None
        self.health = {"ok": None}
        self.health_lock = threading.Lock()

    # State -------------------------------------------------------------------
    def snapshot(self):
        with self.lock:
            state = self.phase
            if state in ("starting", "running") and self.paused_by:
                state = "paused"
            return {
                "state": state, "phase": self.phase, "error": self.error, "run": self.run,
                "started_at": self.started_at, "paused_by": self.paused_by,
                "paused_since": self.paused_since, "paused_total": self.paused_total,
                "instruction": self.instruction, "game": self.game,
                "log_path": str(self.log_path) if self.log_path else None,
                "demo": self.demo_frames is not None, "now": time.time(),
            }

    def publish_state(self):
        self.hub.publish("state", self.snapshot())

    def public_settings(self):
        from lumine2_client.games import KEY_NAMES

        defaults = game_instructions(self.games)
        return dict(self.settings, server_effective=effective_server_url(self.settings),
                    games=self.games, frame_sizes=FRAME_SIZES, defaults=defaults,
                    game_info=game_info(self.games), key_names=KEY_NAMES,
                    programs_supported=sys.platform == "win32")

    def refresh_games(self):
        from lumine2_client.cli import list_games

        self.games = list_games()
        if self.settings.get("game") not in self.games:
            self.settings["game"] = _default_game(self.games)
            save_settings(self.settings)

    # Commands ----------------------------------------------------------------
    def start(self, instruction=None):
        from lumine2_client.cli import parse_args

        settings = self.settings
        instruction = (instruction or "").strip() or settings.get("instruction") or None
        with self.lock:
            if self.phase not in ("idle", "error"):
                raise ConsoleError("Lumine2 is already running.")
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            log_path = CLIENT_ROOT / "execution_data" / f"console_{stamp}.jsonl"
            argv = ["--game", settings["game"], "--frame-size", settings["frame_size"],
                    "--start-delay", "1", "--execution-data-path", str(log_path),
                    "--user-mouse-pause-ms", str(MOUSE_PAUSE_MS if settings.get("mouse_pause") else 0)]
            if instruction:
                argv += ["--instruction", instruction]
            if settings.get("server_url"):
                argv += ["--model-api-url", settings["server_url"]]
            try:
                args = _parse_quietly(parse_args, argv)
            except ValueError as exc:
                raise ConsoleError(str(exc)) from None
            self.run += 1
            run = self.run
            self.control.clear()
            self.stop_controller = None
            self.stop_requested = False
            self.phase = "starting"
            self.error = None
            self.started_at = time.time()
            self.paused_by = None
            self.paused_since = None
            self.paused_total = 0.0
            self.instruction = instruction
            self.game = settings["game"]
            self.log_path = log_path
            args.control = self.control
            args.observer = self._observer(run)
            self.thread = threading.Thread(target=self._run, args=(args, run),
                                           name="lumine2-console-run", daemon=True)
        if instruction:
            recent = [instruction] + [x for x in settings.get("recent", []) if x != instruction]
            settings["recent"] = recent[:6]
            settings["instruction"] = instruction
            save_settings(settings)
        self.hub.new_run(run)
        self.hub.log(f"Console: starting run {run}" + (" (demo)" if self.demo_frames else ""), "info")
        self.thread.start()
        self.publish_state()

    def pause(self):
        with self.lock:
            if self.phase not in ("starting", "running"):
                raise ConsoleError("Lumine2 is not running.")
            if not self.control.is_set():
                self.control.set()
                self._mark_paused("console")
        self.publish_state()

    def resume(self):
        with self.lock:
            if self.phase not in ("starting", "running"):
                raise ConsoleError("Lumine2 is not running.")
            self.control.clear()
            if self.paused_by == "console":
                self._mark_resumed()
        self.publish_state()

    def stop(self):
        with self.lock:
            if self.phase not in ("starting", "running"):
                return
            self.phase = "stopping"
            self.stop_requested = True
            if self.stop_controller is not None:
                self.stop_controller.event.set()
            self.control.clear()
        self.publish_state()

    def join(self, timeout):
        thread = self.thread
        if thread is not None:
            thread.join(timeout)

    def _mark_paused(self, reason):
        if self.paused_by is None:
            self.paused_since = time.time()
        self.paused_by = reason

    def _mark_resumed(self):
        if self.paused_since is not None:
            self.paused_total += time.time() - self.paused_since
        self.paused_by = None
        self.paused_since = None

    # Agent thread --------------------------------------------------------------
    def _observer(self, run):
        hub = self.hub

        def observe(kind, record):
            if kind == "response":
                frame = record.get("processed_frame")
                data = None
                if isinstance(frame, str) and frame:
                    try:
                        data = base64.b64decode(frame)
                    except ValueError:
                        data = None
                step = response_step(record)
                step["frame"] = data is not None
                hub.upsert_step(run, step, data)
                with self.lock:
                    became_running = self.run == run and self.phase == "starting"
                    if became_running:
                        self.phase = "running"
                if became_running:
                    self.publish_state()
            elif kind in ("action", "executing"):
                step = action_step(record)
                if kind == "executing":
                    step["exec_t"] = round(time.time(), 3)
                hub.upsert_step(run, step)
            elif kind in ("paused", "resumed"):
                with self.lock:
                    if self.run != run:
                        return
                    if kind == "paused" and record.get("reason") == "mouse":
                        self._mark_paused("mouse")
                    elif kind == "resumed" and self.paused_by == "mouse":
                        self._mark_resumed()
                self.publish_state()

        return observe

    def _run(self, args, run):
        from lumine2_client.cli import run_evaluation
        from lumine2_client.run import run_loop

        session = self

        class Hooks:
            def on_stop_controller(self, stop):
                with session.lock:
                    session.stop_controller = stop
                    if session.stop_requested:
                        stop.event.set()

            open_game = None

        hooks = Hooks()
        if self.demo_frames is not None:
            from lumine2_client.console.demo import DemoGameEnv

            hooks.open_game = lambda stop_event: DemoGameEnv(self.demo_frames, stop_event)
        error = None
        try:
            run_evaluation(run_loop, args=args, hooks=hooks)
        except SystemExit as exc:
            error = f"Invalid settings ({exc})"
        except BaseException as exc:  # noqa: BLE001 - shown on the page
            error = friendly_error(exc)
            traceback.print_exc()
        with self.lock:
            if self.run == run:
                self.phase = "error" if error else "idle"
                self.error = error
                if self.paused_by:
                    self._mark_resumed()
                self.stop_controller = None
        if error:
            self.hub.log(f"Console: run {run} ended with an error: {error}", "error")
        else:
            self.hub.log(f"Console: run {run} stopped", "info")
        self.publish_state()

    # Model server health -------------------------------------------------------
    def probe_health(self):
        """Read the server's /health. Skipped while a run is active: the
        engine answers it between steps and it is not worth any latency."""
        with self.lock:
            busy = self.phase in ("starting", "running", "stopping")
        if busy:
            return dict(self.health, skipped=True)
        import requests
        from lumine2_client.model.client import ModelClient

        url = effective_server_url(self.settings)
        result = {"url": url, "checked_at": time.time()}
        try:
            client = ModelClient(url, "Lumine2")
            health_url = client._service_route("/health")
            started = time.perf_counter()
            response = requests.get(health_url, timeout=5)
            elapsed = (time.perf_counter() - started) * 1000
            response.raise_for_status()
            body = response.json()
            result.update(ok=True, ms=round(elapsed, 1),
                          reasoning=body.get("reasoning"), tp_size=body.get("tp_size"),
                          gpu=body.get("gpu"), engine=body.get("engine"),
                          max_len=body.get("max_len"), kv_seq=body.get("kv_seq"),
                          busy=body.get("busy"))
        except Exception as exc:  # noqa: BLE001 - shown on the page
            result.update(ok=False, error=_short_error(exc))
        with self.health_lock:
            self.health = result
        self.hub.publish("health", result)
        return result


def friendly_error(exc):
    """One readable sentence for the page; the full traceback stays in the log."""
    text = str(exc)
    if "Cannot read model server configuration" in text or "Server reset failed" in text:
        return f"Can't reach the model server: {_short_error(exc)}. Check the URL in Settings."
    if "Model API" in text and ("request failed" in text or "HTTP" in text):
        return f"The model server stopped answering: {_short_error(exc)}"
    if "No visible window for running game process" in text:
        return "The game isn't running. Open it on the PC, then press Start."
    if "Multiple games match" in text:
        return "More than one game window is open. Close the extra one and press Start."
    if "window is not focused" in text.lower() or "focus" in text.lower() and "game" in text.lower():
        return f"The game window lost focus: {text[:160]}"
    name = type(exc).__name__
    return f"{name}: {text[:200]}" if text else name


def _short_error(exc):
    text = str(exc)
    match = re.search(r"\[Errno -?\d+\] ([^'\")]+)|(Max retries exceeded)|(timed out)", text)
    if "NameResolution" in text or "getaddrinfo" in text:
        return "that server name was not found"
    if "Connection refused" in text or "actively refused" in text:
        return "connection refused (is the server running?)"
    if "CERTIFICATE" in text.upper() or "SSLError" in text:
        return "the HTTPS certificate was not accepted"
    if "Read timed out" in text or "ConnectTimeout" in text:
        return "it timed out"
    if match and "timed out" in text:
        return "it timed out"
    return (text[:160] + "…") if len(text) > 160 else text


def _game_error(exc):
    """A validation error from games.py, in the words the game sheet uses."""
    text = str(exc).replace("custom game: ", "")
    for field, label in (("process_name", "Program"), ("instruction", "Default task"),
                         ("controls", "Controls"), ("name", "Name")):
        if text.startswith(field):
            text = label + text[len(field):]
            break
    return text.replace("name and process_name", "Name and Program")


def _parse_quietly(parse_args, argv):
    import contextlib
    import io

    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return parse_args(argv)
    except SystemExit:
        message = err.getvalue().strip().splitlines()
        raise ValueError(message[-1] if message else "Invalid settings") from None


# --------------------------------------------------------------------------
# HTTP

_LOCAL_SUFFIXES = (".ts.net", ".local", ".lan", ".home", ".home.arpa", ".internal")


def host_allowed(host):
    """Refuse DNS-rebinding requests: only IPs, single-label names, localhost,
    Tailscale (*.ts.net) and local domains may address the console."""
    if not host:
        return False
    name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
    name = name.strip("[]").lower().rstrip(".")
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return "." not in name or name.endswith(_LOCAL_SUFFIXES)


class Handler(BaseHTTPRequestHandler):
    server_version = "Lumine2Console/1.0"
    protocol_version = "HTTP/1.1"
    console = None  # set by serve()

    def log_message(self, fmt, *args):
        pass  # Keep the terminal for the agent's own output.

    # Helpers -------------------------------------------------------------------
    def _send(self, status, body=b"", content_type="application/json; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, status=200):
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   headers={"Cache-Control": "no-store"})

    def _error(self, status, message):
        self._json({"error": message}, status)

    def _guard(self):
        if not host_allowed(self.headers.get("Host", "")):
            self._error(421, "Unknown host")
            return False
        return True

    # GET -------------------------------------------------------------------------
    def do_GET(self):
        if not self._guard():
            return
        path = urlsplit(self.path).path
        session, hub = self.console.session, self.console.hub
        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/api/state":
            session.refresh_games()  # pick up game files added or removed by hand
            return self._json({"session": session.snapshot(), "settings": session.public_settings(),
                               "health": session.health, **hub.snapshot()})
        if path == "/api/events":
            return self._events()
        if path == "/api/health":
            return self._json(session.probe_health())
        if path == "/api/windows":
            return self._programs()
        match = re.fullmatch(r"/api/game/([A-Za-z0-9_-]{1,80})", path)
        if match:
            try:
                return self._json(game_details(match.group(1), session.games))
            except ConsoleError as exc:
                return self._error(exc.status, str(exc))
            except (OSError, ValueError) as exc:
                return self._error(500, _short_error(exc))
        match = re.fullmatch(r"/api/prompt/([A-Za-z0-9_-]{1,80})", path)
        if match:
            try:
                return self._json(prompt_details(match.group(1), session.games))
            except ConsoleError as exc:
                return self._error(exc.status, str(exc))
            except (OSError, ValueError) as exc:
                return self._error(500, _short_error(exc))
        match = re.fullmatch(r"/api/frame/(\d+)/(\d+)\.jpg", path)
        if match:
            data = hub.frame(int(match.group(1)), int(match.group(2)))
            if data is None:
                return self._error(404, "Frame no longer kept")
            return self._send(200, data, "image/jpeg",
                              {"Cache-Control": "private, max-age=86400, immutable"})
        return self._error(404, "Not found")

    do_HEAD = do_GET

    def _programs(self):
        try:
            programs = running_programs()
        except Exception as exc:  # pywin32 or psutil missing, access denied...
            return self._json({"supported": False, "error": _short_error(exc), "programs": []})
        if programs is None:
            return self._json({"supported": False, "programs": []})
        return self._json({"supported": True, "programs": programs})

    def _static(self, name):
        target = (STATIC_ROOT / name).resolve()
        if STATIC_ROOT not in target.parents or not target.is_file():
            return self._error(404, "Not found")
        content_type = CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        headers = {"Cache-Control": "no-cache"}
        if target.name == "index.html":
            headers["Content-Security-Policy"] = (
                "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; connect-src 'self'; frame-ancestors 'none'")
        return self._send(200, target.read_bytes(), content_type, headers)

    def _events(self):
        hub, session = self.console.hub, self.console.session
        sub = hub.subscribe()
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            session.refresh_games()
            snapshot = {"session": session.snapshot(), "settings": session.public_settings(),
                        "health": session.health, **hub.snapshot()}
            first = json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False)
            self.wfile.write(f"retry: 1500\nevent: snapshot\ndata: {first}\n\n".encode("utf-8"))
            self.wfile.flush()
            while sub.alive and not self.console.closing.is_set():
                try:
                    payload = sub.queue.get(timeout=15)
                except queue.Empty:
                    payload = b": keep-alive\n\n"
                self.wfile.write(payload)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            hub.unsubscribe(sub)

    # POST ------------------------------------------------------------------------
    def do_POST(self):
        if not self._guard():
            return
        # A custom header and JSON body keep other sites' pages from posting here.
        if self.headers.get("X-Lumine-Console") != "1":
            return self._error(403, "Missing console header")
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._error(415, "Expected JSON")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 64 * 1024:
                return self._error(413, "Too large")
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._error(400, "Invalid JSON")
        session = self.console.session
        path = urlsplit(self.path).path
        try:
            if path == "/api/start":
                instruction = body.get("instruction")
                if instruction is not None and not isinstance(instruction, str):
                    raise ConsoleError("instruction must be text")
                session.start(instruction)
            elif path == "/api/pause":
                session.pause()
            elif path == "/api/resume":
                session.resume()
            elif path == "/api/stop":
                session.stop()
            elif path == "/api/settings":
                self._update_settings(body)
                return self._json({"settings": session.public_settings()})
            elif path == "/api/games/save":
                game = self._save_game(body)
                return self._json({"game": game, "settings": session.public_settings()})
            elif path == "/api/games/delete":
                self._delete_game(body)
                return self._json({"settings": session.public_settings()})
            elif path in ("/api/prompts/save", "/api/prompts/reset"):
                prompt = self._save_prompt(body, reset=path.endswith("/reset"))
                return self._json({"prompt": prompt, "settings": session.public_settings()})
            else:
                return self._error(404, "Not found")
        except ConsoleError as exc:
            return self._error(exc.status, str(exc))
        return self._json({"session": session.snapshot()})

    def _update_settings(self, body):
        session = self.console.session
        settings = session.settings
        changes = {}
        if "server_url" in body:
            url = str(body["server_url"] or "").strip()
            if url:
                from lumine2_client.model.client import normalize_endpoint

                try:
                    url = normalize_endpoint(url)
                except ValueError as exc:
                    raise ConsoleError(f"Server URL: {exc}") from None
            changes["server_url"] = url
        if "game" in body:
            if body["game"] not in session.games:
                raise ConsoleError("Unknown game")
            changes["game"] = body["game"]
            if body["game"] != settings.get("game") and "instruction" not in body:
                # A task written for one game rarely suits another: fall back
                # to the new game's default task.
                changes["instruction"] = ""
        if "frame_size" in body:
            if body["frame_size"] not in FRAME_SIZES:
                raise ConsoleError("Unsupported frame size")
            changes["frame_size"] = body["frame_size"]
        if "mouse_pause" in body:
            changes["mouse_pause"] = bool(body["mouse_pause"])
        if "instruction" in body:
            changes["instruction"] = str(body["instruction"] or "").strip()
        if "server_help" in body:
            # Notes on how this setup starts the model server (a launcher page, a
            # command): local to this PC, shown as step 1 of How to Start.
            text = str(body["server_help"] or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if len(text) > SERVER_HELP_MAX:
                raise ConsoleError(f"Keep the server notes under {SERVER_HELP_MAX} characters.", 400)
            changes["server_help"] = text
        settings.update(changes)
        save_settings(settings)
        self.console.hub.publish("settings", session.public_settings())
        if "server_url" in changes:
            threading.Thread(target=session.probe_health, daemon=True).start()


    def _save_game(self, body):
        from lumine2_client import games as custom

        session = self.console.session
        game = body.get("game")
        if game is not None and not custom.is_user_game(game):
            raise ConsoleError("Only custom games can be changed. Save a copy instead.")
        data = {key: body.get(key) for key in ("name", "process_name", "instruction", "controls")}
        if game is not None:
            # Keep settings the page doesn't edit, such as handoff_release_keys.
            try:
                kept = custom.load_user_game(game)
            except (OSError, ValueError):
                kept = {}
            if "handoff_release_keys" in kept:
                data["handoff_release_keys"] = kept["handoff_release_keys"]
        with session.lock:
            if game is not None and session.phase not in ("idle", "error") and session.game == game:
                raise ConsoleError("Stop Lumine2 before changing the game it is playing.")
        try:
            game = custom.save_user_game(data, game=game, taken=session.games)
        except ValueError as exc:
            raise ConsoleError(_game_error(exc), 400) from None
        except OSError as exc:
            raise ConsoleError(f"Could not save the game: {_short_error(exc)}", 500) from None
        session.refresh_games()
        if body.get("select", True):
            if game != session.settings.get("game"):
                session.settings["instruction"] = ""
            session.settings["game"] = game
            save_settings(session.settings)
        self.console.hub.log(f"Console: saved custom game {game}", "info")
        self.console.hub.publish("settings", session.public_settings())
        return game

    def _delete_game(self, body):
        from lumine2_client import games as custom

        session = self.console.session
        game = body.get("game")
        if not isinstance(game, str) or not custom.is_user_game(game):
            raise ConsoleError("Only custom games can be deleted.", 400)
        with session.lock:
            if session.phase not in ("idle", "error") and session.game == game:
                raise ConsoleError("Stop Lumine2 before deleting the game it is playing.")
        try:
            custom.delete_user_game(game)
        except (OSError, ValueError) as exc:
            raise ConsoleError(f"Could not delete the game: {_short_error(exc)}", 500) from None
        was_selected = session.settings.get("game") == game
        session.refresh_games()
        if was_selected:
            session.settings["instruction"] = ""
            save_settings(session.settings)
        self.console.hub.log(f"Console: deleted custom game {game}", "info")
        self.console.hub.publish("settings", session.public_settings())


    def _save_prompt(self, body, reset):
        from lumine2_client import games as custom

        session = self.console.session
        game = body.get("game")
        if not isinstance(game, str) or game not in session.games:
            raise ConsoleError("Unknown game", 400)
        try:
            if reset:
                custom.delete_edited_prompt(game)
            else:
                custom.save_edited_prompt(game, body.get("text"))
            prompt = prompt_details(game, session.games)
        except ValueError as exc:
            raise ConsoleError(str(exc), 400) from None
        except OSError as exc:
            raise ConsoleError(f"Could not save the prompt: {_short_error(exc)}", 500) from None
        if reset:
            note = "restored the original prompt"
        else:
            note = "saved an edited prompt" if prompt["edited"] else "prompt matches the original again"
        self.console.hub.log(f"Console: {game}: {note}", "info")
        self.console.hub.publish("settings", session.public_settings())
        return prompt


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR would let a second console bind the same port.
    allow_reuse_address = sys.platform != "win32"


class Console:
    def __init__(self, session, hub):
        self.session = session
        self.hub = hub
        self.closing = threading.Event()


def local_addresses():
    addresses = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addresses.add(info[4][0])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # no packet is sent
            addresses.add(probe.getsockname()[0])
    except OSError:
        pass
    return sorted(a for a in addresses if not a.startswith("127."))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Lumine2 Console: control and watch the agent from a browser.")
    parser.add_argument("--host", default="0.0.0.0", help="Address to listen on (default: all)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--server", metavar="URL", help="Model server URL to remember (MODEL_API_URL)")
    parser.add_argument("--demo", metavar="FRAMES_DIR", type=Path,
                        help="Replay screenshots from a folder instead of controlling a game; sends no input")
    options = parser.parse_args(argv)

    from lumine2_client.cli import list_games

    games = list_games()
    settings = load_settings(games)
    if options.server:
        from lumine2_client.model.client import normalize_endpoint

        settings["server_url"] = normalize_endpoint(options.server)
        save_settings(settings)
    if options.demo is not None and not options.demo.is_dir():
        parser.error(f"--demo: {options.demo} is not a folder")

    hub = Hub()
    sys.stdout = LogTee(sys.stdout, hub)
    if sys.stderr is not None:
        sys.stderr = TerminalWriter(sys.stderr)
    session = Session(hub, settings, games, demo_frames=options.demo)
    console = Console(session, hub)
    Handler.console = console
    try:
        httpd = ConsoleServer((options.host, options.port), Handler)
    except OSError as exc:
        print(f"Cannot listen on {options.host}:{options.port}: {exc}", flush=True)
        return 1
    threading.Thread(target=session.probe_health, daemon=True).start()
    print("Lumine2 Console is ready. Open it on your phone or any browser on your network:", flush=True)
    print(f"  http://localhost:{options.port}", flush=True)
    host = socket.gethostname()
    print(f"  http://{host.lower()}:{options.port}", flush=True)
    for address in local_addresses():
        print(f"  http://{address}:{options.port}", flush=True)
    if options.demo is not None:
        print(f"Demo mode: replaying {options.demo}; no keyboard or mouse input is sent.", flush=True)
    print("Press Ctrl+C here to quit (the agent is stopped first).", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        console.closing.set()
        session.stop()
        session.join(10)
        httpd.server_close()
        print("Console closed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
