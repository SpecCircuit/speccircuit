"""Process-wide serialization of program writes (single-process SQLite).

Compare-and-swap in the store is the correctness guarantee; this lock additionally makes
an idempotency check and the write it guards one step for concurrent requests inside the
one API process, so a lost race returns a typed outcome instead of an insert conflict.
"""

from __future__ import annotations

import threading

PROGRAM_WRITE_LOCK = threading.RLock()

__all__ = ["PROGRAM_WRITE_LOCK"]
