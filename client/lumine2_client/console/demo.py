"""A stand-in game for trying the console without a game or input access.

It replays saved screenshots (any folder of .jpg/.png files) as observations
and only times the model's actions: no key or mouse input is ever sent.
"""

from pathlib import Path
import threading
import time

from lumine2_client.model.action_protocol import ACTION_FPS

FRAME_SUFFIXES = {".jpg", ".jpeg", ".png"}


class DemoGameEnv:
    def __init__(self, frames_dir, stop_event=None, *, frame_interval=0.2):
        import cv2

        self._cv2 = cv2
        self.paths = sorted(p for p in Path(frames_dir).iterdir() if p.suffix.lower() in FRAME_SUFFIXES)
        if not self.paths:
            raise RuntimeError(f"No .jpg or .png frames in {frames_dir}")
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self.action_duration = 1 / ACTION_FPS
        self.frame_interval = frame_interval
        self.active_keys = set()
        self.running = True
        self.started = time.monotonic()
        self.frame_num = 0
        print(f"Demo game: replaying {len(self.paths)} frames from {frames_dir}; no input is sent.", flush=True)

    def _check_stop(self):
        if self.stop_event.is_set():
            raise KeyboardInterrupt
        if not self.running:
            raise RuntimeError("Environment is closed")

    def _wait(self, seconds):
        if self.stop_event.wait(max(0, seconds)):
            raise KeyboardInterrupt

    def _check_realtime_input(self):
        self._check_stop()

    def observe(self):
        self._check_stop()
        # Advance with wall time, like a live capture would.
        index = int((time.monotonic() - self.started) / self.frame_interval) % len(self.paths)
        frame = self._cv2.imread(str(self.paths[index]))
        if frame is None:
            raise RuntimeError(f"Cannot read frame {self.paths[index]}")
        self.frame_num += 1
        return frame, {"observation_captured_at_unix": time.time(),
                       "observation_frame_id": self.frame_num,
                       "observation_age_ms": 0.0}

    def reset(self, seed=None, options=None):
        self._check_stop()
        self._execute_no_op_action()
        return self.observe()[0]

    def step(self, action, *, keep_inputs=None, on_slice=None, on_batch_complete=None):
        retain = False
        try:
            for (mouse, keys) in action:
                started = time.monotonic()
                self._check_realtime_input()
                self.active_keys = {key if key in {"LMB", "MMB", "RMB"} else key.lower() for key in keys}
                if on_slice is not None:
                    on_slice((mouse, keys))
                self._wait(started + self.action_duration - time.monotonic())
            if on_batch_complete is not None:
                on_batch_complete()
            retain = bool(keep_inputs()) if keep_inputs is not None else False
        finally:
            if not retain:
                self._execute_no_op_action()

    def _release_keys(self, keys):
        self.active_keys -= set(keys)

    def _execute_no_op_action(self):
        self.active_keys.clear()

    def continuity_focus(self):
        return None

    def continuity_observation(self, visual_feedback):
        return None

    def close(self):
        self.running = False
        self.active_keys.clear()
