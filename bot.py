import base64
import glob
import lzma
import os
import re
import zlib


def _read(path):
    with open(path, "r", encoding="ascii") as f:
        return "".join(f.read().split())


def _key(path):
    m = re.search(r"(\d+)$", path)
    return int(m.group(1)) if m else -1


def _load_source():
    # Preferred: single lzma payload split into core.xz.b64.* parts.
    xz_parts = sorted(glob.glob("core.xz.b64.*"), key=_key)
    xz_payload = "".join(_read(p) for p in xz_parts)
    if not xz_payload and os.path.exists("core.xz.b64"):
        xz_payload = _read("core.xz.b64")
    if xz_payload:
        return lzma.decompress(base64.b64decode(xz_payload))
    # Legacy fallback: zlib payload split into core.pyz.* parts.
    payload = "".join(_read(p) for p in sorted(glob.glob("core.pyz.*"), key=_key))
    if not payload and os.path.exists("core.pyz"):
        payload = _read("core.pyz")
    if payload:
        return zlib.decompress(base64.b64decode(payload))
    return None


source = _load_source()
if source is None:
    raise SystemExit("No bot payload found (core.xz.b64.* / core.pyz.*)")

exec(compile(source, "core.py", "exec"))
