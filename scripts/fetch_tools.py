#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Download the official encoder/archive tools into ../tools/.

Run from anywhere:
    python scripts/fetch_tools.py

1. Latest stable libwebp Windows x64 zip from Google's official release storage:
   extracts only cwebp.exe and gif2webp.exe.
2. Official 7-Zip 26.06 x64 package from 7-zip.org (SHA-256 pinned; same digest as the
   official GitHub release asset): extracts the console 7z.exe + 7z.dll. The full DLL
   is required for RAR/RAR5 extraction; the same tools also handle .7z archives.
   A pinned-hash official 7zr.exe bootstrap is downloaded only to unpack the installer
   into a temporary staging folder and is then deleted.

No third-party mirrors. Existing tools are left untouched; missing ones are fetched.
"""
import io
import hashlib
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
SEVENZIP_VERSION = "26.06"
SEVENZIP_URL = "https://www.7-zip.org/a/7z2606-x64.exe"
SEVENZIP_SHA256 = "9b697f65ecc2d9b0152f5ee96d72dde522a7827690349d9307935dacf40f42ec"
SEVENZIP_BOOTSTRAP_URL = "https://www.7-zip.org/a/7zr.exe"
SEVENZIP_BOOTSTRAP_SHA256 = "256feca8e274e5da655e2a284fabafd9f554365eb164862089dacd4e8276d282"
SEVENZIP_BOOTSTRAP_VERSION = "26.04"
SEVENZIP_FILES = ("7z.exe", "7z.dll")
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


def _download_to(url, dst, expected_sha256, timeout=180):
    """Stream an official download to dst, verifying the pinned SHA-256 before use."""
    print("Fetching:", url)
    req = urllib.request.Request(url, headers=UA)
    h = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dst, "wb") as f:
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
            f.write(chunk)
    got = h.hexdigest()
    if got.lower() != expected_sha256.lower():
        try:
            os.remove(dst)
        except OSError:
            pass
        raise RuntimeError(f"SHA-256 mismatch for {os.path.basename(dst)}: got {got}, expected {expected_sha256}")
    print(f"  {total / 1048576:.2f} MB downloaded, SHA-256 verified")


def fetch_7zip(out_dir):
    """Fetch official 7-Zip 26.06 x64 console tools (7z.exe + full 7z.dll, incl. RAR codec)."""
    if all(os.path.isfile(os.path.join(out_dir, n)) and os.path.getsize(os.path.join(out_dir, n)) > 0 for n in SEVENZIP_FILES):
        print("7-Zip full tools already present in:", out_dir)
        return
    print(f"Fetching official 7-Zip {SEVENZIP_VERSION} x64 package (SHA-256 pinned) ...")
    # 暂存目录放在 tools 下：下载的 bootstrap 需从可执行路径运行，且便于同盘改名
    tmp = os.path.join(out_dir, ".fetch-7z-stage")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    try:
        boot = os.path.join(tmp, "7zr.exe")
        _download_to(SEVENZIP_BOOTSTRAP_URL, boot, SEVENZIP_BOOTSTRAP_SHA256)
        pkg = os.path.join(tmp, "7zip-installer.exe")
        _download_to(SEVENZIP_URL, pkg, SEVENZIP_SHA256)
        ex = os.path.join(tmp, "x")
        os.makedirs(ex, exist_ok=True)
        # 只把官方安装包解到临时目录取文件，不执行安装程序、不写注册表/开始菜单
        p = subprocess.run([boot, "x", "-y", "-bso0", "-bsp0", "-o" + ex, pkg],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode != 0:
            raise SystemExit("7-Zip bootstrap failed (rc=%d). Check network access to www.7-zip.org." % p.returncode)
        staged = []
        for name in SEVENZIP_FILES:
            src_file = os.path.join(ex, name)
            if not os.path.isfile(src_file):
                raise SystemExit(f"{name} not found in official 7-Zip {SEVENZIP_VERSION} package.")
            staged.append((src_file, os.path.join(out_dir, name)))
        lic = os.path.join(ex, "License.txt")
        if os.path.isfile(lic):
            staged.append((lic, os.path.join(out_dir, "7zip-License.txt")))
        for src_file, dst_file in staged:
            tmp_dst = dst_file + ".fetch-new"
            with open(src_file, "rb") as s, open(tmp_dst, "wb") as d:
                shutil.copyfileobj(s, d)
            os.replace(tmp_dst, dst_file)
            print("  extracted ->", os.path.relpath(dst_file, os.path.dirname(out_dir)),
                  f"({os.path.getsize(dst_file) / 1024:.0f} KB)")
        # 清理旧版本仅用于 7z 的独立 7za.exe，避免误用旧引擎
        try:
            legacy = os.path.join(out_dir, "7za.exe")
            if os.path.isfile(legacy):
                os.remove(legacy)
        except OSError:
            pass
        print(f"  7-Zip {SEVENZIP_VERSION} full console tools ready (ZIP / 7Z / RAR / RAR5 extraction)")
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
        # 7z.exe/7z.dll 只影响 7Z 与 RAR；ZIP / 普通图片功能仍可用
        print("WARNING: could not fetch 7-Zip 26.06 tools (only .7z/.rar support is affected):", e)
    print("Done. Tools are in:", out_dir)


if __name__ == "__main__":
    main()
