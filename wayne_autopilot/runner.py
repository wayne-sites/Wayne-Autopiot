"""Single-threaded background runner; execution is delegated to an explicit callback."""

from __future__ import annotations

import threading
from collections.abc import Callable

from .models import Goal
from .store import GoalStore


class Autopilot:
    """Persistent goal runner with one in-flight job per instance."""

    def __init__(
        self,
        store: GoalStore,
        processor: Callable[[Goal], str],
        poll_seconds: float = 15.0,
        lease_seconds: int = 300,
    ) -> None:
        if not callable(processor):
            raise TypeError("O Autopilot precisa de um processador explícito.")
        self.store = store
        self.processor = processor
        self.poll_seconds = max(2.0, min(float(poll_seconds), 300.0))
        self.lease_seconds = max(30, min(int(lease_seconds), 3600))
        self._stop = threading.Event()
        self._run_lock = threading.Lock()
        self._thread_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def add_goal(
        self,
        title: str,
        objective: str,
        cadence: str = "daily",
    ) -> Goal:
        return self.store.add_goal(title, objective, cadence=cadence)

    def pause_goal(self, goal_id: str) -> bool:
        return self.store.pause_goal(goal_id)

    def resume_goal(self, goal_id: str) -> bool:
        return self.store.resume_goal(goal_id)

    def run_now(self, goal_id: str) -> bool:
        return self.store.schedule_now(goal_id)

    def run_due_once(self) -> bool:
        if not self._run_lock.acquire(blocking=False):
            return False
        try:
            claimed = self.store.claim_due(lease_seconds=self.lease_seconds)
            if claimed is None:
                return False
            goal, run_id = claimed
            try:
                result = self.processor(goal)
                if not isinstance(result, str) or not result.strip():
                    raise ValueError("O processador não devolveu um checkpoint válido.")
                self.store.complete(goal.id, run_id, result)
            except Exception as exc:  # noqa: BLE001 - processor failures must become persisted retries.
                message = f"{type(exc).__name__}: {exc}"
                self.store.fail(goal.id, run_id, message)
            return True
        finally:
            self._run_lock.release()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_due_once()
            self._stop.wait(self.poll_seconds)

    def start(self) -> bool:
        with self._thread_lock:
            if self.running:
                return False
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name="wayne-autopilot",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.1, min(float(timeout), 10.0)))
