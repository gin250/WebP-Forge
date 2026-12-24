# -*- coding: utf-8 -*-
"""压缩包流水线：安全解压 → 用 WebP Forge 的固定规则压缩包内图片 → 重新打包。

只在临时目录中操作，原始压缩包永不修改。最终只把重新打包好的压缩包写到输出目录
（如果重打包没有收益，则原样复制一份原压缩包）。

  - .zip : Python 标准库解压 / 重新打包（DEFLATE），逐文件 CRC 校验
  - .7z  : 使用官方 7-Zip 独立命令行工具 7za.exe 解压 / 重新打包
  - 包内非图片文件：字节不变地保留；图片压缩后没有变小的，保留原图片
  - 包内图片改名规则与主程序一致：a.jpg → a.webp，重名时自动追加 (2)、(3)…
"""
import os
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import zipfile

import convert_to_webp as core

ARCHIVE_EXTS = {".zip", ".7z"}
ZIP_COMPRESSLEVEL = 6
SEVENZIP_LEVEL = 7
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x4000  # 不弹窗 + 低于正常优先级
_CHUNK = 1024 * 1024


class ArchiveError(Exception):
    """压缩包无法安全处理；调用方会保留原压缩包并报告原因。"""


class ArchiveCancelled(Exception):
    """用户取消。"""


def is_valid_archive(path):
    """快速检查磁盘上的文件是否像一个完整的 ZIP / 7Z 压缩包（用于断点续传判断）。"""
    try:
        ext = os.path.splitext(path)[1].lower()
        if os.path.getsize(path) <= 0:
            return False
        if ext == ".zip":
            with zipfile.ZipFile(path) as zf:
                # 能正常打开并读取中央目录即可（空 ZIP 也合法）
                zf.infolist()
                return True
        if ext == ".7z":
            with open(path, "rb") as f:
                return f.read(6) == b"7z\xbc\xaf'\x1c"
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError):
        return False
    return False


def _zip_member_parts(name):
    """把 ZIP 条目名转为安全的相对路径段；拒绝绝对路径、盘符、.. 与符号链接。"""
    normalized = name.replace("\\", "/")
    if "\x00" in normalized:
        raise ArchiveError("压缩包内存在非法文件名")
    if normalized.startswith("/"):
        raise ArchiveError("压缩包内存在不安全的绝对路径")
    parts = []
    for part in normalized.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or ":" in part:
            raise ArchiveError("压缩包内存在不安全的路径（.. 或盘符）")
        parts.append(part)
    return parts


def _extract_zip(src, root):
    """解压 ZIP 到 root，返回 (文件数, 解压总字节)。逐条目校验路径与 CRC。"""
    files = 0
    total = 0
    root_abs = os.path.abspath(root)
    try:
        zf = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError) as e:
        raise ArchiveError(f"不是有效的 ZIP 压缩包：{e}") from e
    with zf:
        infos = zf.infolist()
        if len(infos) > 1000000:
            raise ArchiveError("压缩包条目数量异常，已拒绝处理")
        for info in infos:
            parts = _zip_member_parts(info.filename)
            if not parts:
                continue
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ArchiveError("压缩包内包含符号链接，已拒绝处理")
            dst = os.path.join(root_abs, *parts)
            # 二次确认目标仍在解压目录内（纵深防御）
            if os.path.commonpath([os.path.normcase(root_abs), os.path.normcase(os.path.abspath(dst))]) != os.path.normcase(root_abs):
                raise ArchiveError("压缩包条目试图逃逸解压目录")
            if info.is_dir() or info.filename.endswith("/") or info.filename.endswith("\\"):
                os.makedirs(dst, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                with zf.open(info, "r") as fin, open(dst, "wb") as fout:
                    shutil.copyfileobj(fin, fout, _CHUNK)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as e:
                # RuntimeError：加密条目 / 不支持的压缩算法；BadZipFile：CRC 错误
                raise ArchiveError(f"解压失败：{e}") from e
            files += 1
            total += info.file_size
            _apply_zip_mtime(dst, info.date_time)
    return files, total


def _apply_zip_mtime(path, date_time):
    try:
        ts = time.mktime((date_time[0], date_time[1], date_time[2], date_time[3], date_time[4], date_time[5], 0, 0, -1))
        os.utime(path, (ts, ts))
    except (OverflowError, OSError, ValueError, TypeError):
        pass


def _run_tool(args, cwd=None, timeout=1800):
    """运行 7za 子进程，返回 CompletedProcess（bytes 输出）。"""
    try:
        return subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=NO_WINDOW, timeout=timeout)
    except FileNotFoundError as e:
        raise ArchiveError(f"找不到 7-Zip 工具：{os.path.basename(args[0])}") from e
    except subprocess.TimeoutExpired as e:
        raise ArchiveError("7-Zip 处理超时") from e
    except OSError as e:
        raise ArchiveError(f"无法启动 7-Zip：{e}") from e


