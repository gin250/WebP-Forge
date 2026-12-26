# -*- coding: utf-8 -*-
"""压缩包流水线：安全解压 → 用 WebP Forge 的固定规则压缩包内图片 → 重新打包。

支持：
  - .zip : Python 标准库解压 / 重新打包（DEFLATE），逐文件 CRC 校验
  - .7z  : 官方 7-Zip 26.06 完整控制台工具（7z.exe + 7z.dll）解压 / 重新打包为 .7z
  - .rar : 同一套官方 7-Zip 完整工具（含 RAR/RAR5 解码器）解压，重新打包为通用 .zip
  - 包内非图片文件：字节不变地保留；图片压缩后没有变小的，保留原图片
  - 包内图片改名规则与主程序一致：a.jpg → a.webp，重名时自动追加 (2)、(3)…

安全边界：
  - 只在随机命名的隔离临时目录工作；原压缩包永不修改
  - ZIP 先校验全部条目路径/符号链接/声明大小，再落盘；实际写出字节时再次限额
  - 7z/RAR 解压后统一校验真实路径、符号链接/重解析点、常规文件类型、总大小、条目数、深度
  - 默认解压上限 32 GiB，并限制相对原包的膨胀比例（默认 1000×，至少允许 256 MiB），
    可通过 args.max_extract_bytes / args.max_extract_ratio 调整；取消/暂停检查贯穿读写块
  - 包内图片使用工作线程并行编码，输出路径预分配确定且避开所有原文件与目录名
"""
import concurrent.futures as cf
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

ARCHIVE_EXTS = {".zip", ".7z", ".rar"}
ARCHIVE_STATE_VERSION = 2   # v2: 记录程序版本、压缩参数/布局签名、源与输出完整指纹；缺记录/旧格式重跑
ZIP_COMPRESSLEVEL = 6
SEVENZIP_LEVEL = 7
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x4000  # 不弹窗 + 低于正常优先级
_CHUNK = 1024 * 1024

# 解压安全限额（可在 GUI/测试通过 args.max_extract_bytes / max_extract_ratio 覆盖；0 表示关闭对应限制）
DEFAULT_MAX_EXTRACT_BYTES = 32 * 1024 * 1024 * 1024   # 32 GiB
DEFAULT_MAX_EXTRACT_RATIO = 1000                       # 相对原压缩包体积最大膨胀倍数
MIN_RATIO_ALLOWANCE = 256 * 1024 * 1024               # 小包至少允许 256 MiB，避免误伤高压缩比的小图包
MAX_ARCHIVE_ENTRIES = 1_000_000
MAX_ARCHIVE_DEPTH = 256
FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class ArchiveError(Exception):
    """压缩包无法安全处理；调用方会保留原压缩包并报告原因。"""


class ArchiveCancelled(Exception):
    """用户取消。"""


class _ToolResult:
    __slots__ = ("status", "returncode", "stdout", "stderr")

    def __init__(self, status, returncode=None, stdout=b"", stderr=b""):
        self.status = status          # ok / failed / cancelled / paused / timeout
        self.returncode = returncode
        self.stdout = stdout or b""
        self.stderr = stderr or b""


def archive_output_ext(ext):
    """输入压缩包扩展名 → 输出格式扩展名。RAR 总是转为 ZIP，其余同格式。"""
    ext = (ext or "").lower()
    if ext == ".rar":
        return ".zip"
    if ext in (".zip", ".7z"):
        return ext
    return None


def is_valid_archive(path):
    """快速检查磁盘上的文件是否像一个完整的 ZIP / 7Z / RAR 压缩包（用于断点续传辅助判断）。"""
    try:
        ext = os.path.splitext(path)[1].lower()
        if os.path.getsize(path) <= 0:
            return False
        if ext == ".zip":
            with zipfile.ZipFile(path) as zf:
                zf.infolist()
                return True
        if ext in (".7z", ".rar"):
            with open(path, "rb") as f:
                head = f.read(8)
            if ext == ".7z":
                return head[:6] == b"7z\xbc\xaf'\x1c"
            return head[:7] == b"Rar!\x1a\x07\x00" or head[:8] == b"Rar!\x1a\x07\x01\x00"
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError):
        return False
    return False


