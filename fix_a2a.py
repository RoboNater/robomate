import re

INTERNAL_PACKAGE = "a2a-sdk"
INTERNAL_INDEX = "https://nexus.global.lmco.com/repository/pypi-proxy/simple/"
PUBLIC_INDEX = "https://pypi.org/simple/"

with open("uv.lock", "r", encoding="utf-8") as f:
    lines = f.readlines()

new_lines = []
for line in lines:
    if INTERNAL_PACKAGE in line and f"index = \"{PUBLIC_INDEX}\"" in line:
        line = line.replace(PUBLIC_INDEX, INTERNAL_INDEX)
    new_lines.append(line)

with open("uv.lock", "w", encoding="utf-8") as f:
    f.writelines(new_lines)

