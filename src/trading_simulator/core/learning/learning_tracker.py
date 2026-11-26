"""Lightweight in-memory learning progress tracker; persistence is a later schema decision."""

from collections import Counter
from threading import RLock
from uuid import UUID


class LearningTracker:
    """Record event counts by user and lesson with O(1) average updates/lookups."""

    def __init__(self) -> None:
        self._counts: Counter[tuple[UUID, str]] = Counter()
        self._lock = RLock()

    def record(self, user_id: UUID, lesson_id: str) -> int:
        if not lesson_id.strip():
            raise ValueError("lesson_id cannot be empty.")
        with self._lock:
            self._counts[(user_id, lesson_id)] += 1
            return self._counts[(user_id, lesson_id)]

    def progress(self, user_id: UUID) -> dict[str, int]:
        """Return one user's lesson counts in O(n) over recorded lessons."""
        with self._lock:
            return {lesson: count for (owner, lesson), count in self._counts.items()
                    if owner == user_id}
