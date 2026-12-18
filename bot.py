import base64
import zlib

with open("core.pyz", "r", encoding="ascii") as f:
    payload = f.read()
source = zlib.decompress(base64.b64decode(payload))
exec(compile(source, "core.py", "exec"))