def _tool_message(p):
    text = (p.stderr or b"") + b"\n" + (p.stdout or b"")
    for enc in ("utf-8", "mbcs", "gbk"):
        try:
            s = text.decode(enc, "replace")
        except LookupError:
            continue
        lines = [ln.strip() for ln in s.replace("\r", "\n").split("\n") if ln.strip()]
        # 过滤 7-Zip 的横幅 / 统计行，保留错误描述
        lines = [ln for ln in lines if not ln.startswith(("7-Zip ", "Scanning", "Open ", "Errors:", "Warnings:", "System ERROR"))]
        if lines:
            return " | ".join(lines[:3])[:220]
    return f"7-Zip 退出码 {p.returncode}"


def _extract_7z(src, root, sevenzip):
    if not sevenzip or not os.path.isfile(sevenzip):
        raise ArchiveError("缺少 7za.exe，无法处理 7Z 压缩包（请重新运行 scripts/fetch_tools.py 或重新下载完整程序）")
    p = _run_tool([sevenzip, "x", "-y", "-p-", "-bso0", "-bsp0", "-sccUTF-8", "-o" + os.path.abspath(root), os.path.abspath(src)])
    if p.returncode != 0:
        raise ArchiveError("解压失败：" + _tool_message(p))
    files = 0
    total = 0
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            try:
                total += os.path.getsize(os.path.join(dp, fn))
                files += 1
            except OSError:
                pass
    return files, total


def _walk_tree(root):
    """按稳定顺序返回 (相对目录列表, [(绝对文件路径, 相对路径)])，相对路径用 / 分隔。"""
    dirs = []
    files = []
    for dp, dn, fns in os.walk(root):
        dn.sort(key=str.casefold)
        rel_dir = os.path.relpath(dp, root)
        if rel_dir != ".":
            dirs.append(rel_dir.replace(os.sep, "/"))
        for dn_i in dn:
            full_d = os.path.join(dp, dn_i)
            rel_d = os.path.relpath(full_d, root).replace(os.sep, "/")
            if not os.listdir(full_d):
                dirs.append(rel_d)
        for fn in sorted(fns, key=str.casefold):
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            files.append((full, rel))
    # 去重并排序（目录条目只需要一次）
    return sorted(set(dirs), key=str.casefold), files


def _dos_datetime(ts):
    try:
        t = time.localtime(ts)
        year = max(1980, t.tm_year)
        return (year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec)
    except (OSError, OverflowError, ValueError):
        return (1980, 1, 1, 0, 0, 0)


