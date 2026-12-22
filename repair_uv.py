import re
import json
import urllib.request
import urllib.parse

INTERNAL_PACKAGE = "a2a-sdk"
NEXUS_URL_PREFIX = "https://nexus.global.lmco.com/repository/pypi-proxy/packages/"
PYPI_URL_PREFIX = "https://files.pythonhosted.org/packages/"

def get_pypi_url(package, version, filename):
    try:
        url = f"https://pypi.org/pypi/{package}/{version}/json"
        with urllib.request.urlopen(url) as response:
            data = json.loads(response.read().decode())
            for release in data.get("releases", {}).get(version, []):
                if release.get("url") and release.get("url").endswith(filename):
                    return release.get("url")
    except Exception as e:
        print(f"Error fetching PyPI URL for {package}=={version} ({filename}): {e}")
    return None

def repair_lockfile(file_path):
    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()

    url_pattern = re.compile(r"\"(https?://[^\"]+)\"")
    matches = url_pattern.findall(content)
    
    unique_urls = set(matches)
    replacements = {}

    for url in unique_urls:
        package = None
        version = None
        filename = None

        if url.startswith(NEXUS_URL_PREFIX):
            parts = url[len(NEXUS_URL_PREFIX):].split("/")
            if len(parts) >= 3:
                package = parts[0]
                version = parts[1]
                filename = parts[2]
                if package == INTERNAL_PACKAGE:
                    continue
        elif url.startswith(PYPI_URL_PREFIX):
            path_parts = url[len(PYPI_URL_PREFIX):].split("/")
            if len(path_parts) == 3:
                package = path_parts[0]
                version = path_parts[1]
                filename = path_parts[2]
            else:
                continue
        else:
            continue

        if package and version and filename:
            print(f"Processing {package}=={version} ({filename})...")
            pypi_url = get_pypi_url(package, version, filename)
            if pypi_url:
                print(f"  Found PyPI URL: {pypi_url}")
                replacements[url] = pypi_url
            else:
                print(f"  Could not find matching PyPI URL for {package}=={version}")

    if not replacements:
        print("No replacements needed.")
        return

    new_content = content
    for old_url, new_url in replacements.items():
        new_content = new_content.replace(old_url, new_url)

    with open(file_path, "w", encoding="utf-8") as f:
        f.write(new_content)
    
    print(f"Successfully replaced {len(replacements)} unique URLs.")

if __name__ == "__main__":
    repair_lockfile("uv.lock")