def _checkpoint(cancel_event=None, pause_event=None, pause_cb=None):
    """取消抛 ArchiveCancelled；暂停则阻塞到继续或取消，并在刚进入暂停时通知一次。"""
    if cancel_event is not None and cancel_event.is_set():
        raise ArchiveCancelled()
    if pause_event is None:
        return
    announced = False
    while pause_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            raise ArchiveCancelled()
        if not announced:
            announced = True
            if pause_cb:
                try:
                    pause_cb()
                except Exception:  # noqa
                    pass
        time.sleep(0.05)
    if cancel_event is not None and cancel_event.is_set():
        raise ArchiveCancelled()


def _extract_limits(src_size, args):
    """返回 (总字节上限或None, 说明文本)。args 可覆盖默认值，便于高级用户调整/测试。"""
    max_bytes = getattr(args, "max_extract_bytes", DEFAULT_MAX_EXTRACT_BYTES)
    ratio = getattr(args, "max_extract_ratio", DEFAULT_MAX_EXTRACT_RATIO)
    try:
        max_bytes = int(max_bytes) if max_bytes is not None else DEFAULT_MAX_EXTRACT_BYTES
    except (TypeError, ValueError):
        max_bytes = DEFAULT_MAX_EXTRACT_BYTES
    try:
        ratio = float(ratio) if ratio is not None else DEFAULT_MAX_EXTRACT_RATIO
    except (TypeError, ValueError):
        ratio = DEFAULT_MAX_EXTRACT_RATIO
    limits = []
    abs_cap = max_bytes if max_bytes > 0 else None
    ratio_cap = max(MIN_RATIO_ALLOWANCE, int(max(1, src_size) * ratio)) if ratio > 0 else None
    if abs_cap is not None:
        limits.append(abs_cap)
    if ratio_cap is not None:
        limits.append(ratio_cap)
    return (min(limits) if limits else None), (abs_cap, ratio_cap)


def _too_large(total, limit, declared=False):
    kind = "预计解压大小" if declared else "解压后总大小"
    raise ArchiveError(f"{kind}超过安全上限（已{'统计' if declared else '解压'} {total / 1048576:.1f} MiB，上限 {limit / 1048576:.1f} MiB）")


def _zip_member_parts(name):
    """把 ZIP 条目名转为安全的相对路径段；拒绝绝对路径、盘符、.. 与控制字符。"""
    normalized = name.replace("\\", "/")
    if "\x00" in normalized or any(ord(ch) < 32 for ch in normalized):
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
    if len(parts) > MAX_ARCHIVE_DEPTH:
        raise ArchiveError("压缩包内目录层级过深，已拒绝处理")
    return parts


def _apply_zip_mtime(path, date_time):
    try:
        ts = time.mktime((date_time[0], date_time[1], date_time[2], date_time[3], date_time[4], date_time[5], 0, 0, -1))
        os.utime(path, (ts, ts))
    except (OverflowError, OSError, ValueError, TypeError):
        pass