def _pack_zip(root, tmp_path, src_path):
    dirs, files = _walk_tree(root)
    try:
        with zipfile.ZipFile(src_path) as zsrc:
            comment = zsrc.comment
    except (OSError, zipfile.BadZipFile):
        comment = b""
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=ZIP_COMPRESSLEVEL, allowZip64=True) as zf:
            if comment:
                zf.comment = comment
            for rel in dirs:
                zi = zipfile.ZipInfo(rel + "/", date_time=_dos_datetime(time.time()))
                zi.external_attr = (0o40755 << 16) | 0x10
                zf.writestr(zi, b"")
            for full, rel in files:
                try:
                    st = os.stat(full)
                except OSError as e:
                    raise ArchiveError(f"重新打包时无法读取：{e}") from e
                zi = zipfile.ZipInfo(rel, date_time=_dos_datetime(st.st_mtime))
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = ((st.st_mode & 0xFFFF) << 16) or (0o100644 << 16)
                zi.file_size = st.st_size
                with open(full, "rb") as fin, zf.open(zi, "w", force_zip64=st.st_size >= zipfile.ZIP64_LIMIT) as fout:
                    shutil.copyfileobj(fin, fout, _CHUNK)
    except ArchiveError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as e:
        raise ArchiveError(f"重新打包 ZIP 失败：{e}") from e
    _validate_zip(tmp_path)


def _validate_zip(path):
    try:
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ArchiveError(f"新压缩包校验失败：{bad}")
    except ArchiveError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as e:
        raise ArchiveError(f"新压缩包校验失败：{e}") from e


def _pack_7z(root, tmp_path, sevenzip, workers):
    if not sevenzip or not os.path.isfile(sevenzip):
        raise ArchiveError("缺少 7za.exe，无法处理 7Z 压缩包")
    if not os.listdir(root):
        raise ArchiveError("压缩包内没有可重新打包的内容")
    threads = max(1, min(16, int(workers or 1)))
    p = _run_tool([sevenzip, "a", "-t7z", f"-mx={SEVENZIP_LEVEL}", f"-mmt={threads}", "-y", "-bso0", "-bsp0", "-sccUTF-8",
                   os.path.abspath(tmp_path), "*"], cwd=root)
    if p.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) == 0:
        raise ArchiveError("重新打包 7Z 失败：" + _tool_message(p))
    # 完整性测试：解压全部数据并校验 CRC
    p = _run_tool([sevenzip, "t", "-y", "-p-", "-bso0", "-bsp0", os.path.abspath(tmp_path)])
    if p.returncode != 0:
        raise ArchiveError("新 7Z 压缩包校验失败：" + _tool_message(p))


def _unique_rel(rel, used):
    """对输出路径（相对解压根目录）做大小写不敏感的去重：a.webp → a (2).webp。"""
    key = os.path.normcase(os.path.normpath(rel))
    if key not in used:
        used.add(key)
        return rel
    dirname, name = os.path.split(rel)
    stem, ext = os.path.splitext(name)
    k = 2
    while True:
        cand = os.path.join(dirname, f"{stem} ({k}){ext}") if dirname else f"{stem} ({k}){ext}"
        if os.path.normcase(os.path.normpath(cand)) not in used:
            used.add(os.path.normcase(os.path.normpath(cand)))
            return cand
        k += 1


def _copy_original(src, dst):
    """把原压缩包原子地复制到输出路径（不会改动源文件）。"""
    if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dst)):
        return os.path.getsize(src)
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    tmp = dst + f".part.{os.getpid()}.{threading.get_ident()}"
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return os.path.getsize(dst)


def _make_work_root():
    """为单个压缩包创建隔离的临时工作目录（位于系统临时目录，随机名称）。"""
    base = tempfile.gettempdir()
    for _ in range(20):
        path = os.path.join(base, "WebPForge_archive_" + secrets.token_hex(8))
        try:
            os.makedirs(path)
            return path
        except FileExistsError:
            continue
    raise ArchiveError("无法创建临时工作目录")


