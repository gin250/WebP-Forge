# -*- coding: utf-8 -*-
"""Regression tests for the v1.7/v1.8 fork features on top of upstream v1.6.2 (run from the repository root):

    python -m unittest discover -s tests -v

Uses the real cwebp / gif2webp / 7z (full 7z.exe + 7z.dll) binaries from tools/ (fetch them first).
"""
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PIL import Image  # noqa: E402

import archive_pipeline as ap  # noqa: E402
import convert_to_webp as core  # noqa: E402

TOOLS = os.path.join(ROOT, "tools")
CWEBP = os.path.join(TOOLS, "cwebp.exe")
GIF2WEBP = os.path.join(TOOLS, "gif2webp.exe")
SEVENZIP = os.path.join(TOOLS, "7z.exe")
SEVENZ_DLL = os.path.join(TOOLS, "7z.dll")
HAVE_TOOLS = os.path.isfile(CWEBP) and os.path.isfile(GIF2WEBP)
HAVE_7ZIP = os.path.isfile(SEVENZIP) and os.path.isfile(SEVENZ_DLL)
RAR_EXE = os.environ.get("WEBP_FORGE_TEST_RAR", "")


def make_temp_dir(prefix):
    """tempfile.mkdtemp by default; WPF_TEST_TMP lets restricted sandboxes pick a writable base."""
    base = os.environ.get("WPF_TEST_TMP")
    if base:
        os.makedirs(base, exist_ok=True)
        path = os.path.join(base, prefix + uuid.uuid4().hex[:10])
        os.makedirs(path)
        return path
    return tempfile.mkdtemp(prefix=prefix)


def make_args(**overrides):
    vals = dict(
        cwebp=CWEBP, gif2webp=GIF2WEBP if os.path.isfile(GIF2WEBP) else None, dry_run=False, overwrite=True,
        keep_icc=False, no_sharp_yuv=False, jpg_quality=82, png_quality=85, effort=6, nl_level=60, nl_ratio=0.30,
        gif_mode="lossless", gif_quality=82, avif_quality=60, keep_larger=False, replace=False,
    )
    vals.update(overrides)
    return SimpleNamespace(**vals)


def make_noise_image(size=(960, 720), seed=1):
    """Colorful noisy image: compact as WebP, deliberately bulky as JPG/PNG."""
    w, h = size
    n = Image.effect_noise((w, h), 72).convert("RGB")
    # 给三个通道制造不同对比度/偏移，避免退化成灰度易于压缩
    r, g, b = n.split()
    r = r.point(lambda x: min(255, max(0, int((x - 128) * 1.25 + 150))))
    g = g.point(lambda x: min(255, max(0, int((x - 128) * 0.95 + 110))))
    b = b.rotate(180).point(lambda x: min(255, max(0, int((x - 128) * 1.10 + 90))))
    return Image.merge("RGB", (r, g, b))


def save_photo(path, fmt, size=(960, 720), seed=1):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    im = make_noise_image(size, seed)
    if fmt == "JPEG":
        im.save(path, "JPEG", quality=96, subsampling=0)
    elif fmt == "PNG":
        im.save(path, "PNG", compress_level=6)
    else:
        im.save(path, fmt)


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