def _extract_zip(src, root, limit=None, cancel_event=None, pause_event=None, pause_cb=None):
    """安全解压 ZIP 到 root，返回 (文件数, 解压总字节)。先预检声明大小/路径，再分块读写并限额。"""
    root_abs = os.path.abspath(root)
    try:
        zf = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError) as e:
        raise ArchiveError(f"不是有效的 ZIP 压缩包：{e}") from e
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise ArchiveError("压缩包条目数量异常，已拒绝处理")
        # 预检：在任何写盘之前检查所有路径、链接、声明大小
        planned = []
        declared_total = 0
        for info in infos:
            _checkpoint(cancel_event, pause_event, pause_cb)
            parts = _zip_member_parts(info.filename)
            if not parts:
                continue
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ArchiveError("压缩包内包含符号链接，已拒绝处理")
            dst = os.path.join(root_abs, *parts)
            if os.path.commonpath([os.path.normcase(root_abs), os.path.normcase(os.path.abspath(dst))]) != os.path.normcase(root_abs):
                raise ArchiveError("压缩包条目试图逃逸解压目录")
            is_dir = info.is_dir() or info.filename.endswith("/") or info.filename.endswith("\\")
            if not is_dir:
                if info.file_size < 0:
                    raise ArchiveError("ZIP 条目声明了非法大小")
                declared_total += info.file_size
                if limit is not None and declared_total > limit:
                    _too_large(declared_total, limit, declared=True)
            planned.append((info, dst, is_dir))
        files = 0
        total = 0
        for info, dst, is_dir in planned:
            _checkpoint(cancel_event, pause_event, pause_cb)
            if is_dir:
                os.makedirs(dst, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                with zf.open(info, "r") as fin, open(dst, "wb") as fout:
                    while True:
                        _checkpoint(cancel_event, pause_event, pause_cb)
                        chunk = fin.read(_CHUNK)
                        if not chunk:
                            break
                        total += len(chunk)
                        if limit is not None and total > limit:
                            _too_large(total, limit)
                        fout.write(chunk)
            except (ArchiveCancelled, ArchiveError):
                raise
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as e:
                raise ArchiveError(f"解压失败：{e}") from e
            files += 1
            _apply_zip_mtime(dst, info.date_time)
    return files, total


def _is_link_or_reparse(st, path):
    if stat.S_ISLNK(st.st_mode):
        return True
    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    try:
        return os.path.islink(path) or (hasattr(os.path, "isjunction") and os.path.isjunction(path))
    except OSError:
        return False


def _rmtree_force(path):
    """清理临时树；遇到只读/无权限条目时先恢复写权限。"""
    if not path or not os.path.exists(path):
        return
    def _onexc(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except OSError:
            pass
    try:
        shutil.rmtree(path, onexc=_onexc)
    except TypeError:  # Python < 3.12
        shutil.rmtree(path, onerror=lambda func, p, exc: _onexc(func, p, exc))
    except OSError:
        pass


def _validate_extracted(root, limit=None, cancel_event=None, pause_event=None, pause_cb=None):
    """统一的后置安全校验（ZIP 与 7z/RAR 都执行）。

    拒绝越界真实路径、symlink/Windows 重解析点/目录联接、非普通文件；统计实际字节/条目/深度。
    返回 (文件数, 总字节)。
    """
    root_abs = os.path.abspath(root)
    root_real = os.path.realpath(root_abs)
    root_norm = os.path.normcase(root_real)
    files = 0
    total = 0
    for dp, dn, fns in os.walk(root_abs, topdown=True, followlinks=False):
        _checkpoint(cancel_event, pause_event, pause_cb)
        for name in list(dn) + list(fns):
            full = os.path.join(dp, name)
            try:
                st = os.lstat(full)
            except OSError as e:
                raise ArchiveError(f"无法检查解压结果：{e}") from e
            if _is_link_or_reparse(st, full):
                raise ArchiveError("压缩包内含符号链接/重解析点，已拒绝处理")
            real = os.path.realpath(full)
            try:
                inside = os.path.commonpath([root_norm, os.path.normcase(real)]) == root_norm
            except ValueError:
                inside = False
            if not inside:
                raise ArchiveError("压缩包条目解压到了目标目录之外，已拒绝处理")
            rel = os.path.relpath(full, root_abs)
            if len(rel.replace("\\", "/").split("/")) > MAX_ARCHIVE_DEPTH:
                raise ArchiveError("压缩包内目录层级过深，已拒绝处理")
            if name in dn:
                if not stat.S_ISDIR(st.st_mode):
                    raise ArchiveError("解压结果包含非常规目录项")
                continue
            if not stat.S_ISREG(st.st_mode):
                raise ArchiveError("压缩包内含非常规文件（设备/管道等），已拒绝处理")
            files += 1
            if files > MAX_ARCHIVE_ENTRIES:
                raise ArchiveError("压缩包条目数量异常，已拒绝处理")
            total += st.st_size
            if limit is not None and total > limit:
                _too_large(total, limit)
    return files, total


def _tool_message(p):
    text = (p.stderr or b"") + b"\n" + (p.stdout or b"")
    for enc in ("utf-8", "mbcs", "gbk"):
        try:
            s = text.decode(enc, "replace")
        except LookupError:
            continue
        lines = [ln.strip() for ln in s.replace("\r", "\n").split("\n") if ln.strip()]
        lines = [ln for ln in lines if not ln.startswith(("7-Zip ", "Scanning", "Open ", "Errors:", "Warnings:", "System ERROR"))]
        if lines:
            return " | ".join(lines[:3])[:220]
    return f"7-Zip 退出码 {p.returncode}"


def _kill_tool(p):
    try:
        p.kill()
    except OSError:
        pass
    try:
        p.communicate(timeout=5)
    except Exception:  # noqa
        try:
            p.kill()
        except OSError:
            pass


def _run_tool(args, cwd=None, timeout=1800, cancel_event=None, pause_event=None):
    """运行 7-Zip 并轮询：取消立即 kill；暂停也 kill 并返回 paused（调用方恢复后重试该阶段）。"""
    try:
        p = subprocess.Popen(args, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             creationflags=NO_WINDOW)
    except FileNotFoundError as e:
        raise ArchiveError(f"找不到 7-Zip 工具：{os.path.basename(args[0])}") from e
    except OSError as e:
        raise ArchiveError(f"无法启动 7-Zip：{e}") from e
    deadline = time.monotonic() + timeout
    status = "ok"
    try:
        while True:
            if p.poll() is not None:
                break
            if cancel_event is not None and cancel_event.is_set():
                status = "cancelled"
                _kill_tool(p)
                break
            if pause_event is not None and pause_event.is_set():
                status = "paused"
                _kill_tool(p)
                break
            if time.monotonic() > deadline:
                status = "timeout"
                _kill_tool(p)
                break
            time.sleep(0.05)
    finally:
        if p.poll() is None:
            _kill_tool(p)
    try:
        err = p.stderr.read() if p.stderr is not None else b""
    except Exception:  # noqa
        err = b""
    finally:
        try:
            if p.stderr:
                p.stderr.close()
        except Exception:  # noqa
            pass
    if status == "ok" and p.returncode != 0:
        status = "failed"
    return _ToolResult(status, p.returncode, b"", err)


def _extract_with_7zip(src, root, sevenzip, limit=None, cancel_event=None, pause_event=None, pause_cb=None):
    """用完整 7z.exe 解压 7Z 或 RAR/RAR5。暂停会终止当前 7z 并在恢复后重试；取消立即终止。"""
    if not sevenzip or not os.path.isfile(sevenzip):
        raise ArchiveError("缺少 7z.exe / 7z.dll（完整版 7-Zip），无法处理 7Z/RAR 压缩包（请重新运行 scripts/fetch_tools.py 或重新下载完整程序）")
    dll = os.path.join(os.path.dirname(sevenzip), "7z.dll")
    if not os.path.isfile(dll):
        raise ArchiveError("缺少 7z.dll（应位于 7z.exe 同目录），无法处理 7Z/RAR 压缩包")
    args = [sevenzip, "x", "-y", "-p-", "-bso0", "-bsp0", "-sccUTF-8", "-o" + os.path.abspath(root), os.path.abspath(src)]
    while True:
        _checkpoint(cancel_event, pause_event, pause_cb)
        # 每次尝试前清空根目录（暂停/取消中断可能留下半成品）
        if os.path.isdir(root):
            _rmtree_force(root)
        os.makedirs(root, exist_ok=True)
        p = _run_tool(args, cancel_event=cancel_event, pause_event=pause_event)
        if p.status == "cancelled":
            raise ArchiveCancelled()
        if p.status == "paused":
            _rmtree_force(root)
            _checkpoint(cancel_event, pause_event, pause_cb)
            continue
        if p.status == "timeout":
            raise ArchiveError("7-Zip 解压超时")
        if p.status != "ok":
            raise ArchiveError("解压失败：" + _tool_message(p))
        break
    return _validate_extracted(root, limit, cancel_event, pause_event, pause_cb)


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
    return sorted(set(dirs), key=str.casefold), files


def _dos_datetime(ts):
    try:
        t = time.localtime(ts)
        year = max(1980, t.tm_year)
        return (year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec)
    except (OSError, OverflowError, ValueError):
        return (1980, 1, 1, 0, 0, 0)


def _pack_zip(root, tmp_path, src_path=None, cancel_event=None, pause_event=None, pause_cb=None):
    """重新打包 ZIP；分块读写，支持暂停/取消。"""
    dirs, files = _walk_tree(root)
    comment = b""
    if src_path and os.path.splitext(src_path)[1].lower() == ".zip":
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
                _checkpoint(cancel_event, pause_event, pause_cb)
                zi = zipfile.ZipInfo(rel + "/", date_time=_dos_datetime(time.time()))
                zi.external_attr = (0o40755 << 16) | 0x10
                zf.writestr(zi, b"")
            for full, rel in files:
                _checkpoint(cancel_event, pause_event, pause_cb)
                try:
                    st = os.stat(full)
                except OSError as e:
                    raise ArchiveError(f"重新打包时无法读取：{e}") from e
                zi = zipfile.ZipInfo(rel, date_time=_dos_datetime(st.st_mtime))
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = ((st.st_mode & 0xFFFF) << 16) or (0o100644 << 16)
                zi.file_size = st.st_size
                with open(full, "rb") as fin, zf.open(zi, "w", force_zip64=st.st_size >= zipfile.ZIP64_LIMIT) as fout:
                    while True:
                        _checkpoint(cancel_event, pause_event, pause_cb)
                        chunk = fin.read(_CHUNK)
                        if not chunk:
                            break
                        fout.write(chunk)
    except (ArchiveCancelled, ArchiveError):
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as e:
        raise ArchiveError(f"重新打包 ZIP 失败：{e}") from e
    _checkpoint(cancel_event, pause_event, pause_cb)
    _validate_zip(tmp_path, cancel_event, pause_event, pause_cb)


def _validate_zip(path, cancel_event=None, pause_event=None, pause_cb=None):
    """重新打开新 ZIP，逐条目流式读取并校验 CRC；检查点允许取消/暂停大包校验。"""
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                _checkpoint(cancel_event, pause_event, pause_cb)
                if info.is_dir():
                    continue
                with zf.open(info, "r") as fin:
                    while True:
                        _checkpoint(cancel_event, pause_event, pause_cb)
                        if not fin.read(_CHUNK):
                            break
    except ArchiveCancelled:
        raise
    except ArchiveError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as e:
        raise ArchiveError(f"新压缩包校验失败：{e}") from e


def _pack_7z(root, tmp_path, sevenzip, workers, cancel_event=None, pause_event=None, pause_cb=None):
    if not sevenzip or not os.path.isfile(sevenzip):
        raise ArchiveError("缺少 7z.exe，无法处理 7Z 压缩包")
    if not os.path.isdir(root) or not os.listdir(root):
        raise ArchiveError("压缩包内没有可重新打包的内容")
    threads = max(1, min(16, int(workers or 1)))
    args = [sevenzip, "a", "-t7z", f"-mx={SEVENZIP_LEVEL}", f"-mmt={threads}", "-y", "-bso0", "-bsp0", "-sccUTF-8",
            os.path.abspath(tmp_path), "*"]
    while True:
        _checkpoint(cancel_event, pause_event, pause_cb)
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        p = _run_tool(args, cwd=root, cancel_event=cancel_event, pause_event=pause_event)
        if p.status == "cancelled":
            _cleanup_file(tmp_path)
            raise ArchiveCancelled()
        if p.status == "paused":
            _cleanup_file(tmp_path)
            _checkpoint(cancel_event, pause_event, pause_cb)
            continue
        if p.status == "timeout":
            raise ArchiveError("7-Zip 重新打包超时")
        if p.status != "ok" or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) == 0:
            raise ArchiveError("重新打包 7Z 失败：" + _tool_message(p))
        break
    # 完整性测试：解压全部数据并校验 CRC；测试中被暂停则恢复后重新测试
    while True:
        _checkpoint(cancel_event, pause_event, pause_cb)
        p = _run_tool([sevenzip, "t", "-y", "-p-", "-bso0", "-bsp0", os.path.abspath(tmp_path)],
                      cancel_event=cancel_event, pause_event=pause_event)
        if p.status == "cancelled":
            raise ArchiveCancelled()
        if p.status == "paused":
            _checkpoint(cancel_event, pause_event, pause_cb)
            continue
        if p.status != "ok":
            raise ArchiveError("新 7Z 压缩包校验失败：" + _tool_message(p))
        break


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
    """把原压缩包原子地复制到一个尚不存在的输出路径（绝不覆盖已有文件/目录），返回 (实际路径, 字节数)。"""
    if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dst)):
        return dst, os.path.getsize(src)
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    stem, ext = os.path.splitext(dst)
    k = 1
    while True:
        actual = dst if k == 1 else f"{stem} ({k}){ext}"
        k += 1
        if os.path.lexists(actual):
            continue
        tmp = actual + f".part.{os.getpid()}.{threading.get_ident()}"
        try:
            _remove_path_file(tmp)
            shutil.copy2(src, tmp)
            # Windows 上 os.rename 目标已存在时会原子失败，不会覆盖
            os.rename(tmp, actual)
            return actual, os.path.getsize(actual)
        except FileExistsError:
            _remove_path_file(tmp)
            continue
        finally:
            _remove_path_file(tmp)