def process_archive(idx, src, dst, args, sevenzip=None, cancel_event=None, progress_cb=None, workers=1,
                    pause_event=None, pause_cb=None):
    """处理单个压缩包，返回结果 dict（不向上抛异常）。

    传入 pause_event（threading.Event，set 表示暂停）可在解压后、每张图片之间、重新打包前
    协作式暂停；正在编码的单张图片会先完成，已写出的临时结果保留，继续后接着处理。

    status:
      archive-ok       重新打包成功，且新压缩包比原压缩包小，已写入 dst
      archive-unchanged 无可收益的压缩或重打包后没变小，已将原压缩包原样复制到 dst
      archive-cancelled 用户取消，不写输出
      error            压缩包损坏/加密/不安全等，已将原压缩包原样复制到 dst，并给出 err
    """
    t0 = time.perf_counter()
    src = os.path.abspath(src)
    dst = os.path.abspath(dst)
    ext = os.path.splitext(src)[1].lower()
    rec = {
        "idx": idx, "archive": True, "src": src, "dst": dst, "ext": ext, "src_bytes": 0, "out_bytes": 0,
        "status": "", "err": "", "mode": "", "ms": 0, "files_total": 0, "images_total": 0, "images_ok": 0,
        "images_kept": 0, "modes": {}, "errors": [], "rebuilt": False,
    }

    def emit(stage, done=0, total=0, current="", ok=0):
        if progress_cb:
            try:
                progress_cb({"stage": stage, "done": done, "total": total, "current": current, "ok": ok})
            except Exception:  # noqa
                pass

    def cancelled():
        return cancel_event is not None and cancel_event.is_set()

    def wait_if_paused():
        """协作式暂停：暂停期间不启动下一张图片，继续或取消后返回。"""
        if pause_event is None:
            if cancelled():
                raise ArchiveCancelled()
            return
        announced = False
        while pause_event.is_set():
            if not announced:
                announced = True
                if pause_cb:
                    try:
                        pause_cb()
                    except Exception:  # noqa
                        pass
            if cancelled():
                raise ArchiveCancelled()
            time.sleep(0.05)
        if cancelled():
            raise ArchiveCancelled()

    work_root = None
    try:
        rec["src_bytes"] = os.path.getsize(src)
        same_path = os.path.normcase(src) == os.path.normcase(dst)
        if ext not in ARCHIVE_EXTS:
            raise ArchiveError("不支持的压缩包格式：" + ext)
        wait_if_paused()
        emit("extract")
        work_root = _make_work_root()
        extract_dir = os.path.join(work_root, "extract")
        stage_dir = os.path.join(work_root, "stage")
        out_dir = os.path.join(work_root, "out")
        os.makedirs(extract_dir)
        os.makedirs(stage_dir)
        os.makedirs(out_dir)
        if ext == ".zip":
            files_n, _ = _extract_zip(src, extract_dir)
        else:
            files_n, _ = _extract_7z(src, extract_dir, sevenzip)
        rec["files_total"] = files_n
        if cancelled():
            raise ArchiveCancelled()
        wait_if_paused()

        # ---------- 盘点：保留所有原文件名占位；找出可压缩的图片 ----------
        _dirs, all_files = _walk_tree(extract_dir)
        used = set()
        images = []
        for full, rel in all_files:
            used.add(os.path.normcase(os.path.normpath(rel)))
            if os.path.splitext(full)[1].lower() in core.SRC_EXTS:
                images.append((full, rel))
        rec["images_total"] = len(images)
        rec["images_kept"] = len(images)
        emit("compress", 0, len(images), "正在准备")

        total_img = len(images)
        ok_n = 0
        for n, (full, rel) in enumerate(images, 1):
            wait_if_paused()
            emit("compress", n - 1, total_img, os.path.basename(full), ok_n)
            try:
                st = os.stat(full)
            except OSError as e:
                rec["errors"].append({"src": rel, "err": f"读取失败：{e}"})
                continue
            stage_path = os.path.join(stage_dir, f"{n:05d}.webp")
            try:
                one = core.convert_one((idx, full, stage_path, args))
            except Exception as e:  # noqa
                one = {"status": "error", "err": str(e)[:160]}
            if cancelled():
                raise ArchiveCancelled()
            if one.get("status") != "ok":
                if one.get("status") == "error":
                    rec["errors"].append({"src": rel, "err": one.get("err") or "压缩失败"})
                try:
                    if os.path.exists(stage_path):
                        os.remove(stage_path)
                except OSError:
                    pass
                continue
            # 成功：为 .webp 选一个不与任何原有文件/之前结果冲突的相对路径
            out_rel = _unique_rel(os.path.join(os.path.dirname(rel), os.path.splitext(os.path.basename(rel))[0] + ".webp"), used)
            final_path = os.path.join(extract_dir, out_rel)
            try:
                os.makedirs(os.path.dirname(final_path), exist_ok=True)
                os.replace(stage_path, final_path)
            except OSError as e:
                rec["errors"].append({"src": rel, "err": f"写入失败：{e}"})
                try:
                    if os.path.exists(final_path):
                        os.remove(final_path)
                except OSError:
                    pass
                continue
            # 保留源图片的修改时间，归档内时间信息更贴近原始压缩包
            try:
                os.utime(final_path, (st.st_atime, st.st_mtime))
            except OSError:
                pass
            # 只有新文件就位后才移除原图片
            try:
                os.remove(full)
            except OSError as e:
                # 回滚：保留原图片（此时目录中可能同时有两者，重新打包前清理新文件）
                try:
                    os.remove(final_path)
                except OSError:
                    pass
                rec["errors"].append({"src": rel, "err": f"替换原图失败：{e}"})
                continue
            ok_n += 1
            rec["modes"][one.get("mode", "")] = rec["modes"].get(one.get("mode", ""), 0) + 1
            emit("compress", n, total_img, os.path.basename(full), ok_n)
            wait_if_paused()
        rec["images_ok"] = ok_n
        rec["images_kept"] = total_img - ok_n
        if ok_n == 0:
            rec["status"] = "archive-unchanged"
            rec["mode"] = "archive(kept: no smaller images)"
            rec["out_bytes"] = _copy_original(src, dst)
            return rec
        if cancelled():
            raise ArchiveCancelled()

        # ---------- 重新打包到临时文件（与最终输出版本同一磁盘，便于原子替换） ----------
        wait_if_paused()
        emit("pack", 0, 1, "正在重新打包")
        dst_dir = os.path.dirname(dst) or "."
        os.makedirs(dst_dir, exist_ok=True)
        tmp_out = os.path.join(dst_dir, f".{os.path.basename(dst)}.{os.getpid()}.{threading.get_ident()}.archive.tmp{ext}")
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
            if ext == ".zip":
                _pack_zip(extract_dir, tmp_out, src)
            else:
                _pack_7z(extract_dir, tmp_out, sevenzip, workers)
            new_size = os.path.getsize(tmp_out)
            if cancelled():
                raise ArchiveCancelled()
            if new_size < rec["src_bytes"] and not same_path:
                os.replace(tmp_out, dst)
                rec["status"] = "archive-ok"
                rec["out_bytes"] = new_size
                rec["mode"] = f"archive-{ext[1:]}-repacked"
                rec["rebuilt"] = True
            else:
                # 重打包没变小（或输出位置与源相同）：保留原压缩包，不经任何改写
                _cleanup_file(tmp_out)
                rec["status"] = "archive-unchanged"
                rec["mode"] = "archive(kept: no archive savings)"
                rec["out_bytes"] = _copy_original(src, dst)
        finally:
            _cleanup_file(tmp_out)
        return rec
    except ArchiveCancelled:
        rec["status"] = "archive-cancelled"
        rec["err"] = "用户取消"
        return rec
    except ArchiveError as e:
        rec["status"] = "error"
        rec["err"] = str(e)[:220]
        if rec["src_bytes"]:
            try:
                rec["out_bytes"] = _copy_original(src, dst)
                rec["mode"] = "archive(original copy)"
            except OSError as ce:
                rec["out_bytes"] = 0
                rec["err"] = f"{rec['err']}；保留原压缩包失败：{ce}"[:220]
        return rec
    except Exception as e:  # noqa
        rec["status"] = "error"
        rec["err"] = f"{type(e).__name__}: {e}"[:220]
        if rec["src_bytes"] and not rec["out_bytes"]:
            try:
                rec["out_bytes"] = _copy_original(src, dst)
                rec["mode"] = "archive(original copy)"
            except OSError:
                pass
        return rec
    finally:
        rec["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if work_root:
            shutil.rmtree(work_root, ignore_errors=True)


def _cleanup_file(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
