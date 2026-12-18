import base64
import glob
import os
import zlib

payload = ""
for path in sorted(glob.glob("core.pyz.*")):
    with open(path, "r", encoding="ascii") as f:
        payload += f.read()

if not payload and os.path.exists("core.pyz"):
    with open("core.pyz", "r", encoding="ascii") as f:
        payload = f.read()

source = zlib.decompress(base64.b64decode(payload))
exec(compile(source, "core.py", "exec"))
EOF