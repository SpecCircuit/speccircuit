"""Typed refusals raised by program services; ``code`` is the stable machine reason."""

from __future__ import annotations


class ProgramRefusal(Exception):
    """A request the program refuses. Messages never quote behavior content or source."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


class UnknownProjectError(ProgramRefusal):
    def __init__(self) -> None:
        super().__init__("unknown_project", "project does not exist")


class UnknownBehaviorError(ProgramRefusal):
    def __init__(self) -> None:
        super().__init__("unknown_behavior", "project behavior does not exist")


class AccessLostError(ProgramRefusal):
    def __init__(self) -> None:
        super().__init__("access_lost", "repository access was lost; history is hidden")


class WritesDisabledError(ProgramRefusal):
    def __init__(self) -> None:
        super().__init__("writes_disabled", "program writes are disabled by configuration")


__all__ = [
    "AccessLostError",
    "ProgramRefusal",
    "UnknownBehaviorError",
    "UnknownProjectError",
    "WritesDisabledError",
]
