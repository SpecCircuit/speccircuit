"""Explicit text/binary classification for provider file content.

Binary content is never decoded as text: a NUL byte or bytes that are not valid UTF-8
raise ``BinaryContentError`` instead of being turned into replacement characters that
would then reach a prompt, a graph, or a comparison as if they were source.
"""

from __future__ import annotations

from speccircuit_core.ports import BinaryContentError


def decode_text_content(data: bytes) -> str:
    """Return ``data`` as strict UTF-8 text, or raise ``BinaryContentError``."""

    if b"\x00" in data:
        raise BinaryContentError("nul_byte")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise BinaryContentError("invalid_utf8") from None


__all__ = ["decode_text_content"]
