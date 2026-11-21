"""Self-contained archive extractor executed *inside* the sandbox, never on the host.

``SOURCE`` is passed verbatim to ``python3 -c`` in the container. It reads a tar stream from
stdin, validates every member against the immutable-revision contract, and extracts into the
workspace. Any violation exits non-zero with a short code on stderr before a single approved
command runs. It imports only the standard library and nothing from this repository.

An optional fifth argument ``1`` strips exactly one provider-generated top-level directory
(the GitHub tarball layout): every member must sit under the same first segment, that
directory itself is skipped, and anything outside it is rejected as ``prefix_mismatch``.
Path, symlink, and size checks then apply to the stripped path. Compression is detected
by ``tarfile`` (``r|*``), so a gzip stream is read the same way as a plain tar.
"""

from __future__ import annotations

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_REJECTED = 3
EXIT_IO = 4

SOURCE = r"""
import os
import posixpath
import sys
import tarfile

EXIT_USAGE = 2
EXIT_REJECTED = 3
EXIT_IO = 4


def reject(code):
    sys.stderr.write(code + "\n")
    sys.stderr.flush()
    sys.exit(EXIT_REJECTED)


def normalized(name):
    if "\x00" in name:
        reject("nul_in_path")
    if "\\" in name:
        reject("backslash_in_path")
    if name.startswith("/"):
        reject("absolute_path")
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        reject("drive_path")
    stripped = name[2:] if name.startswith("./") else name
    if stripped.endswith("/"):
        stripped = stripped[:-1]
    if stripped in ("", "."):
        return ""
    parts = stripped.split("/")
    for part in parts:
        if part == "":
            reject("empty_segment")
        if part == ".":
            reject("dot_segment")
        if part == "..":
            reject("parent_segment")
    if posixpath.normpath(stripped) != stripped:
        reject("unnormalized_path")
    return stripped


def strip_prefix(path, member, state):
    head, sep, rest = path.partition("/")
    if state["prefix"] is None:
        state["prefix"] = head
    elif head != state["prefix"]:
        reject("prefix_mismatch")
    if not sep:
        if member.isdir():
            return ""
        reject("prefix_mismatch")
    return rest


def main(argv):
    if len(argv) not in (5, 6):
        sys.stderr.write("usage\n")
        sys.exit(EXIT_USAGE)
    dest = argv[1]
    try:
        max_entries = int(argv[2])
        max_entry_bytes = int(argv[3])
        max_total_bytes = int(argv[4])
        strip = int(argv[5]) if len(argv) == 6 else 0
    except ValueError:
        sys.stderr.write("usage\n")
        sys.exit(EXIT_USAGE)
    if strip not in (0, 1):
        sys.stderr.write("usage\n")
        sys.exit(EXIT_USAGE)
    state = {"prefix": None}
    if not os.path.isabs(dest) or not os.path.isdir(dest):
        reject("dest_missing")
    seen = set()
    entries = 0
    total = 0
    try:
        tar = tarfile.open(mode="r|*", fileobj=sys.stdin.buffer)
    except (tarfile.TarError, OSError):
        reject("not_tar")
    try:
        for member in tar:
            entries += 1
            if entries > max_entries:
                reject("entries_exceeded")
            if member.issym():
                pass
            elif member.islnk():
                reject("hardlink")
            elif member.isfifo():
                reject("fifo")
            elif member.isdev() or member.ischr() or member.isblk():
                reject("device")
            elif not (member.isreg() or member.isdir()):
                reject("unsupported_type")
            if member.type == tarfile.GNUTYPE_SPARSE or member.sparse:
                reject("unsupported_type")
            path = normalized(member.name)
            if strip and path != "":
                path = strip_prefix(path, member, state)
            if path == "":
                if member.isdir():
                    continue
                reject("empty_path")
            if path in seen:
                reject("duplicate_path")
            seen.add(path)
            if member.size < 0 or member.size > max_entry_bytes:
                reject("entry_too_large")
            total += member.size
            if total > max_total_bytes:
                reject("total_too_large")
            if member.issym():
                target = member.linkname
                if "\x00" in target or "\\" in target:
                    reject("symlink_target")
                if target.startswith("/") or target == "":
                    reject("symlink_target")
                resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
                if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
                    reject("symlink_target")
            member.name = path
            member.uid = os.getuid()
            member.gid = os.getgid()
            member.uname = ""
            member.gname = ""
            member.mode = member.mode & 0o777
            try:
                tar.extract(member, path=dest, set_attrs=False, filter="data")
            except tarfile.FilterError:
                reject("filter_rejected")
            except (tarfile.TarError, OSError):
                sys.stderr.write("io_error\n")
                sys.exit(EXIT_IO)
            if member.isreg():
                extracted = os.path.join(dest, path)
                if os.path.islink(extracted) or not os.path.isfile(extracted):
                    reject("extracted_type_mismatch")
                os.chmod(extracted, member.mode | 0o600)
            elif member.isdir():
                os.chmod(os.path.join(dest, path), (member.mode | 0o700) & 0o777)
    except (tarfile.TarError, OSError):
        reject("not_tar")
    finally:
        try:
            tar.close()
        except (tarfile.TarError, OSError):
            pass
    sys.stdout.write(str(len(seen)) + "\n")
    sys.exit(0)


main(sys.argv)
"""

__all__ = ["EXIT_IO", "EXIT_OK", "EXIT_REJECTED", "EXIT_USAGE", "SOURCE"]
