"""Stato del job USB e modifiche recenti per i client web."""

from collections import deque
from uuid import uuid4


class SyncProgress:
    def __init__(self, interval_minutes: int):
        self.instance = uuid4().hex
        self.revision = 0
        self.events = deque(maxlen=4096)
        self.enabled = interval_minutes > 0
        self.running = False
        self.phase = "idle" if self.enabled else "disabled"
        self.total = None
        self.completed = 0
        self.downloaded = 0
        self.failed = 0
        self.manifest_errors = 0
        self.usb_manifest_errors = None
        self.current = None

    def start(self):
        self.running = True
        self.phase = "manifest"
        self.total = None
        self.completed = self.downloaded = self.failed = self.manifest_errors = 0
        self.current = None

    def emit(self, kind: str, clip_id: str, **data):
        self.revision += 1
        self.events.append({"revision": self.revision, "kind": kind, "id": clip_id, **data})

    def finish(self, phase: str):
        self.running = False
        self.phase = phase
        self.current = None

    def snapshot(self, after: int | None, instance: str | None):
        reset = after is not None and (
            instance != self.instance or after > self.revision
            or (self.events and after < self.events[0]["revision"] - 1)
        )
        return {
            "instance": self.instance, "revision": self.revision, "reset": bool(reset),
            "enabled": self.enabled, "running": self.running, "phase": self.phase,
            "total": self.total, "completed": self.completed, "downloaded": self.downloaded,
            "failed": self.failed, "manifest_errors": self.manifest_errors,
            "usb_manifest_errors": self.usb_manifest_errors,
            "current": self.current,
            "changes": [] if after is None or reset else [
                event for event in self.events if event["revision"] > after
            ],
        }
