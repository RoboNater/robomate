import re
import json
import urllib.request
import os

INTERNAL_PACKAGE = "a2a-sdk"
NEXUS_URL_PREFIX = "https://nexus.global.lmco.com/repository/pypi-proxy/packages/"
PYPI_URL_PREFIX = "https://files.pythonhosted.org/packages/"
PUBLIC_INDEX = "https://pypi.org/simple/"

def get_pypi_url(package, version, filename):
    try:
        url = f"https://pypi.org/pypi/{package}/{version}/json"
        with urllib.request.urlopen(url) as response:
            data = json.loads(response.read().decode())
            for release in data.get("releases", {}).get(version, []):
                if release.get("url") and release.get("url").endswith(filename):
                    return release.get("url")
    except Exception as e:
        print(f"  ! Error fetching PyPI URL for {package}=={version}: {e}")
    return None

def neutralize():
    print("Starting Neutralization for CI...")
    
    if not os.path.exists("uv.lock"):
        print("Error: uv.lock not found.")
        return

    with open("uv.lock", "r", encoding="utf-8") as f:
        content = f.read()

    url_pattern = re.compile(r"\"(https?://[^\"]+)\"")
    matches = url_pattern.findall(content)
    unique_urls = set(matches)
    replacements = {}

    for url in unique_urls:
        package, version, filename = None, None, None
        if url.startswith(NEXUS_URL_PREFIX):
            parts = url[len(NEXUS_URL_PREFIX):].split("/")
            if len(parts) >= 3:
                package, version, filename = parts[0], parts[1], parts[2]
                if package == INTERNAL_PACKAGE: continue
        elif url.startswith(PYPI_URL_PREFIX):
            path_parts = url[len(PYPI_URL_PREFIX):].split("/")
            if len(path_parts) == 3:
                package, version, filename = path_parts[0], path_parts[1], path_parts[2]
            else: continue
        else: continue

        if package and version and filename:
            pypi_url = get_pypi_url(package, version, filename)
            if pypi_url:
                replacements[url] = pypi_url

    new_content = content
    for old_url, new_url in replacements.items():
        new_content = new_content.replace(old_url, new_url)
    
    new_content = new_content.replace("https://nexus.global.lmco.com/repository/pypi-proxy/simple/", PUBLIC_INDEX)

    # Strip a2a-sdk package block
    pattern = re.compile(r"\[\[package\]\]\s+name = \"" + re.escape(INTERNAL_PACKAGE) + r"\"[\s\S]*?(?=\n\[\[package\]\]|\Z)", re.MULTILINE)
    new_content = pattern.sub("", new_content)

    with open("uv.lock", "w", encoding="utf-8") as f:
        f.write(new_content)
    print("Repaired URLs and removed a2a-sdk from uv.lock.")

    if os.path.exists("pyproject.toml"):
        with open("pyproject.toml", "r", encoding="utf-8") as f:
            toml_content = f.read()
        
        final_toml = re.sub(r"\"a2a-sdk\"[^,\n\]]*,\s*", "", toml_content)
        final_toml = re.sub(r"\"a2a-sdk\"[^,\n\]]*", "", final_toml)
        
        with open("pyproject.toml", "w", encoding="utf-8") as f:
            f.write(final_toml)
        print("Removed a2a-sdk from pyproject.toml.")

    print("Neutralization Complete. Push to GitHub now.")

if __name__ == "__main__":
    neutralize()

