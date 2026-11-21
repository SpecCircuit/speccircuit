"""Fetch the pinned Node.js tarball, verify its SHA-256, and unpack it to /opt/node.

Run once at image build time by the Containerfile. The slim base ships no xz binary, so the
.tar.xz is unpacked with the stdlib (lzma + tarfile) using the 3.12 "data" extraction filter.
"""

import hashlib
import io
import os
import sys
import tarfile
import urllib.request

version, expected = sys.argv[1], sys.argv[2]
top = f"node-v{version}-linux-x64"
url = f"https://nodejs.org/dist/v{version}/{top}.tar.xz"
with urllib.request.urlopen(url, timeout=120) as response:
    data = response.read()
digest = hashlib.sha256(data).hexdigest()
if digest != expected:
    raise SystemExit(f"node tarball digest {digest} does not match pinned {expected}")
with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as archive:
    for member in archive.getmembers():
        if member.name != top and not member.name.startswith(top + "/"):
            raise SystemExit(f"unexpected tarball entry {member.name}")
    archive.extractall("/opt", filter="data")
os.rename(f"/opt/{top}", "/opt/node")
