"""The console's pause control and observer hooks in the real scheduler."""

import io
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np

from lumine2_client.console.app import Hub, LogTee, host_allowed, response_step
from lumine2_client.env.action_continuity import ContinuitySettings

REPLY = ("<|action_start|>12 -4 0<|action_sep|> W<|action_sep|> W<|action_sep|> W Shift"
         "<|action_sep|> W<|action_sep|><|action_sep|> LB<|action_end|>")


class FakeModel:
    """Answers like an instant-mode server, counting requests."""

    mode = "instant"
    last_reasoning_context = None

    def __init__(self):
        self.requests = 0
        self.last_request_timing = None

    def reset(self):
        pass

    def reset_context(self):
        pass

    def complete(self, messages, **_):
        self.requests += 1
        time.sleep(0.02)
        self.last_request_timing = {"server_timing": {"server_total_ms": 15.0},
                                    "server_metrics": {"prefill_ms": 9.0, "decode_ms": 5.0, "kv": 100 * self.requests}}
        return REPLY


class ConsoleControlTests(unittest.TestCase):
    def run_loop_in_thread(self, game, model, args):
        from lumine2_client.run import run_loop

        result = {}

        def target():
            try:
                run_loop(game, model, args, io.StringIO(), system_prompt="test")
            except BaseException as exc:  # KeyboardInterrupt on stop
                result["exit"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, result

    def wait_until(self, condition, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.01)
        return False

    def test_pause_stops_requests_and_resume_continues(self):
        import cv2
        from lumine2_client.console.demo import DemoGameEnv

        with tempfile.TemporaryDirectory() as directory:
            for n in range(3):
                cv2.imwrite(str(Path(directory) / f"f{n}.jpg"), np.full((90, 160, 3), n * 60, np.uint8))
            stop = threading.Event()
            game = DemoGameEnv(directory, stop)
            model = FakeModel()
            events = []
            control = threading.Event()
            args = SimpleNamespace(instruction="test", user_mouse_pause_ms=0, action_continuity=ContinuitySettings(),
                                   action_profile={}, max_steps=0, handoff_release_keys=frozenset({"w"}),
                                   control=control, observer=lambda kind, record: events.append((kind, dict(record))))
            thread, result = self.run_loop_in_thread(game, model, args)
            try:
                self.assertTrue(self.wait_until(lambda: model.requests >= 3))
                control.set()
                self.assertTrue(self.wait_until(lambda: any(kind == "paused" for kind, _ in events)))
                time.sleep(0.1)  # let an in-flight request finish
                paused_at = model.requests
                time.sleep(0.5)
                self.assertEqual(model.requests, paused_at, "no requests while paused")
                self.assertEqual(game.active_keys, set(), "paused agent holds no keys")
                control.clear()
                self.assertTrue(self.wait_until(lambda: model.requests >= paused_at + 3))
                self.assertTrue(any(kind == "resumed" for kind, _ in events))
            finally:
                stop.set()
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertIsInstance(result.get("exit"), KeyboardInterrupt)

        responses = [record for kind, record in events if kind == "response"]
        actions = [record for kind, record in events if kind == "action"]
        self.assertTrue(responses and actions)
        step = response_step(responses[0])
        self.assertEqual(sorted(step["act"][2][1]), ["shift", "w"])
        self.assertEqual(sum(mouse[0] for mouse, _ in step["act"]), 12)
        self.assertEqual(step["act"][5][1], ["LMB"])
        self.assertEqual(step["prefill"], 9.0)
        self.assertEqual(step["srv"], 15.0)
        self.assertIn(actions[0]["action_status"], {"executed", "discarded", "interrupted"})

    def test_pause_before_the_first_frame_sends_nothing(self):
        from lumine2_client.console.demo import DemoGameEnv
        import cv2

        with tempfile.TemporaryDirectory() as directory:
            cv2.imwrite(str(Path(directory) / "f.jpg"), np.zeros((90, 160, 3), np.uint8))
            stop = threading.Event()
            model = FakeModel()
            control = threading.Event()
            control.set()
            args = SimpleNamespace(instruction="test", user_mouse_pause_ms=0, action_continuity=ContinuitySettings(),
                                   action_profile={}, max_steps=0, handoff_release_keys=frozenset(),
                                   control=control, observer=None)
            thread, _ = self.run_loop_in_thread(DemoGameEnv(directory, stop), model, args)
            time.sleep(0.4)
            self.assertEqual(model.requests, 0)
            control.clear()
            self.assertTrue(self.wait_until(lambda: model.requests >= 1))
            stop.set()
            thread.join(5)


class FrozenTerminal:
    """A Windows console with text selected: every write waits until Esc."""

    def __init__(self):
        self.released = threading.Event()
        self.text = []

    def write(self, text):
        self.released.wait()
        self.text.append(text)

    def flush(self):
        self.released.wait()


class ConsoleOutputTests(unittest.TestCase):
    def test_a_frozen_terminal_does_not_stall_the_agent(self):
        terminal, hub = FrozenTerminal(), Hub()
        tee = LogTee(terminal, hub)
        started = time.perf_counter()
        print("Instruction: explore", file=tee, flush=True)
        self.assertLess(time.perf_counter() - started, 0.5)
        self.assertEqual(hub.snapshot()["logs"][-1]["text"], "Instruction: explore")
        terminal.released.set()  # Esc: the terminal catches up
        deadline = time.time() + 2
        while not terminal.text and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual("".join(terminal.text), "Instruction: explore\n")


class ConsoleHostTests(unittest.TestCase):
    def test_hosts_on_the_local_network_are_allowed(self):
        for host in ("localhost:8790", "127.0.0.1:8790", "192.168.0.20:8790", "gamepc:8790",
                     "gamepc.tail1234.ts.net:8790", "[::1]:8790", "gamepc.local"):
            with self.subTest(host=host):
                self.assertTrue(host_allowed(host))

    def test_other_domains_are_refused(self):
        for host in ("evil.example.com", "attacker.com:8790", ""):
            with self.subTest(host=host):
                self.assertFalse(host_allowed(host))


class ConsolePromptApiTests(unittest.TestCase):
    """The prompt editor's endpoints, over HTTP like the page uses them."""

    def setUp(self):
        from unittest.mock import patch

        from lumine2_client import games
        from lumine2_client.cli import list_games
        from lumine2_client.console import app

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for target, name, value in ((games, "USER_GAME_ROOT", Path(directory.name) / "games"),
                                    (app, "SETTINGS_PATH", Path(directory.name) / "console.json")):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        game_list = list_games()
        hub = Hub()
        session = app.Session(hub, app.load_settings(game_list), game_list)
        app.Handler.console = app.Console(session, hub)
        self.server = app.ConsoleServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def request(self, path, body=None):
        import json
        import urllib.error
        import urllib.request

        headers = {"X-Lumine-Console": "1", "Content-Type": "application/json"} if body is not None else {}
        data = json.dumps(body).encode() if body is not None else None
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, data, headers)) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_edit_and_restore_a_prompt(self):
        status, prompt = self.request("/api/prompt/genshin_impact_en")
        self.assertEqual(status, 200)
        self.assertFalse(prompt["edited"])
        self.assertEqual(prompt["text"], prompt["original"])
        status, saved = self.request("/api/prompts/save", {"game": "genshin_impact_en",
                                                           "text": prompt["text"] + "\n\n**Tips**\n- Stay on roads."})
        self.assertEqual(status, 200)
        self.assertTrue(saved["prompt"]["edited"])
        self.assertTrue(saved["settings"]["game_info"]["genshin_impact_en"]["prompt_edited"])
        self.assertTrue(self.request("/api/prompt/genshin_impact_en")[1]["text"].endswith("- Stay on roads."))
        status, restored = self.request("/api/prompts/reset", {"game": "genshin_impact_en"})
        self.assertEqual(status, 200)
        self.assertFalse(restored["prompt"]["edited"])
        self.assertEqual(restored["prompt"]["text"], prompt["original"])

    def test_server_notes_are_saved_for_how_to_start(self):
        from lumine2_client.cli import list_games
        from lumine2_client.console import app

        notes = "Open http://launcher:7880 \r\nand press Start on Lumine2. "
        status, body = self.request("/api/settings", {"server_help": notes})
        self.assertEqual(status, 200)
        self.assertEqual(body["settings"]["server_help"], "Open http://launcher:7880 \nand press Start on Lumine2.")
        self.assertEqual(app.load_settings(list_games())["server_help"], body["settings"]["server_help"])
        status, body = self.request("/api/settings", {"server_help": "x" * (app.SERVER_HELP_MAX + 1)})
        self.assertEqual(status, 400)
        self.assertIn("under", body["error"])

    def test_bad_requests_are_refused(self):
        self.assertEqual(self.request("/api/prompt/no_such_game_en")[0], 404)
        self.assertEqual(self.request("/api/prompts/save", {"game": "../config", "text": "x"})[0], 400)
        status, body = self.request("/api/prompts/save", {"game": "genshin_impact_en", "text": " "})
        self.assertEqual(status, 400)
        self.assertIn("empty", body["error"])


if __name__ == "__main__":
    unittest.main()