@unittest.skipUnless(HAVE_TOOLS, "tools/cwebp.exe & gif2webp.exe not fetched")
class ArchivePipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 测试环境可用 WPF_TEST_TMP 重定向隔离工作目录；生产代码默认使用系统临时目录
        cls._tmp_patch = mock.patch.object(ap, "_make_work_root", side_effect=lambda: make_temp_dir("WebPForge_archive_"))
        cls._tmp_patch.start()
        cls.addClassCleanup(cls._tmp_patch.stop)

    def setUp(self):
        self.tmp = make_temp_dir("wpf_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src_dir = os.path.join(self.tmp, "src")
        os.makedirs(self.src_dir)
        save_photo(os.path.join(self.src_dir, "photo.jpg"), "JPEG")

    def _zip_from_dir(self, root, out_path, compression=zipfile.ZIP_DEFLATED):
        with zipfile.ZipFile(out_path, "w", compression=compression) as zf:
            for dp, dn, fns in os.walk(root):
                dn.sort()
                rel_dir = os.path.relpath(dp, root).replace("\\", "/")
                if rel_dir != "." and not dn and not fns:
                    zf.writestr(rel_dir + "/", b"")
                for fn in sorted(fns):
                    full = os.path.join(dp, fn)
                    rel = os.path.relpath(full, root).replace("\\", "/")
                    zf.write(full, rel)

    def test_zip_extract_compress_repack_roundtrip(self):
        save_photo(os.path.join(self.src_dir, "nested", "pic.png"), "PNG")
        with open(os.path.join(self.src_dir, "readme.txt"), "wb") as f:
            f.write(b"WebP Forge test note\r\n" + bytes(range(256)) * 4)
        os.makedirs(os.path.join(self.src_dir, "empty_dir"))
        src_zip = os.path.join(self.tmp, "album.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        before = sha256(src_zip)
        out_zip = os.path.join(self.tmp, "out", "album.zip")
        rec = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-ok", rec)
        self.assertEqual(rec["images_total"], 2, rec)
        self.assertEqual(rec["images_ok"], 2, rec)
        self.assertTrue(os.path.isfile(out_zip))
        self.assertLess(os.path.getsize(out_zip), os.path.getsize(src_zip))
        self.assertEqual(before, sha256(src_zip), "original archive must never be modified")
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            self.assertIn("photo.webp", names)
            self.assertIn("nested/pic.webp", names)
            self.assertIn("readme.txt", names)
            self.assertNotIn("photo.jpg", names)
            self.assertNotIn("nested/pic.png", names)
            self.assertIn("empty_dir/", names)
            with open(os.path.join(self.src_dir, "readme.txt"), "rb") as f:
                self.assertEqual(zf.read("readme.txt"), f.read())
            for name in ("photo.webp", "nested/pic.webp"):
                with Image.open(io.BytesIO(zf.read(name))) as im:
                    self.assertEqual(im.format, "WEBP")
                    self.assertEqual(im.size, (960, 720))
        self.assertEqual(rec["modes"], {"lossy-q82": 1, "lossy-q85": 1})

    def test_zip_name_collisions_keep_existing_webp(self):
        os.remove(os.path.join(self.src_dir, "photo.jpg"))  # 只保留本用例构造的冲突样本
        save_photo(os.path.join(self.src_dir, "a.jpg"), "JPEG", size=(800, 600), seed=2)
        save_photo(os.path.join(self.src_dir, "a.png"), "PNG", size=(800, 600), seed=3)
        # 压缩包里本来就有 a.webp：必须原样保留，不能被转换结果覆盖
        orig_webp = io.BytesIO()
        Image.new("RGB", (8, 8), (12, 34, 56)).save(orig_webp, "WEBP", lossless=True)
        orig_webp_bytes = orig_webp.getvalue()
        with open(os.path.join(self.src_dir, "a.webp"), "wb") as f:
            f.write(orig_webp_bytes)
        src_zip = os.path.join(self.tmp, "collide.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        out_zip = os.path.join(self.tmp, "out", "collide.zip")
        rec = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-ok", rec)
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            self.assertIn("a.webp", names)
            self.assertIn("a (2).webp", names)
            self.assertIn("a (3).webp", names)
            self.assertNotIn("a.jpg", names)
            self.assertNotIn("a.png", names)
            self.assertEqual(zf.read("a.webp"), orig_webp_bytes)
            for n in ("a (2).webp", "a (3).webp"):
                with Image.open(io.BytesIO(zf.read(n))) as im:
                    self.assertEqual(im.format, "WEBP")
        self.assertEqual(rec["images_ok"], 2)

    def test_archive_without_savings_is_copied_unchanged(self):
        src_zip = os.path.join(self.tmp, "texts.zip")
        with zipfile.ZipFile(src_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("readme.txt", "no images here" * 100)
            zf.writestr("docs/info.json", '{"hello": "world"}')
        out_zip = os.path.join(self.tmp, "out", "texts.zip")
        rec = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-unchanged", rec)
        self.assertEqual(sha256(src_zip), sha256(out_zip))
        self.assertEqual(rec["images_total"], 0)

    def test_zip_unicode_and_spaces_in_names(self):
        save_photo(os.path.join(self.src_dir, "相册 2026", "封面 图 (1).jpg"), "JPEG", size=(800, 600), seed=5)
        os.makedirs(os.path.join(self.src_dir, "资料"), exist_ok=True)
        with open(os.path.join(self.src_dir, "资料", "说明 文档.txt"), "wb") as f:
            f.write("中文说明，原样保留。".encode("utf-8"))
        src_zip = os.path.join(self.tmp, "旅行 相册.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        out_zip = os.path.join(self.tmp, "输出 目录", "旅行 相册.zip")
        rec = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-ok", rec)
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            self.assertIn("相册 2026/封面 图 (1).webp", names)
            self.assertIn("资料/说明 文档.txt", names)
            self.assertEqual(zf.read("资料/说明 文档.txt").decode("utf-8"), "中文说明，原样保留。")

    def test_zip_with_existing_webp_only_is_unchanged(self):
        src_zip = os.path.join(self.tmp, "already.zip")
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (200, 10, 20)).save(buf, "WEBP")
        with zipfile.ZipFile(src_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("already.webp", buf.getvalue())
        out_zip = os.path.join(self.tmp, "out", "already.zip")
        rec = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-unchanged", rec)
        self.assertEqual(sha256(src_zip), sha256(out_zip))

    def test_zip_non_shrinking_image_keeps_original_inside_rebuilt_archive(self):
        # 1x1 深色 BMP 用 WebP 编码不会变小（core 返回 skip-larger），打包时应保留原始 BMP
        tiny = os.path.join(self.src_dir, "tiny.bmp")
        Image.new("RGB", (1, 1), (12, 34, 56)).save(tiny, "BMP")
        with open(os.path.join(self.src_dir, "note.txt"), "wb") as f:
            f.write(b"note")
        src_zip = os.path.join(self.tmp, "mixed.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        out_zip = os.path.join(self.tmp, "out", "mixed.zip")
        rec = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-ok", rec)
        self.assertEqual(rec["images_total"], 2, rec)
        self.assertEqual(rec["images_ok"], 1, rec)
        self.assertEqual(rec["images_kept"], 1, rec)
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            self.assertIn("photo.webp", names)
            self.assertIn("tiny.bmp", names)
            self.assertNotIn("tiny.webp", names)
            self.assertNotIn("photo.jpg", names)
            with open(tiny, "rb") as f:
                self.assertEqual(zf.read("tiny.bmp"), f.read())

    def test_zip_slip_is_rejected_and_original_preserved(self):
        bad_zip = os.path.join(self.tmp, "evil.zip")
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../escape/evil.jpg", b"not really an image")
            zf.writestr("ok.txt", b"fine")
        out_zip = os.path.join(self.tmp, "out", "evil.zip")
        rec = ap.process_archive(1, bad_zip, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "error", rec)
        self.assertIn("不安全", rec["err"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "escape")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "out", "escape")))
        self.assertEqual(sha256(bad_zip), sha256(out_zip), "on failure original archive is copied as-is")

    def test_zip_member_path_validation(self):
        for bad in ("../a.jpg", "..\\a.jpg", "/etc/passwd", "C:/Windows/a.jpg", "C:\\a.jpg", "dir/../../a.jpg", "a\x00b"):
            with self.assertRaises(ap.ArchiveError, msg=bad):
                ap._zip_member_parts(bad)
        self.assertEqual(ap._zip_member_parts("dir/sub/a.jpg"), ["dir", "sub", "a.jpg"])
        self.assertEqual(ap._zip_member_parts("./dir//a.jpg"), ["dir", "a.jpg"])

    def test_corrupt_zip_falls_back_to_original(self):
        bad = os.path.join(self.tmp, "broken.zip")
        with open(bad, "wb") as f:
            f.write(b"PK\x03\x04 this is not a real zip")
        out_zip = os.path.join(self.tmp, "out", "broken.zip")
        rec = ap.process_archive(1, bad, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "error")
        self.assertEqual(sha256(bad), sha256(out_zip))

    def test_cancel_leaves_no_output(self):
        src_zip = os.path.join(self.tmp, "album.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        cancel = __import__("threading").Event()
        cancel.set()
        out_zip = os.path.join(self.tmp, "out", "album.zip")
        rec = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP, cancel_event=cancel)
        self.assertEqual(rec["status"], "archive-cancelled")
        self.assertFalse(os.path.exists(out_zip))

    def test_pause_between_images_and_resume_finishes_archive(self):
        save_photo(os.path.join(self.src_dir, "nested", "pic.png"), "PNG", size=(640, 480), seed=4)
        with open(os.path.join(self.src_dir, "readme.txt"), "wb") as f:
            f.write(b"keep me")
        src_zip = os.path.join(self.tmp, "two_images.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        out_zip = os.path.join(self.tmp, "out", "two_images.zip")
        pause = threading.Event()
        paused_seen = threading.Event()
        events = []
        first_pause = [False]

        def progress(ev):
            events.append((ev["stage"], ev["done"], ev["total"]))
            if ev["stage"] == "compress" and ev["done"] == 1 and ev["total"] >= 2 and not first_pause[0]:
                # 第一张图片压缩完成、emit 之后立即请求暂停：第二张不得在恢复前开始
                first_pause[0] = True
                pause.set()

        result = {}

        def run():
            result["rec"] = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP,
                                               progress_cb=progress, pause_event=pause, pause_cb=paused_seen.set)

        t = threading.Thread(target=run)
        t.start()
        self.assertTrue(paused_seen.wait(10), "pipeline never reached pause checkpoint")
        time.sleep(0.3)
        self.assertTrue(t.is_alive(), "archive processing must stay paused")
        with_pause = list(events)
        self.assertFalse(any(st == "pack" for st, _d, _t in with_pause), "must not repack while paused")
        # 暂停前只完成了第一张图；不应开始第二张
        self.assertTrue(any(st == "compress" and d == 1 for st, d, _t in with_pause))
        self.assertFalse(any(st == "compress" and d == 2 and tot >= 2 for st, d, tot in with_pause),
                         "second image must not start while paused")
        self.assertFalse(os.path.exists(out_zip), "archive output must not be written while paused")
        pause.clear()
        t.join(30)
        self.assertFalse(t.is_alive())
        rec = result["rec"]
        self.assertEqual(rec["status"], "archive-ok", rec)
        self.assertEqual(rec["images_ok"], 2)
        self.assertTrue(any(st == "pack" for st, _d, _t in events), "processing should resume after pause")
        with zipfile.ZipFile(out_zip) as zf:
            self.assertEqual(set(n for n in zf.namelist() if not n.endswith("/")), {"photo.webp", "nested/pic.webp", "readme.txt"})

    def test_cancel_while_paused_is_immediate_and_keeps_no_partial_output(self):
        save_photo(os.path.join(self.src_dir, "nested", "pic.png"), "PNG", size=(640, 480), seed=4)
        src_zip = os.path.join(self.tmp, "pause_cancel.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        out_zip = os.path.join(self.tmp, "out", "pause_cancel.zip")
        pause = threading.Event()
        cancel = threading.Event()
        pause.set()
        result = {}

        def run():
            result["rec"] = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP,
                                               pause_event=pause, cancel_event=cancel)

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.3)
        self.assertTrue(t.is_alive())
        cancel.set()
        pause.clear()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(result["rec"]["status"], "archive-cancelled")
        self.assertFalse(os.path.exists(out_zip))

    def test_same_path_is_never_overwritten(self):
        src_zip = os.path.join(self.tmp, "album.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        before = sha256(src_zip)
        rec = ap.process_archive(1, src_zip, src_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-unchanged")
        self.assertEqual(before, sha256(src_zip))

    def test_zip_declared_size_limit_rejects_archive_bomb(self):
        src_zip = os.path.join(self.tmp, "oversize.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        out_zip = os.path.join(self.tmp, "out", "oversize.zip")
        rec = ap.process_archive(1, src_zip, out_zip, make_args(max_extract_bytes=1024, max_extract_ratio=0), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "error", rec)
        self.assertIn("安全上限", rec["err"])
        self.assertEqual(sha256(src_zip), sha256(out_zip), "oversize archive falls back to untouched original copy")
        self.assertTrue(os.path.isfile(os.path.join(self.src_dir, "photo.jpg")), "source must remain intact")

    def test_validate_extracted_rejects_junction_escape(self):
        root = os.path.join(self.tmp, "extract_root")
        outside = os.path.join(self.tmp, "outside_secret")
        os.makedirs(root)
        os.makedirs(outside)
        with open(os.path.join(outside, "secret.txt"), "wb") as f:
            f.write(b"must not be traversed")
        link = os.path.join(root, "junction")
        if os.name != "nt":
            os.symlink(outside, link, target_is_directory=True)
        else:
            p = subprocess.run(["cmd", "/c", "mklink", "/J", link, outside], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if p.returncode != 0:
                self.skipTest("cannot create junction in this environment")
        try:
            with self.assertRaises(ap.ArchiveError) as cm:
                ap._validate_extracted(root)
            self.assertIn("符号链接", str(cm.exception))
        finally:
            try:
                os.rmdir(link)
            except OSError:
                pass

    def test_validate_extracted_enforces_actual_size_limit(self):
        root = os.path.join(self.tmp, "actual_size")
        os.makedirs(root)
        with open(os.path.join(root, "big.bin"), "wb") as f:
            f.write(b"x" * 4096)
        files, total = ap._validate_extracted(root)
        self.assertEqual((files, total), (1, 4096))
        with self.assertRaises(ap.ArchiveError) as cm:
            ap._validate_extracted(root, limit=1024)
        self.assertIn("安全上限", str(cm.exception))

    def test_parallel_image_encoding_uses_multiple_workers(self):
        save_photo(os.path.join(self.src_dir, "more1.jpg"), "JPEG", size=(720, 540), seed=6)
        save_photo(os.path.join(self.src_dir, "more2.png"), "PNG", size=(720, 540), seed=7)
        save_photo(os.path.join(self.src_dir, "nested", "more3.png"), "PNG", size=(640, 480), seed=8)
        src_zip = os.path.join(self.tmp, "parallel.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        out_zip = os.path.join(self.tmp, "out", "parallel.zip")
        orig = core.convert_one
        lock = threading.Lock()
        tids = set()
        active = [0]
        peak = [0]

        def wrapped(task):
            with lock:
                tids.add(threading.get_ident())
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.12)
            try:
                return orig(task)
            finally:
                with lock:
                    active[0] -= 1

        events = []
        with mock.patch.object(ap.core, "convert_one", side_effect=wrapped):
            rec = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP, workers=3,
                                     progress_cb=lambda ev: events.append((ev["stage"], ev["done"], ev["total"])))
        self.assertEqual(rec["status"], "archive-ok", rec)
        self.assertEqual(rec["images_total"], 4)
        self.assertEqual(rec["images_ok"], 4)
        self.assertGreaterEqual(len(tids), 2, "archive images should be encoded by multiple worker threads")
        self.assertGreaterEqual(peak[0], 2)
        done_events = [d for st, d, _t in events if st == "compress" and d > 0]
        self.assertEqual(sorted(done_events), [1, 2, 3, 4])
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            for n in ("photo.webp", "more1.webp", "more2.webp", "nested/more3.webp"):
                self.assertIn(n, names)

    def test_archive_output_directory_is_pre_reserved_for_collisions(self):
        # 归档内已有目录 a.webp/：a.jpg 的转换结果不能占用同名路径
        save_photo(os.path.join(self.src_dir, "a.jpg"), "JPEG", size=(800, 600), seed=9)
        os.makedirs(os.path.join(self.src_dir, "a.webp"), exist_ok=True)
        with open(os.path.join(self.src_dir, "a.webp", "inside.txt"), "wb") as f:
            f.write(b"existing directory content")
        src_zip = os.path.join(self.tmp, "dir_collision.zip")
        self._zip_from_dir(self.src_dir, src_zip)
        out_zip = os.path.join(self.tmp, "out", "dir_collision.zip")
        rec = ap.process_archive(1, src_zip, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-ok", rec)
        self.assertEqual(rec["images_ok"], 2)
        self.assertEqual(rec["errors"], [])
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            self.assertIn("a (2).webp", names)
            self.assertIn("photo.webp", names)
            self.assertEqual(zf.read("a.webp/inside.txt"), b"existing directory content")
            with Image.open(io.BytesIO(zf.read("a (2).webp"))) as im:
                self.assertEqual(im.format, "WEBP")

    @unittest.skipUnless(HAVE_7ZIP, "full tools/7z.exe + 7z.dll not fetched")
    def test_7z_extract_size_limit_falls_back_to_original(self):
        src_7z = os.path.join(self.tmp, "size_limit.7z")
        p = subprocess.run([SEVENZIP, "a", "-t7z", "-mx=1", "-y", "-bso0", "-bsp0", src_7z, "."], cwd=self.src_dir,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=ap.NO_WINDOW)
        self.assertEqual(p.returncode, 0, p.stderr)
        out_7z = os.path.join(self.tmp, "out", "size_limit.7z")
        rec = ap.process_archive(1, src_7z, out_7z, make_args(max_extract_bytes=2048, max_extract_ratio=0), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "error", rec)
        self.assertIn("安全上限", rec["err"])
        self.assertEqual(sha256(src_7z), sha256(out_7z))

    @unittest.skipUnless(HAVE_7ZIP, "full tools/7z.exe + 7z.dll not fetched")
    def test_7zip_tool_cancel_and_pause_kill_promptly(self):
        work = os.path.join(self.tmp, "tool_speed")
        os.makedirs(work)
        big = os.path.join(work, "random.bin")
        with open(big, "wb") as f:
            f.write(os.urandom(24 * 1024 * 1024))
        for mode, ev in (("cancel", threading.Event()), ("pause", threading.Event())):
            arc = os.path.join(work, mode + ".7z")
            timer = threading.Timer(0.20, ev.set)
            t0 = time.monotonic()
            timer.start()
            try:
                res = ap._run_tool([SEVENZIP, "a", "-t7z", "-mx=9", "-mmt=1", "-y", "-bso0", "-bsp0", arc, big],
                                   cancel_event=ev if mode == "cancel" else None, pause_event=ev if mode == "pause" else None)
            finally:
                timer.cancel()
            elapsed = time.monotonic() - t0
            expected_status = "cancelled" if mode == "cancel" else "paused"
            self.assertEqual(res.status, expected_status, f"{mode} should interrupt running 7z: {res.status}")
            self.assertLess(elapsed, 2.0, f"{mode} took too long: {elapsed:.2f}s")
            self.assertIsNotNone(res.returncode, "process should have been terminated/reaped")
            try:
                os.remove(arc)
            except OSError:
                pass

    @unittest.skipUnless(HAVE_7ZIP and RAR_EXE and os.path.isfile(RAR_EXE), "set WEBP_FORGE_TEST_RAR to Rar.exe to run RAR creation tests")
    def test_rar5_extracts_compresses_images_and_repackages_as_zip(self):
        save_photo(os.path.join(self.src_dir, "nested", "pic.png"), "PNG", size=(640, 480), seed=4)
        with open(os.path.join(self.src_dir, "readme.txt"), "wb") as f:
            f.write(b"RAR notes kept verbatim")
        Image.new("RGB", (1, 1), (12, 34, 56)).save(os.path.join(self.src_dir, "tiny_fallback.bmp"), "BMP")
        src_rar = os.path.join(self.tmp, "album.rar")
        p = subprocess.run([RAR_EXE, "a", "-ma5", "-m3", "-r", "-idq", src_rar, "*"], cwd=self.src_dir,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(p.returncode, 0, p.stdout)
        before = sha256(src_rar)
        out_zip = os.path.join(self.tmp, "out", "album.zip")
        events = []
        rec = ap.process_archive(1, src_rar, out_zip, make_args(), sevenzip=SEVENZIP, workers=3, progress_cb=events.append)
        self.assertEqual(rec["status"], "archive-ok", rec)
        self.assertEqual(rec["ext"], ".rar")
        self.assertEqual(rec["output_ext"], ".zip")
        self.assertEqual(rec["images_total"], 3)
        self.assertEqual(rec["images_ok"], 2)
        self.assertEqual(rec["images_kept"], 1)
        self.assertEqual(rec["errors"], [])
        self.assertTrue(zipfile.is_zipfile(out_zip), "RAR output must be a real ZIP")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "out", "album.rar")), "no RAR fallback on success")
        self.assertEqual(before, sha256(src_rar), "original RAR must never be modified")
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            for n in ("photo.webp", "nested/pic.webp", "readme.txt", "tiny_fallback.bmp"):
                self.assertIn(n, names)
            self.assertNotIn("photo.jpg", names)
            self.assertEqual(zf.read("readme.txt"), b"RAR notes kept verbatim")
            with open(os.path.join(self.src_dir, "tiny_fallback.bmp"), "rb") as f:
                self.assertEqual(zf.read("tiny_fallback.bmp"), f.read(), "non-shrinking BMP stays byte-identical")
            for n in ("photo.webp", "nested/pic.webp"):
                with Image.open(io.BytesIO(zf.read(n))) as im:
                    self.assertEqual(im.format, "WEBP")
        self.assertTrue(any(st == "pack" for st in (e["stage"] for e in events)), "RAR was repacked after compressing images")

    @unittest.skipUnless(HAVE_7ZIP and RAR_EXE and os.path.isfile(RAR_EXE), "set WEBP_FORGE_TEST_RAR to Rar.exe to run RAR creation tests")
    def test_rar_no_shrink_still_produces_zip_and_error_fallback_keeps_rar_extension(self):
        tiny_dir = os.path.join(self.tmp, "rar_tiny_only")
        os.makedirs(tiny_dir)
        Image.new("RGB", (1, 1), (12, 34, 56)).save(os.path.join(tiny_dir, "tiny.bmp"), "BMP")
        src_rar = os.path.join(self.tmp, "tiny_only.rar")
        p = subprocess.run([RAR_EXE, "a", "-ma5", "-m0", "-idq", src_rar, "*"], cwd=tiny_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(p.returncode, 0, p.stdout)
        out_zip = os.path.join(self.tmp, "out", "tiny_only.zip")
        rec = ap.process_archive(1, src_rar, out_zip, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-ok", rec)
        self.assertEqual(rec["images_ok"], 0)
        self.assertTrue(zipfile.is_zipfile(out_zip))
        with zipfile.ZipFile(out_zip) as zf:
            self.assertEqual(set(zf.namelist()), {"tiny.bmp"})
        # 体量上限触发错误：不能把 RAR 字节改名成 .zip，回退副本必须保留 .rar
        out_zip2 = os.path.join(self.tmp, "out2", "tiny_only.zip")
        rec2 = ap.process_archive(1, src_rar, out_zip2, make_args(max_extract_bytes=1, max_extract_ratio=0), sevenzip=SEVENZIP)
        self.assertEqual(rec2["status"], "error", rec2)
        self.assertFalse(os.path.exists(out_zip2), "must not write RAR bytes to a .zip destination")
        self.assertTrue(rec2["dst"].lower().endswith(".rar"), rec2)
        self.assertEqual(sha256(src_rar), sha256(rec2["dst"]))
        # 缺少工具时同样回退原 RAR，不伪装成 ZIP
        out_zip3 = os.path.join(self.tmp, "out3", "tiny_only.zip")
        rec3 = ap.process_archive(1, src_rar, out_zip3, make_args(), sevenzip=None)
        self.assertEqual(rec3["status"], "error")
        self.assertIn("7z.exe", rec3["err"])
        self.assertTrue(rec3["dst"].lower().endswith(".rar"))
        self.assertEqual(sha256(src_rar), sha256(rec3["dst"]))

    def test_is_valid_archive(self):
        good = os.path.join(self.tmp, "album.zip")
        self._zip_from_dir(self.src_dir, good)
        self.assertTrue(ap.is_valid_archive(good))
        self.assertFalse(ap.is_valid_archive(os.path.join(self.tmp, "missing.zip")))
        junk = os.path.join(self.tmp, "junk.zip")
        with open(junk, "wb") as f:
            f.write(b"not a zip")
        self.assertFalse(ap.is_valid_archive(junk))

    @unittest.skipUnless(os.path.isfile(SEVENZIP), "tools/7z.exe not fetched")
    def test_7z_roundtrip(self):
        save_photo(os.path.join(self.src_dir, "nested", "pic.png"), "PNG", size=(640, 480), seed=4)
        with open(os.path.join(self.src_dir, "readme.txt"), "wb") as f:
            f.write(b"kept verbatim")
        src_7z = os.path.join(self.tmp, "album.7z")
        p = subprocess.run([SEVENZIP, "a", "-t7z", "-mx=1", "-y", "-bso0", "-bsp0", src_7z, "."], cwd=self.src_dir,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=ap.NO_WINDOW)
        self.assertEqual(p.returncode, 0, p.stderr)
        before = sha256(src_7z)
        out_7z = os.path.join(self.tmp, "out", "album.7z")
        rec = ap.process_archive(1, src_7z, out_7z, make_args(), sevenzip=SEVENZIP)
        self.assertEqual(rec["status"], "archive-ok", rec)
        self.assertTrue(os.path.isfile(out_7z))
        self.assertLess(os.path.getsize(out_7z), os.path.getsize(src_7z))
        self.assertEqual(before, sha256(src_7z))
        ex = os.path.join(self.tmp, "verify")
        os.makedirs(ex)
        p = subprocess.run([SEVENZIP, "x", "-y", "-p-", "-bso0", "-bsp0", "-o" + ex, out_7z],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=ap.NO_WINDOW)
        self.assertEqual(p.returncode, 0, p.stderr)
        got = set()
        for dp, dn, fns in os.walk(ex):
            for fn in fns:
                got.add(os.path.relpath(os.path.join(dp, fn), ex).replace("\\", "/"))
        self.assertEqual(got, {"photo.webp", "nested/pic.webp", "readme.txt"})
        with open(os.path.join(ex, "readme.txt"), "rb") as f:
            self.assertEqual(f.read(), b"kept verbatim")
        with Image.open(os.path.join(ex, "nested", "pic.webp")) as im:
            self.assertEqual(im.format, "WEBP")
            self.assertEqual(im.size, (640, 480))

    def test_7z_without_tool_falls_back(self):
        fake = os.path.join(self.tmp, "something.7z")
        with open(fake, "wb") as f:
            f.write(b"7z\xbc\xaf'\x1c" + b"0" * 64)
        out = os.path.join(self.tmp, "out", "something.7z")
        rec = ap.process_archive(1, fake, out, make_args(), sevenzip=None)
        self.assertEqual(rec["status"], "error")
        self.assertIn("7z.exe", rec["err"])
        self.assertEqual(sha256(fake), sha256(out))


class ToolchainPinTests(unittest.TestCase):
    def _module(self):
        import importlib.util
        path = os.path.join(ROOT, "scripts", "fetch_tools.py")
        spec = importlib.util.spec_from_file_location("webp_forge_fetch_tools", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_7zip_versions_and_hashes_are_pinned(self):
        m = self._module()
        self.assertEqual(m.SEVENZIP_VERSION, "26.06")
        self.assertEqual(m.SEVENZIP_SHA256, "9b697f65ecc2d9b0152f5ee96d72dde522a7827690349d9307935dacf40f42ec")
        self.assertEqual(m.SEVENZIP_BOOTSTRAP_SHA256, "256feca8e274e5da655e2a284fabafd9f554365eb164862089dacd4e8276d282")
        self.assertEqual(m.SEVENZIP_FILES, ("7z.exe", "7z.dll"))
        self.assertTrue(m.SEVENZIP_URL.endswith("/7z2606-x64.exe"))

    @unittest.skipUnless(HAVE_7ZIP, "full tools/7z.exe + 7z.dll not fetched")
    def test_installed_7zip_is_2606_with_full_rar_codecs(self):
        p = subprocess.run([SEVENZIP, "i"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=ap.NO_WINDOW)
        out = p.stdout.decode("utf-8", "replace")
        self.assertIn("7-Zip 26.06 (x64)", out)
        self.assertIn("Rar5", out)
        self.assertIn("Rar", out)
        self.assertGreater(os.path.getsize(SEVENZ_DLL), 1_500_000, "must be the full 7z.dll, not a reduced codec build")


class TaskPlannerTests(unittest.TestCase):
    """Pure planning tests (no Tk needed): include-subfolders / keep-tree / archive tasks."""

    @classmethod
    def setUpClass(cls):
        import webp_gui
        cls.gui = webp_gui

    def setUp(self):
        self.tmp = make_temp_dir("wpf_plan_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = os.path.join(self.tmp, "Photos")
        for rel, data in {
            "top.jpg": b"x", "top.txt": b"root-note", "pack.zip": b"zip-root",
            "sub/top.jpg": b"y", "sub/top.txt": b"sub-note", "sub/mid.jpg": b"z",
            "sub/inner.7z": b"7z-sub", "sub/deep/deep.jpg": b"d", "sub/deep/note.txt": b"deep-note",
        }.items():
            p = os.path.join(self.src, *rel.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
        os.makedirs(os.path.join(self.src, "emptydir"))
        self.dest = os.path.join(self.tmp, "out")

    def _plan(self, recursive=True, preserve=True, archives=False, sources=None, dest=None, verified_files=None, verified_archives=None):
        app = object.__new__(self.gui.App)
        app.sources = sources if sources is not None else [
            {"path": self.src, "kind": "folder", "n_files": 5, "copy_files": 3, "archive_files": 2, "bytes": 1}]
        args = SimpleNamespace(include_subfolders=recursive, preserve_structure=preserve, process_archives=archives)
        return self.gui.App.build_tasks(app, args, dest if dest is not None else self.dest, verified_files, verified_archives)

    @staticmethod
    def _rel(paths, base):
        return sorted(os.path.relpath(p, base).replace("\\", "/") for p in paths)

    def test_recursive_preserve_tree(self):
        copies, tasks, fallbacks, arcs = self._plan(recursive=True, preserve=True, archives=False)
        out_base = os.path.join(self.dest, "Photos")
        self.assertEqual(self._rel([t[1] for t in tasks], self.src), ["sub/deep/deep.jpg", "sub/mid.jpg", "sub/top.jpg", "top.jpg"])
        self.assertEqual(self._rel([t[2] for t in tasks], out_base), ["sub/deep/deep.webp", "sub/mid.webp", "sub/top.webp", "top.webp"])
        self.assertEqual(self._rel([c[2] for c in copies], out_base), ["pack.zip", "sub/deep/note.txt", "sub/inner.7z", "sub/top.txt", "top.txt"])
        self.assertEqual(arcs, [])
        self.assertEqual(set(fallbacks), {os.path.normcase(t[2]) for t in tasks})
        self.assertEqual(self._rel(list(fallbacks.values()), out_base), ["sub/deep/deep.jpg", "sub/mid.jpg", "sub/top.jpg", "top.jpg"])

    def test_without_subfolders_only_top_level(self):
        copies, tasks, fallbacks, arcs = self._plan(recursive=False, preserve=True, archives=False)
        out_base = os.path.join(self.dest, "Photos")
        self.assertEqual([t[1] for t in tasks], [os.path.join(self.src, "top.jpg")])
        self.assertEqual(self._rel([t[2] for t in tasks], out_base), ["top.webp"])
        self.assertEqual(self._rel([c[2] for c in copies], out_base), ["pack.zip", "top.txt"])
        self.assertEqual(arcs, [])
        self.assertEqual(list(fallbacks.values()), [os.path.join(out_base, "top.jpg")])

    def test_flatten_output_without_preserve_tree(self):
        copies, tasks, fallbacks, arcs = self._plan(recursive=True, preserve=False, archives=False)
        self.assertTrue(all(os.path.dirname(t[2]) == self.dest for t in tasks))
        self.assertTrue(all(os.path.dirname(c[2]) == self.dest for c in copies))
        self.assertEqual(sorted(os.path.basename(t[2]) for t in tasks), ["deep.webp", "mid.webp", "top (2).webp", "top.webp"])
        self.assertEqual(sorted(os.path.basename(c[2]) for c in copies), ["inner.7z", "note.txt", "pack.zip", "top (2).txt", "top.txt"])
        self.assertFalse(os.path.exists(os.path.join(self.dest, "Photos")))
        # 上游 v1.6.2 的“未变小原图回退副本”路径同样跟随平铺与重名规则
        fb_by_dst = {os.path.basename(k): os.path.basename(v) for k, v in fallbacks.items()}
        self.assertEqual(fb_by_dst, {"deep.webp": "deep.jpg", "mid.webp": "mid.jpg", "top (2).webp": "top (2).jpg", "top.webp": "top.jpg"})
        self.assertTrue(all(os.path.dirname(v) == self.dest for v in fallbacks.values()))

    def test_archives_in_folder_auto_mode(self):
        copies, tasks, fallbacks, arcs = self._plan(recursive=True, preserve=True, archives=True)
        out_base = os.path.join(self.dest, "Photos")
        self.assertEqual(sorted(a[1] for a in arcs), [os.path.join(self.src, "pack.zip"), os.path.join(self.src, "sub", "inner.7z")])
        self.assertEqual(self._rel([a[2] for a in arcs], out_base), ["pack.zip", "sub/inner.7z"])
        self.assertEqual(self._rel([c[2] for c in copies], out_base), ["sub/deep/note.txt", "sub/top.txt", "top.txt"])
        self.assertNotIn(os.path.join(self.src, "pack.zip"), [c[1] for c in copies])

    def test_archives_respect_subfolder_and_flatten_options(self):
        _copies, _tasks, _fallbacks, arcs = self._plan(recursive=False, preserve=True, archives=True)
        self.assertEqual([a[1] for a in arcs], [os.path.join(self.src, "pack.zip")])
        self.assertEqual([a[2] for a in arcs], [os.path.join(self.dest, "Photos", "pack.zip")])
        _copies, _tasks, _fallbacks, arcs = self._plan(recursive=True, preserve=False, archives=True)
        self.assertTrue(all(os.path.dirname(a[2]) == self.dest for a in arcs))
        self.assertEqual(sorted(os.path.basename(a[2]) for a in arcs), ["inner.7z", "pack.zip"])

    def test_standalone_archive_task(self):
        srcs = [{"path": os.path.join(self.src, "pack.zip"), "kind": "archive", "n_files": 0, "copy_files": 0, "archive_files": 1, "bytes": 8}]
        copies, tasks, fallbacks, arcs = self._plan(recursive=True, preserve=True, archives=True, sources=srcs)
        self.assertEqual(copies, [])
        self.assertEqual(tasks, [])
        self.assertEqual(fallbacks, {})
        self.assertEqual(arcs, [(1, os.path.join(self.src, "pack.zip"), os.path.join(self.dest, "pack.zip"))])

    def test_options_default_to_old_behaviour_when_absent(self):
        app = object.__new__(self.gui.App)
        app.sources = [{"path": self.src, "kind": "folder", "n_files": 5, "copy_files": 3, "bytes": 1}]
        copies, tasks, fallbacks, arcs = self.gui.App.build_tasks(app, SimpleNamespace(), self.dest)
        self.assertEqual(len(tasks), 4)
        self.assertEqual(len(copies), 5)
        self.assertEqual(len(fallbacks), 4)
        self.assertEqual(arcs, [])

    def test_output_root_overlapping_source_parent_is_rejected_before_writing(self):
        # P0-1：source=tmp/Photos，dest=tmp 时 preserve_tree 的输出根 tmp/Photos 正好等于源目录
        before_src = sorted(os.listdir(self.src))
        with self.assertRaises(self.gui.OutputLayoutError) as cm:
            self._plan(recursive=True, preserve=True, dest=self.tmp)
        self.assertIn("重叠", str(cm.exception))
        self.assertEqual(sorted(os.listdir(self.src)), before_src, "source folder must not receive any output")
        # 平铺模式 dest=tmp 的输出根 tmp 包含源目录，同样拒绝
        with self.assertRaises(self.gui.OutputLayoutError):
            self._plan(recursive=True, preserve=False, dest=self.tmp)
        # dest 在源内部也拒绝
        with self.assertRaises(self.gui.OutputLayoutError):
            self._plan(recursive=True, preserve=True, dest=os.path.join(self.src, "out_inside"))
        self.assertFalse(os.path.exists(os.path.join(self.src, "out_inside")))
        # 安全的兄弟输出目录允许
        copies, tasks, fallbacks, arcs = self._plan(recursive=False, preserve=True, dest=self.dest)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(len(copies), 2)

    def test_existing_disk_outputs_are_never_reused_for_new_tasks(self):
        # 缺陷 1：目标磁盘已有同名 WebP / 普通文件 / 回退原图 / 归档时，新任务必须自动改名
        save_photo(os.path.join(self.src, "fallback.png"), "PNG", size=(800, 600), seed=31)
        out_base = os.path.join(self.dest, "Photos")
        os.makedirs(out_base, exist_ok=True)
        sentinels = {}
        for name in ("top.webp", "top (2).webp", "top.txt", "pack.zip", "fallback.png", "fallback.webp"):
            p = os.path.join(out_base, name)
            data = ("EXISTING:" + name).encode("utf-8")
            with open(p, "wb") as f:
                f.write(data)
            sentinels[p] = data
        copies, tasks, fallbacks, arcs = self._plan(recursive=False, preserve=True, archives=False)
        # 已存在 top.webp 与 top (2).webp → top.jpg 的新 WebP 必须是 top (3).webp
        top_task = next(t for t in tasks if t[1].endswith("top.jpg"))
        self.assertEqual(os.path.basename(top_task[2]), "top (3).webp")
        self.assertEqual(os.path.basename(fallbacks[os.path.normcase(top_task[2])]), "top.jpg")
        # fallback.png：原图回退名 fallback.png 已被占用 → fallback (2).png；WebP 名 fallback.webp 被占 → fallback (2).webp
        fb_task = next(t for t in tasks if t[1].endswith("fallback.png"))
        self.assertEqual(os.path.basename(fb_task[2]), "fallback (2).webp")
        self.assertEqual(os.path.basename(fallbacks[os.path.normcase(fb_task[2])]), "fallback (2).png")
        # 普通文件与归档同样避让
        self.assertEqual(os.path.basename(next(c[2] for c in copies if c[1].endswith("top.txt"))), "top (2).txt")
        self.assertEqual(os.path.basename(next(c[2] for c in copies if c[1].endswith("pack.zip"))), "pack (2).zip")
        for p, data in sentinels.items():
            with open(p, "rb") as f:
                self.assertEqual(f.read(), data, "planner must not overwrite existing " + p)
        # 归档模式下，已有同名归档也改名
        _c, _t, _f, arcs = self._plan(recursive=False, preserve=True, archives=True)
        self.assertEqual(os.path.basename(next(a[2] for a in arcs if a[1].endswith("pack.zip"))), "pack (2).zip")
        for p, data in sentinels.items():
            with open(p, "rb") as f:
                self.assertEqual(f.read(), data)

    def test_verified_owned_outputs_can_be_reused_without_renaming(self):
        out_base = os.path.join(self.dest, "Photos")
        os.makedirs(out_base, exist_ok=True)
        src_abs = os.path.join(self.src, "top.jpg")
        webp_path = os.path.join(out_base, "top.webp")
        orig_path = os.path.join(out_base, "top.jpg")
        with open(webp_path, "wb") as f:
            f.write(b"owned valid output placeholder")
        norm = self.gui.norm_key
        verified = {
            norm(src_abs): {"kind": "webp", "src": src_abs, "out_path": webp_path, "webp_path": webp_path, "orig_path": orig_path},
        }
        copies, tasks, fallbacks, arcs = self._plan(recursive=False, preserve=True, verified_files=verified)
        task = next(t for t in tasks if norm(t[1]) == norm(src_abs))
        self.assertEqual(task[2], webp_path, "verified owned path must be reused, not numbered")
        self.assertEqual(fallbacks[os.path.normcase(webp_path)], orig_path)
        # 非自有（名称相同但 record 属于别的源）不能复用该路径
        other_key = norm(os.path.join(self.src, "other.jpg"))
        copies, tasks, fallbacks, arcs = self._plan(recursive=False, preserve=True, verified_files={other_key: verified[norm(src_abs)]})
        task = next(t for t in tasks if norm(t[1]) == norm(src_abs))
        self.assertEqual(os.path.basename(task[2]), "top (2).webp")

    def test_rar_sources_are_treated_as_archives_and_output_zip_paths(self):
        rar_root = os.path.join(self.tmp, "RarSet")
        for rel in ("pack.rar", "pack.zip", "sub/inner.RAR"):
            p = os.path.join(rar_root, *rel.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(b"rar-placeholder")
        srcs = [{"path": rar_root, "kind": "folder", "n_files": 0, "copy_files": 0, "archive_files": 3, "bytes": 1}]
        copies, tasks, fallbacks, arcs = self._plan(recursive=True, preserve=True, archives=True, sources=srcs)
        out_base = os.path.join(self.dest, "RarSet")
        # pack.rar → pack.zip；与原有 pack.zip 冲突 → 自动编号；嵌套大写 .RAR 也转 .zip
        self.assertEqual(self._rel([a[2] for a in arcs], out_base), ["pack (2).zip", "pack.zip", "sub/inner.zip"])
        self.assertEqual(copies, [])
        self.assertEqual(tasks, [])
        # 关闭递归只处理顶层 .rar
        _c, _t, _f, arcs = self._plan(recursive=False, preserve=True, archives=True, sources=srcs)
        top_rar = [a for a in arcs if a[1].lower().endswith(".rar")]
        self.assertEqual([os.path.basename(a[1]) for a in top_rar], ["pack.rar"])
        self.assertEqual([os.path.basename(a[2]) for a in top_rar], ["pack.zip"])
        self.assertFalse(any("inner" in a[1].lower() for a in arcs))
        # 平铺时 RAR 产物同样直接位于 dest 且扩展名 .zip
        _c, _t, _f, arcs = self._plan(recursive=True, preserve=False, archives=True, sources=srcs)
        self.assertTrue(all(os.path.dirname(a[2]) == self.dest for a in arcs))
        self.assertTrue(all(a[2].lower().endswith(".zip") for a in arcs))

    def test_standalone_rar_archive_task_outputs_zip(self):
        # 用真实存在的路径名替换为 .rar 只测试纯规划命名
        rar_path = os.path.join(self.tmp, "MyPack.RAR")
        with open(rar_path, "wb") as f:
            f.write(b"Rar!\x1a\x07\x01\x00")
        srcs = [{"path": rar_path, "kind": "archive", "n_files": 0, "copy_files": 0, "archive_files": 1, "bytes": 8}]
        copies, tasks, fallbacks, arcs = self._plan(archives=True, sources=srcs)
        self.assertEqual(copies, [])
        self.assertEqual(tasks, [])
        self.assertEqual(arcs, [(1, rar_path, os.path.join(self.dest, "MyPack.zip"))])


class DragDropFileClassificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import webp_gui
        cls.gui = webp_gui

    def _app(self, recursive=True, archives=False):
        app = object.__new__(self.gui.App)
        app.include_subfolders_var = SimpleNamespace(get=lambda: recursive)
        app.archive_mode_var = SimpleNamespace(get=lambda: archives)
        return app

    def test_classify_zip_as_archive_only_when_enabled(self):
        tmp = make_temp_dir("wpf_cls_")
        self.addCleanup(shutil.rmtree, tmp, True)
        z = os.path.join(tmp, "a.ZIP")
        open(z, "wb").close()
        app = self._app(archives=True)
        cls = self.gui.App._classify_source(app, z)
        self.assertEqual(cls["kind"], "archive")
        self.assertEqual(cls["archive_files"], 1)
        off = self.gui.App._classify_source(self._app(archives=False), z)
        self.assertEqual(off["kind"], "file")
        self.assertEqual(off["copy_files"], 1)
        r = os.path.join(tmp, "b.RaR")
        open(r, "wb").close()
        on_r = self.gui.App._classify_source(self._app(archives=True), r)
        self.assertEqual(on_r["kind"], "archive")
        self.assertEqual(on_r["archive_files"], 1)
        off_r = self.gui.App._classify_source(self._app(archives=False), r)
        self.assertEqual(off_r["kind"], "file")
        self.assertEqual(off_r["copy_files"], 1)

    def test_scan_folder_respects_recursive_flag(self):
        tmp = make_temp_dir("wpf_scan_")
        self.addCleanup(shutil.rmtree, tmp, True)
        os.makedirs(os.path.join(tmp, "sub"))
        for rel in ("a.jpg", "note.txt", "sub/b.png", "sub/pack.7z"):
            with open(os.path.join(tmp, *rel.split("/")), "wb") as f:
                f.write(b"1234")
        self.assertEqual(self.gui.App._scan_folder(tmp, True, True), (2, 8, 1, 4, 1, 4))
        self.assertEqual(self.gui.App._scan_folder(tmp, False, True), (1, 4, 1, 4, 0, 0))
        self.assertEqual(self.gui.App._scan_folder(tmp, True, False), (2, 8, 2, 8, 0, 0))


class ResumeValidationTests(unittest.TestCase):
    """缺陷 2：续传必须验证源/输出内容摘要、大小/mtime、参数和程序版本；旧 WebP 不得误跳过。"""

    @classmethod
    def setUpClass(cls):
        import webp_gui
        cls.gui = webp_gui

    def setUp(self):
        self.tmp = make_temp_dir("wpf_resume_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.args = make_args(cwebp=CWEBP, gif2webp=GIF2WEBP, overwrite=False)
        self.src = os.path.join(self.tmp, "a.jpg")
        with open(self.src, "wb") as f:
            f.write(b"source-image-content-v1" * 100)
        self.out = os.path.join(self.tmp, "a.webp")
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), (30, 120, 210)).save(buf, "WEBP")
        with open(self.out, "wb") as f:
            f.write(buf.getvalue())

    def _record(self, kind="webp", src=None, out=None, args=None, **extra):
        g = self.gui
        src, out, args = src or self.src, out or self.out, args or self.args
        ss, so = os.stat(src), os.stat(out)
        sig = g.conversion_signature(args) if kind in ("webp", "orig") else g.copy_signature(args)
        rec = {"schema": g.FILE_STATE_VERSION, "kind": kind, "src": src, "out_path": out,
               "src_size": ss.st_size, "src_mtime_ns": ss.st_mtime_ns, "src_sha256": g.file_sha256(src),
               "out_size": so.st_size, "out_mtime_ns": so.st_mtime_ns, "out_sha256": g.file_sha256(out),
               "signature": sig, "app_version": g.APP_VERSION}
        rec.update(extra)
        return rec

    def _check(self, rec, args=None):
        key = self.gui.norm_key(rec["src"])
        return self.gui.validate_file_records({key: rec}, args or self.args)

    def test_valid_webp_record_is_accepted(self):
        rec = self._record("webp", orig_path=os.path.join(self.tmp, "a.jpg"), webp_path=self.out)
        self.assertIn(self.gui.norm_key(self.src), self._check(rec))

    def test_valid_records_for_original_fallback_and_plain_copy(self):
        orig_out = os.path.join(self.tmp, "a (2).jpg")
        shutil.copy2(self.src, orig_out)
        rec_orig = self._record("orig", out=orig_out, webp_path=self.out, orig_path=orig_out)
        self.assertIn(self.gui.norm_key(self.src), self._check(rec_orig))
        copy_src = os.path.join(self.tmp, "note.bin")
        copy_out = os.path.join(self.tmp, "note (2).bin")
        with open(copy_src, "wb") as f:
            f.write(b"verbatim data" * 77)
        shutil.copy2(copy_src, copy_out)
        rec_copy = self._record("copy", src=copy_src, out=copy_out)
        self.assertIn(self.gui.norm_key(copy_src), self._check(rec_copy))

    def test_different_valid_webp_or_changed_timestamps_are_rejected(self):
        rec = self._record("webp", webp_path=self.out, orig_path=os.path.join(self.tmp, "a.jpg"))
        # 用另一张有效 WebP 替换，即使 mtime 更新也必须拒绝
        buf = io.BytesIO()
        Image.new("RGB", (16, 16), (250, 10, 20)).save(buf, "WEBP", lossless=True)
        with open(self.out, "wb") as f:
            f.write(buf.getvalue())
        os.utime(self.out, ns=(os.stat(self.out).st_atime_ns, time.time_ns() + 5_000_000_000))
        self.assertEqual(self._check(rec), {})
        # 相同大小但 mtime_ns 不同也必须拒绝（重新生成记录后只改时间）
        rec2 = self._record("webp", webp_path=self.out, orig_path=os.path.join(self.tmp, "a.jpg"))
        st = os.stat(self.out)
        new_ns = st.st_mtime_ns + 1_000_000  # 大于 NTFS 的 100ns 时间片，确保实际写回的时间确实变化
        os.utime(self.out, ns=(st.st_atime_ns, new_ns))
        self.assertNotEqual(os.stat(self.out).st_mtime_ns, rec2["out_mtime_ns"])
        self.assertEqual(self._check(rec2), {})

    def test_changed_source_content_is_rejected_even_if_output_is_newer(self):
        rec = self._record("webp", webp_path=self.out, orig_path=os.path.join(self.tmp, "a.jpg"))
        old_out_ns = os.stat(self.out).st_mtime_ns
        with open(self.src, "wb") as f:
            f.write(b"DIFFERENT source bytes after edit" * 100)
        os.utime(self.src, ns=(old_out_ns - 10_000_000_000, old_out_ns - 10_000_000_000))  # 源更旧，旧 WebP 仍更新
        self.assertGreater(os.stat(self.out).st_mtime_ns, os.stat(self.src).st_mtime_ns)
        self.assertEqual(self._check(rec), {})
        # 即使伪造源 mtime/size 与原记录一致，只要内容 SHA-256 不同也必须拒绝
        rec2 = self._record("webp", webp_path=self.out, orig_path=os.path.join(self.tmp, "a.jpg"))
        rec2["src_size"] = os.stat(self.src).st_size
        rec2["src_mtime_ns"] = os.stat(self.src).st_mtime_ns
        # 保留 rec2 原记录里的旧摘要，但源内容长度变了 → 上面重建记录时已取新摘要；手工恢复旧摘要场景：
        rec3 = dict(rec2)
        rec3["src_sha256"] = "0" * 64
        self.assertEqual(self._check(rec3), {})

    def test_output_size_mismatch_quality_change_and_app_version_change_rejected(self):
        rec = self._record("webp", webp_path=self.out, orig_path=os.path.join(self.tmp, "a.jpg"))
        rec_bad_size = dict(rec)
        rec_bad_size["out_size"] = rec["out_size"] + 1
        self.assertEqual(self._check(rec_bad_size), {})
        rec_bad_out_hash = dict(rec)
        rec_bad_out_hash["out_sha256"] = "f" * 64
        self.assertEqual(self._check(rec_bad_out_hash), {})
        # 转换质量参数变化 → 签名不匹配
        changed = make_args(cwebp=CWEBP, gif2webp=GIF2WEBP, overwrite=False, jpg_quality=90)
        self.assertEqual(self._check(rec, args=changed), {})
        # 压缩参数相同但程序版本变化 → 也必须重新处理
        old_ver = self.gui.APP_VERSION
        try:
            self.gui.APP_VERSION = old_ver + ".1"
            self.assertEqual(self._check(rec), {})
        finally:
            self.gui.APP_VERSION = old_ver
        # 恢复后仍有效，确认上面的拒绝确实由版本变化引起
        self.assertIn(self.gui.norm_key(self.src), self._check(rec))

    def test_copy_record_rejects_replaced_or_nonidentical_output(self):
        copy_src = os.path.join(self.tmp, "note.bin")
        copy_out = os.path.join(self.tmp, "note (2).bin")
        with open(copy_src, "wb") as f:
            f.write(b"original bytes" * 50)
        shutil.copy2(copy_src, copy_out)
        rec = self._record("copy", src=copy_src, out=copy_out)
        self.assertIn(self.gui.norm_key(copy_src), self._check(rec))
        with open(copy_out, "wb") as f:
            f.write(b"tampered bytes" * 50)  # 同长度、可能同 mtime 精度，但摘要不同
        self.assertEqual(self._check(rec), {})


class TotalProgressUiTests(unittest.TestCase):
    """Pure formatting/state tests for the dedicated overall progress bar (no Tk display needed)."""

    @classmethod
    def setUpClass(cls):
        import webp_gui
        cls.gui = webp_gui

    class _Bar:
        def __init__(self):
            self.value = None

        def set(self, value):
            self.value = value

    class _Var:
        def __init__(self):
            self.value = ""

        def set(self, value):
            self.value = value

    def _app(self):
        app = object.__new__(self.gui.App)
        app.total_progress = self._Bar()
        app.total_text_var = self._Var()
        app.pause_event = threading.Event()
        app._paused_confirmed = False
        app._total_done = 0.0
        app._total_all = 0
        return app

    def test_prepare_running_paused_and_completed_states(self):
        app = self._app()
        gui = self.gui
        gui.App._update_total(app, 0, 0, "准备中…")
        self.assertEqual(app.total_progress.value, 0)
        self.assertEqual(app.total_text_var.value, "准备中…")
        gui.App._update_total(app, 6, 16)
        self.assertAlmostEqual(app.total_progress.value, 0.375)
        self.assertEqual(app.total_text_var.value, "6 / 16 项 · 37%")
        app.pause_event.set()
        gui.App._update_total(app, 6, 16)
        self.assertEqual(app.total_text_var.value, "6 / 16 项 · 37% · 正在暂停…")
        app._paused_confirmed = True
        gui.App._update_total(app, 6, 16)
        self.assertEqual(app.total_text_var.value, "6 / 16 项 · 37% · 已暂停")
        app.pause_event.clear()
        app._paused_confirmed = False
        gui.App._update_total(app, 16, 16)
        self.assertEqual(app.total_progress.value, 1.0)
        self.assertEqual(app.total_text_var.value, "16 / 16 项 · 100%")

    def test_fractional_archive_progress_and_resume_base(self):
        app = self._app()
        gui = self.gui
        # 总进度从续传已完成的 4 项开始，而不是从 0 开始
        gui.App._update_total(app, 4, 20)
        self.assertAlmostEqual(app.total_progress.value, 0.2)
        self.assertEqual(app.total_text_var.value, "4 / 20 项 · 20%")
        # 压缩包内部按小数累加：已完成 4 + 当前包 0.385
        gui.App._update_total(app, 4.385, 20)
        self.assertAlmostEqual(app.total_progress.value, 0.21925)
        self.assertEqual(app.total_text_var.value, "4 / 20 项 · 21%")
        gui.App._update_total(app, 20, 20)
        self.assertEqual(app.total_progress.value, 1.0)
        self.assertEqual(app.total_text_var.value, "20 / 20 项 · 100%")


if __name__ == "__main__":
    unittest.main(verbosity=2)