def _publish_new_file(tmp, dst):
    """把新打包的临时文件原子发布到不存在的名字；若目标已被别的进程创建则追加 (2)、(3)…。"""
    stem, ext = os.path.splitext(dst)
    k = 1
    while True:
        actual = dst if k == 1 else f"{stem} ({k}){ext}"
        k += 1
        if os.path.lexists(actual):
            continue
        try:
            os.rename(tmp, actual)
            return actual
        except FileExistsError:
            continue
        except OSError as e:
            if os.path.lexists(actual):
                continue
            raise ArchiveError(f"写入输出压缩包失败：{e}") from e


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


def _remove_path_file(path):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    try:
        os.remove(path)
    except OSError:
        pass


def _fallback_copy_path(src, dst, ext):
    """RAR→ZIP 过程中失败时，原包必须保留 .rar 扩展名，不能把 RAR 字节伪装成 .zip。"""
    if ext == ".rar" and os.path.splitext(dst)[1].lower() != ".rar":
        return os.path.splitext(dst)[0] + ".rar"
    return dst


def process_archive(idx, src, dst, args, sevenzip=None, cancel_event=None, progress_cb=None, workers=1,
                    pause_event=None, pause_cb=None):
    """处理单个压缩包，返回结果 dict（不向上抛异常）。

    传入 pause_event（threading.Event，set 表示暂停）可在解压后、每张图片之间、重新打包前
    协作式暂停；正在编码的单张图片会先完成，已写出的临时结果保留，继续后接着处理。
    包内图片使用 workers 个工作线程并行编码（结果按完成顺序回报进度）。
    RAR/RAR5 输入始终产出真正的新 ZIP（即使 ZIP 比 RAR 大或没有图片缩小）。

    status:
      archive-ok        成功产出新压缩包（ZIP/7Z 同格式通常要求比原包小；RAR→ZIP 总是产出）
      archive-unchanged 无可收益压缩或重打包未变小，已将原压缩包原样复制到 dst（仅同格式）
      archive-cancelled 用户取消，不写输出
      error             损坏/加密/不安全/缺少工具等；同格式时已将原包原样复制到 dst，RAR 则原样复制到同目录的 .rar 回退名
    """
    t0 = time.perf_counter()
    src = os.path.abspath(src)
    dst = os.path.abspath(dst)
    ext = os.path.splitext(src)[1].lower()
    out_ext = archive_output_ext(ext)
    rec = {
        "idx": idx, "archive": True, "src": src, "dst": dst, "ext": ext,
        "output_ext": out_ext or "", "src_bytes": 0, "out_bytes": 0,
        "status": "", "err": "", "mode": "", "ms": 0, "files_total": 0, "images_total": 0, "images_ok": 0,
        "images_kept": 0, "modes": {}, "errors": [], "rebuilt": False,
    }

    def emit(stage, done=0, total=0, current="", ok=0):
        if progress_cb:
            try:
                progress_cb({"stage": stage, "done": done, "total": total, "current": current, "ok": ok})
            except Exception:  # noqa
                pass

    def checkpoint():
        _checkpoint(cancel_event, pause_event, pause_cb)

    work_root = None
    try:
        rec["src_bytes"] = os.path.getsize(src)
        same_path = os.path.normcase(src) == os.path.normcase(dst)
        if out_ext is None:
            raise ArchiveError("不支持的压缩包格式：" + ext)
        limit, _caps = _extract_limits(rec["src_bytes"], args)
        checkpoint()
        emit("extract")
        work_root = _make_work_root()
        extract_dir = os.path.join(work_root, "extract")
        stage_dir = os.path.join(work_root, "stage")
        os.makedirs(extract_dir)
        os.makedirs(stage_dir)
        if ext == ".zip":
            _extract_zip(src, extract_dir, limit, cancel_event, pause_event, pause_cb)
            # 统一后置校验：真实路径/链接/实际字节/层级（EXDEV 等也会在此被捕获）
            files_n, _total = _validate_extracted(extract_dir, limit, cancel_event, pause_event, pause_cb)
        else:
            files_n, _total = _extract_with_7zip(src, extract_dir, sevenzip, limit, cancel_event, pause_event, pause_cb)
        rec["files_total"] = files_n
        checkpoint()

        # ---------- 盘点：所有原目录、原文件都占位；预分配每张图唯一的 .webp 输出名 ----------
        dirs, all_files = _walk_tree(extract_dir)
        used = set()
        for rel_dir in dirs:
            used.add(os.path.normcase(os.path.normpath(rel_dir)))
        images = []
        for full, rel in all_files:
            used.add(os.path.normcase(os.path.normpath(rel)))
            if os.path.splitext(full)[1].lower() in core.SRC_EXTS:
                images.append((full, rel))
        rec["images_total"] = len(images)
        rec["images_kept"] = len(images)
        jobs = []
        for n, (full, rel) in enumerate(images, 1):
            out_rel = _unique_rel(os.path.join(os.path.dirname(rel), os.path.splitext(os.path.basename(rel))[0] + ".webp"), used)
            stage_path = os.path.join(stage_dir, f"{n:05d}.webp")
            jobs.append({"n": n, "full": full, "rel": rel, "out_rel": out_rel, "stage": stage_path})
        total_img = len(jobs)
        emit("compress", 0, total_img, "正在准备")
        ok_n = 0
        completed_n = 0
        worker_count = max(1, int(workers or 1))

        if jobs:
            with cf.ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="webp-archive") as ex:
                it = iter(jobs)
                pending = {}
                exhausted = [False]

                def submit_more():
                    while len(pending) < worker_count and not (cancel_event and cancel_event.is_set()) and not (pause_event and pause_event.is_set()):
                        try:
                            job = next(it)
                        except StopIteration:
                            exhausted[0] = True
                            return
                        fut = ex.submit(core.convert_one, (idx, job["full"], job["stage"], args))
                        pending[fut] = job

                while True:
                    submit_more()
                    while pending:
                        done_set, _ = cf.wait(list(pending.keys()), return_when=cf.FIRST_COMPLETED)
                        for fut in done_set:
                            job = pending.pop(fut)
                            full, rel, stage_path, out_rel = job["full"], job["rel"], job["stage"], job["out_rel"]
                            try:
                                one = fut.result()
                            except Exception as e:  # noqa
                                one = {"status": "error", "err": str(e)[:160]}
                            if cancel_event is not None and cancel_event.is_set():
                                core.terminate_active()
                                raise ArchiveCancelled()
                            if one.get("status") != "ok":
                                if one.get("status") == "error":
                                    rec["errors"].append({"src": rel, "err": one.get("err") or "压缩失败"})
                                _remove_path_file(stage_path)
                            else:
                                final_path = os.path.join(extract_dir, out_rel)
                                replaced = False
                                try:
                                    os.makedirs(os.path.dirname(final_path), exist_ok=True)
                                    os.replace(stage_path, final_path)
                                    replaced = True
                                except OSError as e:
                                    rec["errors"].append({"src": rel, "err": f"写入失败：{e}"})
                                    _remove_path_file(stage_path)
                                if replaced:
                                    # 保留源图片的修改时间，归档内时间信息更贴近原始压缩包
                                    try:
                                        st_orig = os.stat(full)
                                        os.utime(final_path, (st_orig.st_atime, st_orig.st_mtime))
                                    except OSError:
                                        pass
                                    # 只有新文件就位后才移除原图片；失败则回滚新文件、保留原图
                                    try:
                                        os.remove(full)
                                        ok_n += 1
                                        rec["modes"][one.get("mode", "")] = rec["modes"].get(one.get("mode", ""), 0) + 1
                                    except OSError as e:
                                        _remove_path_file(final_path)
                                        rec["errors"].append({"src": rel, "err": f"替换原图失败：{e}"})
                            completed_n += 1
                            emit("compress", completed_n, total_img, os.path.basename(full), ok_n)
                        if cancel_event is not None and cancel_event.is_set():
                            core.terminate_active()
                            raise ArchiveCancelled()
                        if not (pause_event and pause_event.is_set()):
                            submit_more()
                    if cancel_event is not None and cancel_event.is_set():
                        core.terminate_active()
                        raise ArchiveCancelled()
                    if exhausted[0]:
                        checkpoint()
                        break
                    # pending 清空但还有未提交任务，只可能是暂停；恢复后外层循环继续提交剩余任务
                    checkpoint()
        rec["images_ok"] = ok_n
        rec["images_kept"] = total_img - ok_n
        checkpoint()
        # 同格式且没有收益时直接回退原包；RAR→ZIP 是格式转换，即使没缩小也必须产出真正 ZIP
        if ok_n == 0 and ext != ".rar":
            rec["status"] = "archive-unchanged"
            rec["mode"] = "archive(kept: no smaller images)"
            rec["dst"], rec["out_bytes"] = _copy_original(src, dst)
            return rec

        # ---------- 重新打包到临时文件（与最终输出版本同一磁盘，便于原子替换） ----------
        emit("pack", 0, 1, "正在重新打包")
        dst_dir = os.path.dirname(dst) or "."
        os.makedirs(dst_dir, exist_ok=True)
        tmp_out = os.path.join(dst_dir, f".{os.path.basename(dst)}.{os.getpid()}.{threading.get_ident()}.archive.tmp{out_ext}")
        try:
            if os.path.exists(tmp_out):
                _remove_path_file(tmp_out)
            if out_ext == ".zip":
                _pack_zip(extract_dir, tmp_out, src if ext == ".zip" else None, cancel_event, pause_event, pause_cb)
            else:
                _pack_7z(extract_dir, tmp_out, sevenzip, workers, cancel_event, pause_event, pause_cb)
            new_size = os.path.getsize(tmp_out)
            checkpoint()
            if ext == ".rar":
                # RAR→ZIP：只接受有效 ZIP；大小不做“必须更小”限制
                if same_path:
                    raise ArchiveError("RAR→ZIP 输出路径不能与源压缩包相同")
                rec["dst"] = _publish_new_file(tmp_out, dst)
                rec["status"] = "archive-ok"
                rec["out_bytes"] = new_size
                rec["mode"] = "rar-to-zip" + (f"(imgs:{ok_n}/{total_img})" if ok_n != total_img else "")
                rec["rebuilt"] = True
            elif new_size < rec["src_bytes"] and not same_path:
                rec["dst"] = _publish_new_file(tmp_out, dst)
                rec["status"] = "archive-ok"
                rec["out_bytes"] = new_size
                rec["mode"] = f"archive-{out_ext[1:]}-repacked"
                rec["rebuilt"] = True
            else:
                # 重打包没变小（或输出位置与源相同）：保留原压缩包，不经任何改写
                _remove_path_file(tmp_out)
                rec["status"] = "archive-unchanged"
                rec["mode"] = "archive(kept: no archive savings)"
                rec["dst"], rec["out_bytes"] = _copy_original(src, dst)
        finally:
            _remove_path_file(tmp_out)
        return rec
    except ArchiveCancelled:
        try:
            core.terminate_active()
        except Exception:  # noqa
            pass
        rec["status"] = "archive-cancelled"
        rec["err"] = "用户取消"
        return rec
    except ArchiveError as e:
        rec["status"] = "error"
        rec["err"] = str(e)[:240]
        if rec["src_bytes"]:
            try:
                fallback = _fallback_copy_path(src, dst, ext)
                rec["dst"], rec["out_bytes"] = _copy_original(src, fallback)
                rec["mode"] = "archive(original copy)"
            except OSError as ce:
                rec["out_bytes"] = 0
                rec["err"] = f"{rec['err']}；保留原压缩包失败：{ce}"[:240]
        return rec
    except Exception as e:  # noqa
        rec["status"] = "error"
        rec["err"] = f"{type(e).__name__}: {e}"[:240]
        if rec["src_bytes"] and not rec["out_bytes"]:
            try:
                fallback = _fallback_copy_path(src, dst, ext)
                rec["dst"], rec["out_bytes"] = _copy_original(src, fallback)
                rec["mode"] = "archive(original copy)"
            except OSError:
                pass
        return rec
    finally:
        rec["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if work_root:
            _rmtree_force(work_root)


def _cleanup_file(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
