import re

file_path = "uv.lock"
with open(file_path, encoding="utf-8") as f:
    content = f.read()

# Replace the simple registry URL
content = content.replace(
    "https://nexus.global.lmco.com/repository/pypi-proxy/simple/",
    "https://pypi.org/simple/",
)

# Replace the package download URLs
# From: https://nexus.global.lmco.com/repository/pypi-proxy/packages/PACKAGE/VERSION/FILE
# To:   https://files.pythonhosted.org/packages/PACKAGE/VERSION/FILE
content = re.sub(
    r"https://nexus\.global\.lmco\.com/repository/pypi-proxy/packages/([^/]+/[^/]+/[^/]+)",
    r"https://files.pythonhosted.org/packages/\1",
    content,
)

with open(file_path, "w", encoding="utf-8") as f:
    f.write(content)

print("Successfully neutralized Nexus URLs in uv.lock")
