#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Download the official encoder/archive tools into ../tools/.

Run from anywhere:
    python scripts/fetch_tools.py

1. Latest stable libwebp Windows x64 zip from Google's official release storage:
   extracts only cwebp.exe and gif2webp.exe.
2. Official 7-Zip 23.01 "extra" package from 7-zip.org: extracts the x64 standalone
   console 7za.exe (used for .7z archives by the auto-extract / repack feature).

No third-party mirrors. Existing tools are left untouched; missing ones are fetched.
"""
import io
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile

BASE = "https://storage.googleapis.com/downloads.webmproject.org/releases/webp/"
INDEX_URL = BASE + "index.html"
WANTED = {"cwebp.exe", "gif2webp.exe"}
SEVENZIP_URL = "https://www.7-zip.org/a/7z2301-extra.7z"
SEVENZIP_BOOTSTRAP_URL = "https://www.7-zip.org/a/7zr.exe"
SEVENZIP_VERSION = "23.01"
UA = {"User-Agent": "webp-forge-setup"}


def fetch_libwebp(out_dir):
    if WANTED.issubset({f.lower() for f in os.listdir(out_dir)}):
        print("libwebp tools already present in:", out_dir)
        return

    print("Fetching release index:", INDEX_URL)
    req = urllib.request.Request(INDEX_URL, headers=UA)
    html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
    links = re.findall(r'href="([^"]+)"', html)
    cands = [l for l in links
             if l.lower().endswith(".zip") and "win" in l.lower()
             and ("x64" in l.lower() or "x86_64" in l.lower())
             and "-rc" not in l.lower() and "no-wic" not in l.lower()]
    if not cands:
        raise SystemExit("No Windows x64 libwebp zip found on the official release page.")

    def ver_key(u):
        m = re.search(r"libwebp-(\d+(?:\.\d+)+)-", u)
        return tuple(int(x) for x in m.group(1).split(".")) if m else (0,)

    url = max(cands, key=ver_key)
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = "https://storage.googleapis.com" + url
    elif not url.startswith("http"):
        url = BASE + url
    print("Downloading:", os.path.basename(url))
    req = urllib.request.Request(url, headers=UA)
    data = urllib.request.urlopen(req, timeout=120).read()
    print(f"  {len(data) / 1048576:.2f} MB downloaded")

    extracted = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():
            base = os.path.basename(name)
            if base.lower() in WANTED:
                target = os.path.join(out_dir, base.lower())
                with open(target, "wb") as f:
                    f.write(z.read(name))
                extracted.append(base.lower())
                print("  extracted ->", os.path.relpath(target, root), f"({os.path.getsize(target) / 1024:.0f} KB)")
    missing = WANTED - set(extracted)
    if missing:
        raise SystemExit("Missing tools in archive: " + ", ".join(sorted(missing)))


def fetch_7zip(out_dir):
    """Fetch official standalone 7za.exe (x64) used to extract / create .7z archives."""
    target = os.path.join(out_dir, "7za.exe")
    if os.path.isfile(target) and os.path.getsize(target) > 0:
        print("7-Zip tool already present in:", out_dir)
        return
    print("Fetching 7-Zip bootstrap:", SEVENZIP_BOOTSTRAP_URL)
    # 暂存目录放在 tools 下：下载的 bootstrap 需从可执行路径运行，且便于同盘改名
    tmp = os.path.join(out_dir, ".fetch-7z-stage")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    try:
        boot = os.path.join(tmp, "7zr.exe")
        req = urllib.request.Request(SEVENZIP_BOOTSTRAP_URL, headers=UA)
        with urllib.request.urlopen(req, timeout=120) as r, open(boot, "wb") as f:
            f.write(r.read())
        print("Fetching 7-Zip extra package:", SEVENZIP_URL)
        req = urllib.request.Request(SEVENZIP_URL, headers=UA)
        with urllib.request.urlopen(req, timeout=120) as r:
            pkg = os.path.join(tmp, "7z-extra.7z")
            with open(pkg, "wb") as f:
                f.write(r.read())
        ex = os.path.join(tmp, "x")
        os.makedirs(ex, exist_ok=True)
        # 官方 7zr 只解 7z；-y 不询问，-bso0/-bsp0 关闭进度输出
        p = subprocess.run([boot, "x", "-y", "-bso0", "-bsp0", "-o" + ex, pkg],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode != 0:
            raise SystemExit("7-Zip bootstrap failed (rc=%d). Check network access to www.7-zip.org." % p.returncode)
        src_exe = os.path.join(ex, "x64", "7za.exe")
        if not os.path.isfile(src_exe):
            raise SystemExit("7za.exe (x64) not found in official extra package.")
        with open(src_exe, "rb") as s, open(target, "wb") as d:
            d.write(s.read())
        lic = os.path.join(ex, "License.txt")
        if os.path.isfile(lic):
            with open(lic, "rb") as s, open(os.path.join(out_dir, "7zip-License.txt"), "wb") as d:
                d.write(s.read())
        print("  extracted ->", os.path.relpath(target, os.path.dirname(out_dir)),
              f"({os.path.getsize(target) / 1024:.0f} KB, 7-Zip {SEVENZIP_VERSION})")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_dir = os.path.join(root, "tools")
    os.makedirs(out_dir, exist_ok=True)
    fetch_libwebp(out_dir)
    try:
        fetch_7zip(out_dir)
    except Exception as e:  # noqa
        # 7za 只影响 7z 压缩包；ZIP / 普通图片功能仍可用
        print("WARNING: could not fetch 7za.exe (only .7z support is affected):", e)
    print("Done. Tools are in:", out_dir)


if __name__ == "__main__":
    main()
