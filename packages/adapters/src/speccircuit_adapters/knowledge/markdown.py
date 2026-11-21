"""Root-constrained, git-friendly markdown knowledge store."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from speccircuit_adapters.observability import AdapterObserver
from speccircuit_core.events import EventType, Recorder
from speccircuit_core.models import KnowledgeNote, KnowledgeRef, OperationContext

_HEADER_PREFIX = "<!-- speccircuit-knowledge: "
_HEADER_SUFFIX = " -->"
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


class MarkdownKnowledgeStore:
    """Persist normalized knowledge notes as atomic UTF-8 markdown files."""

    def __init__(self, *, root: str | Path, recorder: Recorder) -> None:
        root_path = Path(root).expanduser()
        root_path.mkdir(parents=True, exist_ok=True)
        self._root = root_path.resolve(strict=True)
        if not self._root.is_dir():
            raise ValueError("knowledge root must be a directory")
        self._recorder = recorder
        self._observer = AdapterObserver(recorder, "markdown_knowledge")

    def write(self, note: KnowledgeNote, context: OperationContext) -> KnowledgeRef:
        del context
        operation = "write"
        with self._observer.action(operation):
            path = self._path_for_key(note.key)
            self._prepare_parent(path.parent)
            if path.is_symlink():
                raise ValueError("knowledge path must not be a symbolic link")
            content = self._serialize(note)
            data = content.encode("utf-8")
            temporary: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=path.parent,
                    prefix=f".{path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    temporary = handle.name
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
                temporary = None
            finally:
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)
            relative = path.relative_to(self._root).as_posix()
            digest = hashlib.sha256(data).hexdigest()
            self._recorder.record(
                EventType.KNOWLEDGE_WRITTEN,
                {
                    "adapter": "markdown_knowledge",
                    "operation": operation,
                    "path": relative,
                    "kind": "markdown",
                    "title": note.title,
                    "byte_count": len(data),
                    "content_hash": digest,
                },
            )
            return KnowledgeRef(
                key=note.key,
                path=relative,
                title=note.title,
                snippet=self._snippet(note.body),
            )

    def get(self, key: str, context: OperationContext) -> KnowledgeNote | None:
        del context
        with self._observer.action("get"):
            path = self._path_for_key(key)
            if not path.exists():
                return None
            return self._read_note(path, key)

    def search(
        self,
        query: str,
        context: OperationContext,
        *,
        limit: int = 10,
    ) -> tuple[KnowledgeRef, ...]:
        del context
        with self._observer.action("search"):
            if limit < 0:
                raise ValueError("search limit must be nonnegative")
            if limit == 0:
                return ()
            needle = query.casefold()
            matches: list[KnowledgeRef] = []
            for path in self._markdown_paths():
                relative = path.relative_to(self._root)
                fallback_key = relative.as_posix().removesuffix(".md")
                note = self._read_note(path, fallback_key)
                haystack = "\n".join((note.title, note.body, " ".join(note.tags))).casefold()
                if needle in haystack:
                    matches.append(
                        KnowledgeRef(
                            key=note.key,
                            path=relative.as_posix(),
                            title=note.title,
                            snippet=self._snippet(note.body),
                        )
                    )
                    if len(matches) == limit:
                        break
            return tuple(matches)

    def _path_for_key(self, key: str) -> Path:
        if not key or "\\" in key or "\x00" in key:
            raise ValueError("knowledge key is not repository-safe")
        pure = PurePosixPath(key)
        if pure.is_absolute() or any(
            part in {"", ".", ".."} or not _SAFE_SEGMENT.fullmatch(part) or part.startswith(".")
            for part in pure.parts
        ):
            raise ValueError("knowledge key is not repository-safe")
        parts = list(pure.parts)
        filename = parts[-1] if parts[-1].endswith(".md") else f"{parts[-1]}.md"
        path = self._root.joinpath(*parts[:-1], filename)
        resolved_parent = path.parent.resolve(strict=False)
        if not resolved_parent.is_relative_to(self._root):
            raise ValueError("knowledge path escapes the configured root")
        return path

    def _prepare_parent(self, parent: Path) -> None:
        relative = parent.relative_to(self._root)
        current = self._root
        for part in relative.parts:
            current = current / part
            if current.exists() and current.is_symlink():
                raise ValueError("knowledge path must not traverse a symbolic link")
            current.mkdir(exist_ok=True)
        if not parent.resolve(strict=True).is_relative_to(self._root):
            raise ValueError("knowledge path escapes the configured root")

    def _read_note(self, path: Path, key: str) -> KnowledgeNote:
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(self._root):
            raise ValueError("knowledge path must not escape through a symbolic link")
        return self._deserialize(key, path.read_text(encoding="utf-8"))

    def _markdown_paths(self) -> tuple[Path, ...]:
        paths: list[Path] = []
        for directory, directories, files in os.walk(self._root, followlinks=False):
            base = Path(directory)
            directories[:] = sorted(
                name
                for name in directories
                if not name.startswith(".") and not (base / name).is_symlink()
            )
            for name in sorted(files):
                path = base / name
                if name.endswith(".md") and not name.startswith(".") and not path.is_symlink():
                    paths.append(path)
        return tuple(sorted(paths, key=lambda item: item.relative_to(self._root).as_posix()))

    @staticmethod
    def _serialize(note: KnowledgeNote) -> str:
        metadata = json.dumps(
            {
                "key": note.key,
                "metadata": note.metadata,
                "tags": list(note.tags),
                "title": note.title,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        encoded = base64.urlsafe_b64encode(metadata).decode("ascii")
        return f"{_HEADER_PREFIX}{encoded}{_HEADER_SUFFIX}\n# {note.title}\n\n{note.body}"

    @staticmethod
    def _deserialize(key: str, content: str) -> KnowledgeNote:
        first, separator, rest = content.partition("\n")
        if first.startswith(_HEADER_PREFIX) and first.endswith(_HEADER_SUFFIX):
            encoded = first[len(_HEADER_PREFIX) : -len(_HEADER_SUFFIX)]
            try:
                decoded = base64.urlsafe_b64decode(encoded.encode("ascii"))
                header = json.loads(decoded)
            except (UnicodeError, ValueError):
                header = {}
            if isinstance(header, dict):
                stored_key = str(header.get("key") or key)
                title = str(header.get("title") or stored_key.rsplit("/", 1)[-1])
                tags_value = header.get("tags", ())
                tags = tuple(str(tag) for tag in tags_value) if isinstance(tags_value, list) else ()
                metadata_value = header.get("metadata", {})
                metadata: dict[str, Any] = (
                    metadata_value if isinstance(metadata_value, dict) else {}
                )
                heading = f"# {title}\n\n"
                body = rest.removeprefix(heading) if separator else ""
                return KnowledgeNote(
                    key=stored_key,
                    title=title,
                    body=body,
                    tags=tags,
                    metadata=metadata,
                )
        lines = content.splitlines()
        title = next((line[2:].strip() for line in lines if line.startswith("# ")), key)
        return KnowledgeNote(key=key, title=title, body=content)

    @staticmethod
    def _snippet(body: str) -> str:
        return " ".join(body.split())[:160]
