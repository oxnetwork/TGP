# -*- coding: utf-8 -*-
"""Download sing-box linux amd64 binary to /data/sing-box (or SINGBOX_BIN)."""
from __future__ import annotations
import json, os, sys, tarfile, tempfile, urllib.request

TARGET = os.environ.get("SINGBOX_BIN") or "/data/sing-box"
UA = "Mozilla/5.0 phoenix-bot"

def main():
    print("Fetching sing-box release info...")
    req = urllib.request.Request(
        "https://api.github.com/repos/SagerNet/sing-box/releases/latest",
        headers={"User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=45) as r:
        data = json.loads(r.read().decode())
    tag = data.get("tag_name") or ""
    url = None
    for a in data.get("assets") or []:
        name = a.get("name") or ""
        if "linux" in name.lower() and "amd64" in name.lower() and name.endswith(".tar.gz") and "android" not in name.lower():
            url = a.get("browser_download_url")
            break
    if not url:
        # fallback known pattern
        ver = tag.lstrip("v") or "1.11.0"
        url = f"https://github.com/SagerNet/sing-box/releases/download/{tag or 'v'+ver}/sing-box-{ver}-linux-amd64.tar.gz"
    print("Downloading:", url)
    parent = os.path.dirname(os.path.abspath(TARGET)) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = tempfile.mktemp(suffix=".tar.gz")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=180) as r, open(tmp, "wb") as f:
        f.write(r.read())
    with tarfile.open(tmp, "r:gz") as tar:
        member = next((m for m in tar.getmembers() if m.name.endswith("/sing-box") or m.name == "sing-box"), None)
        if not member:
            raise SystemExit("sing-box binary not found in archive")
        member.name = os.path.basename(member.name)
        tar.extract(member, path=parent)
        src = os.path.join(parent, member.name)
        if src != TARGET:
            os.replace(src, TARGET)
    os.chmod(TARGET, 0o755)
    try:
        os.remove(tmp)
    except Exception:
        pass
    print(f"OK -> {TARGET} ({os.path.getsize(TARGET)/1e6:.1f} MB)")

if __name__ == "__main__":
    main()
