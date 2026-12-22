import os
import re

INTERNAL_PACKAGE = "a2a-sdk"
NEXUS_REGISTRY = "https://nexus.global.lmco.com/repository/pypi-proxy/simple/"
PUBLIC_REGISTRY = "https://pypi.org/simple/"

def neutralize():
    print("Performing Absolute Stripping...")
    if not os.path.exists("uv.lock"):
        return

    with open("uv.lock", encoding="utf-8") as f:
        content = f.read()

    # 1. Remove a2a-sdk package block entirely
    # This regex matches [[package]] name = "a2a-sdk" and everything until the next [[package]]
    pattern = (
        r"\[\[package\]\]\s+name = \"" + 
        re.escape(INTERNAL_PACKAGE) + 
        r"\"[\s\S]*?(?=\n\[\[package\]\]|\Z)"
    )
    content = re.sub(pattern, "", content, flags=re.MULTILINE)
    
    # 2. Remove any other lines containing a2a-sdk
    lines = content.splitlines()
    content = "\n".join([line for line in lines if INTERNAL_PACKAGE not in line])

    # 3. Replace all Nexus registries with Public PyPI
    content = content.replace(NEXUS_REGISTRY, PUBLIC_REGISTRY)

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
    
    print("Done. All a2a-sdk and Nexus registries removed.")

if __name__ == "__main__":
    neutralize()
