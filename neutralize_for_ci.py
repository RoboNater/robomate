import json
import os
import re
import urllib.request

INTERNAL_PACKAGE = "a2a-sdk"
NEXUS_URL_PREFIX = "https://nexus.global.lmco.com/repository/pypi-proxy/packages/"
PYPI_URL_PREFIX = "https://files.pythonhosted.org/packages/"
PUBLIC_INDEX = "https://pypi.org/simple/"

def get_pypi_url(package, version, filename):
    try:
        url = f"https://pypi.org/pypi/{package}/{version}/json"
        with urllib.request.urlopen(url, timeout=1) as response:
            data = json.loads(response.read().decode())
            for release in data.get("releases", {}).get(version, []):
                if release.get("url") and release.get("url").endswith(filename):
                    return release.get("url")
    except Exception:
        pass
    return None

def neutralize():
    print("Starting Neutralization...", flush=True)
    if not os.path.exists("uv.lock"):
        return

    with open("uv.lock", encoding="utf-8") as f:
        content = f.read()

    url_pattern = re.compile(r"\"(https://nexus\.global\.lmco\.com/repository/pypi-proxy/packages/[^\"]+)\"")
    matches = url_pattern.findall(content)
    unique_urls = set(matches)
    
    for url in unique_urls:
        parts = url[len(NEXUS_URL_PREFIX):].split("/")
        if len(parts) >= 3:
            pkg, ver, fname = parts[0], parts[1], parts[2]
            if pkg != INTERNAL_PACKAGE:
                print(f"Repairing {pkg}=={ver}...", flush=True)
                pypi_url = get_pypi_url(pkg, ver, fname)
                if pypi_url:
                    content = content.replace(f"\"{url}\"", f"\"{pypi_url}\"")

    content = content.replace(
        "https://nexus.global.lmco.com/repository/pypi-proxy/simple/", 
        PUBLIC_INDEX
    )

    # Absolute removal of a2a-sdk
    pattern = (
        r"\[\[package\]\]\s+name = \"" + 
        re.escape(INTERNAL_PACKAGE) + 
        r"\"[\s\S]*?(?=\n\[\[package\]\]|\Z)"
    )
    content = re.sub(pattern, "", content, flags=re.MULTILINE)
    lines = content.splitlines()
    content = "\n".join([line for line in lines if INTERNAL_PACKAGE not in line])

    with open("uv.lock", "w", encoding="utf-8") as f:
        f.write(content)
    
    if os.path.exists("pyproject.toml"):
        with open("pyproject.toml", encoding="utf-8") as f:
            t = f.read()
        t = re.sub(r"\"a2a-sdk\"[^,\n\]]*,\s*", "", t)
        t = re.sub(r"\"a2a-sdk\"[^,\n\]]*", "", t)
        t = re.sub(r"a2a-sdk\s*=\s*\{[^}]*\}", "", t)
        with open("pyproject.toml", "w", encoding="utf-8") as f:
            f.write(t)
    
    print("Done.", flush=True)

if __name__ == "__main__":
    neutralize()
