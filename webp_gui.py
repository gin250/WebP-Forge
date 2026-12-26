# -*- coding: utf-8 -*-
"""WebP 批量压缩工具（GUI） v1.10.0

功能：添加文件夹（系统原生对话框，可多选）/ 添加文件（可多选）→ 选择输出文件夹 → 开始压缩（无预览）。
固定压缩规则（与 convert_to_webp.py 默认值一致）：
  JPG/JPEG/TIFF : cwebp -q 82 -m 6 -sharp_yuv -metadata none
  PNG           : cwebp -q 85 -m 6 -sharp_yuv -metadata none；若输出 > 原图 30% 再用 near-lossless 60 取较小者
  GIF           : gif2webp 无损 -min_size -m 4（保留时长与循环）
  BMP           : Pillow 解码为临时 PNG 后走 PNG 流程（q85）
  非支持格式（含已有 .webp 与其他任意文件）：不压缩，原样复制一份到输出目录（保持镜像结构）。
  输出不比原文件小则自动跳过压缩，并把原文件原样复制到输出目录（保留原文件名/扩展名）；
  原文件永不修改/删除。这样输出目录可直接替代源目录（压缩完成后可安全删除源目录）。
  断点续传/进度保存：同一输出目录再次开始时会校验源/输出的 SHA-256、大小、高精度修改时间、
            压缩参数与程序版本，全部匹配才跳过；并自动清理上次中断遗留的隐藏临时文件。
            会话与进度自动保存到 %LOCALAPPDATA%\\WebPForge\\session.json，重开程序自动恢复
            上次的来源列表、输出目录、并行数与进度统计。续传核对采用并行 stat：压缩输出（.webp）
            或“未变小而原样复制的原图”存在且完整时跳过，并在界面显示核对进度。
  v1.6.1: 磁盘未连接/路径失效时给出明确提示；自动恢复会话时保留暂不可访问的来源条目，
          避免外接盘临时离线导致已保存的任务配置被清空。
  v1.6.2: 压缩后没变小的图片不再丢弃——原图原样复制到输出目录（同名同扩展名），
          输出目录成为源目录的完整替代，可放心删除源目录。
  v1.7.0: 在 v1.6.2 基础上合并本仓库的扩展：
          ① 「包括子文件夹」「保留目录结构」选项；
          ② 支持从资源管理器拖入文件/文件夹（TkDND 原生 OLE2 拖放）；
          ③ 可选「自动解压压缩包并重新打包」：ZIP/7Z 解压 → 压缩包内图片 → 重新打包。
          上游的会话/进度自动保存、并行续传核对、离线来源保留、未变小原图回退复制全部保留。
  v1.8.0: 新增独立的「总进度」条（包含续传已完成项与压缩包内阶段进度）、当前阶段进度条；
          新增独立的「暂停/继续」「取消压缩」按钮。暂停为协作式：不派发新任务，等待在途
          文件/图片安全收尾后停住，已完成结果全部保留，可随时继续或取消；取消后在下次开始
          时按既有断点续传机制继续。
  v1.9.0: 修复代码审查问题（输出根重叠保护、压缩包续传结果分类、7-Zip 26.06 哈希校验、
          解压路径/体量防护、压缩包操作可取消/暂停、包内并行压缩、离线来源保留、目录占位、
          RAR 转 ZIP 统计与文档/许可）；新增 RAR/RAR5 自动解压→压缩图片→重新打包为 ZIP。
  v1.10.0: ① 任务规划同时检查磁盘已有文件；已有输出（WebP、原图回退、普通复制、归档）不再
            静默覆盖，自动追加 (2)、(3)…；仅会话中持有且校验通过的自有输出可复用。
          ② 续传记录源/输出的大小、高精度 mtime 与 SHA-256，以及完整压缩参数/程序版本；
            校验通过才跳过，任何不匹配都重新处理（旧输出保留，新结果自动改名）。
性能策略：并行进程数可在界面调整（1..CPU 逻辑线程，默认 CPU线程-2，上限 16）；
        所有编码子进程以“低于正常”优先级运行（BELOW_NORMAL_PRIORITY_CLASS），
        空闲时可吃满 CPU，有前台程序时自动让路，不会把整机拖死。
"""
import concurrent.futures as cf
import hashlib
import json
import os
import queue
import re
import stat
import shutil
import sys
import threading
import time
from types import SimpleNamespace

import customtkinter as ctk
from tkinter import filedialog, messagebox

APP_DIR = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import ctypes

import convert_to_webp as core  # noqa: E402
import archive_pipeline as archives  # noqa: E402

try:
    from win_folder_dialog import pick_folders_native
except Exception:  # noqa
    pick_folders_native = None

try:
    from win_drag_drop import DropFilesHook
except Exception:  # noqa
    DropFilesHook = None

# 首选 TkDND（原生 Windows OLE2 IDropTarget）：CustomTkinter 的界面由大量子窗口组成，
# 传统 DragAcceptFiles 只挂在 Tk 根窗口时，真实拖到子控件上可能收不到 WM_DROPFILES。
try:
    from tkinterdnd2 import TkinterDnD, DND_FILES, COPY as _DND_COPY
except Exception:  # noqa
    TkinterDnD = None
    DND_FILES = None
    _DND_COPY = "copy"
_DND_MIXIN = TkinterDnD.DnDWrapper if TkinterDnD is not None else object

# ---------- 主题（Windows 11 Fluent 浅色） ----------
BG = "#F3F3F3"
CARD = "#FFFFFF"
ACCENT = "#0067C0"
ACCENT_HOVER = "#005AAB"
TEXT = "#1A1A1A"
SUB = "#6B6B6B"
LINE = "#E5E5E5"
SOFT = "#F7F9FB"
WARN = "#C2571A"
FONT_FAMILY = "Microsoft YaHei UI"
FIXED_RULE_TEXT = "JPG q82 · PNG q85(+近无损兜底) · GIF 无损 · BMP q85 · 其他格式原样复制"
CPU_THREADS = os.cpu_count() or 4
DEFAULT_WORKERS = max(1, min(16, CPU_THREADS - 2))
MAX_WORKERS = max(1, CPU_THREADS)
APP_VERSION = "1.10.0"
FILE_STATE_VERSION = 1   # 会话里单文件压缩/复制续传记录的格式版本


def find_tool(name):
    dirs = [os.path.join(RES_DIR, "tools"), os.path.join(APP_DIR, "tools"), os.path.join(APP_DIR, "work", "bin")]
    return core.find_exe(None, name, dirs)


def human_size(n):
    if n >= 1073741824:
        return f"{n / 1073741824:.2f} GB"
    if n >= 1048576:
        return f"{n / 1048576:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{int(n)} B"


def fmt_secs(s):
    s = int(max(0, s))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}分{s % 60}秒"
    return f"{s // 3600}时{(s % 3600) // 60}分"


class OutputLayoutError(ValueError):
    """输出目录布局会写回/覆盖源文件夹时抛出。"""


def planned_folder_outputs(dest, sources, preserve_tree=True):
    """返回 [(源文件夹绝对路径, 实际输出根绝对路径)]；命名去重规则与 build_tasks 完全一致。"""
    result = []
    used_dirs = set()
    dest_abs = os.path.abspath(dest)
    for s in sources:
        if s.get("kind") != "folder":
            continue
        root = os.path.abspath(s["path"])
        if not preserve_tree:
            result.append((root, dest_abs))
            continue
        base = os.path.basename(root.rstrip("\\/")) or "root"
        name = base
        k = 2
        while os.path.normcase(name) in used_dirs:
            name = f"{base} ({k})"
            k += 1
        used_dirs.add(os.path.normcase(name))
        result.append((root, os.path.abspath(os.path.join(dest_abs, name))))
    return result


def check_output_overlap(dest, sources, preserve_tree=True):
    """保护原文件：任何文件夹源的输出根不得等于/位于/包含任一文件夹源。

    同时覆盖平铺模式（输出根=dest）与保留目录结构（输出根=dest/<源文件夹名> 或去重后的名称），
    例如 source=D:\\pics、dest=D:\\ 时输出根正好等于源目录，会在写文件前直接拒绝。
    """
    pairs = planned_folder_outputs(dest, sources, preserve_tree)
    for src_root, out_root in pairs:
        p = os.path.normcase(os.path.normpath(out_root))
        for other_root, _unused in pairs:
            f = os.path.normcase(os.path.normpath(other_root))
            try:
                common = os.path.commonpath([p, f])
            except ValueError:
                continue  # 不同盘符不可能重叠
            if common == p or common == f:
                action = "平铺输出目录" if not preserve_tree else "按原目录结构生成的输出根"
                raise OutputLayoutError(
                    f"{action}与源文件夹重叠，为保护原文件已拒绝：\n"
                    f"输出根：{out_root}\n源文件夹：{other_root}\n\n"
                    "请把输出目录选在源文件夹之外；保留目录结构时，输出目录的父级也不能是源文件夹所在目录。")
    return pairs


_TEMP_RE = re.compile(
    r"^(?:\..+\.\d+\.\d+\.(?:lossy\.tmp|nl\.tmp|gif\.tmp|bmp\.tmp)\.(?:webp|avif)"
    r"|\..+\.\d+\.\d+\.src\.png"
    r"|\..+\.\d+\.\d+\.archive\.tmp(?:zip|7z)"
    r"|.+\.part\.\d+\.\d+)$"
)


def cleanup_stale_temps(dirs):
    """删除上次异常中断遗留的隐藏临时文件（只匹配本工具生成的文件名模式）。"""
    removed = 0
    for d in dirs:
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_file() and _TEMP_RE.match(e.name):
                            os.remove(e.path)
                            removed += 1
                    except OSError:
                        pass
        except OSError:
            pass
    return removed


STATE_VERSION = 1


def _state_dir():
    d = os.environ.get("WEBPFORGE_STATE_DIR")
    if not d:
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        d = os.path.join(base, "WebPForge")
    return d


def state_path():
    return os.path.join(_state_dir(), "session.json")


def load_state():
    try:
        with open(state_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(data):
    try:
        d = _state_dir()
        os.makedirs(d, exist_ok=True)
        path = state_path()
        tmp = path + f".{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception:
        pass


def norm_key(path):
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(path)))
    except Exception:
        return os.path.normcase(path)


def job_identity(dest, sources):
    dest_str = (dest or "").strip().strip('"')
    dest_norm = norm_key(dest_str) if dest_str else ""
    paths = [norm_key(s["path"]) for s in sources]
    return dest_norm, paths


def file_sha256(path):
    """流式计算文件 SHA-256（续传内容校验用）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _tool_fingerprint(path):
    """编码器身份：大小 + SHA-256，不依赖临时解包路径或 mtime。"""
    if not path:
        return None
    try:
        return {"name": os.path.basename(path).lower(), "size": os.path.getsize(path), "sha256": file_sha256(path)}
    except OSError:
        return {"name": os.path.basename(str(path)).lower(), "missing": True}


def conversion_signature(args):
    """影响转换结果的全部参数 + 程序版本 + 编码器指纹；任一项变化都不得复用旧输出。"""
    return {
        "app_version": APP_VERSION, "kind": "compress",
        "jpg_quality": int(getattr(args, "jpg_quality", 82)), "png_quality": int(getattr(args, "png_quality", 85)),
        "effort": int(getattr(args, "effort", 6)), "no_sharp_yuv": bool(getattr(args, "no_sharp_yuv", False)),
        "nl_level": int(getattr(args, "nl_level", 60)), "nl_ratio": float(getattr(args, "nl_ratio", 0.30)),
        "gif_mode": str(getattr(args, "gif_mode", "lossless")), "gif_quality": int(getattr(args, "gif_quality", 82)),
        "avif_quality": int(getattr(args, "avif_quality", 60)), "keep_icc": bool(getattr(args, "keep_icc", False)),
        "keep_larger": bool(getattr(args, "keep_larger", False)),
        "cwebp": _tool_fingerprint(getattr(args, "cwebp", None)),
        "gif2webp": _tool_fingerprint(getattr(args, "gif2webp", None)),
        "preserve_structure": bool(getattr(args, "preserve_structure", True)),
        "include_subfolders": bool(getattr(args, "include_subfolders", True)),
    }


def copy_signature(args):
    return {
        "app_version": APP_VERSION, "kind": "copy",
        "preserve_structure": bool(getattr(args, "preserve_structure", True)),
        "include_subfolders": bool(getattr(args, "include_subfolders", True)),
    }


def validate_file_records(records, args, progress_cb=None, threads=None):
    """校验会话中单文件（压缩/原图回退/原样复制）的续传记录，返回仍然有效的 {source_key: record}。

    必须同时匹配：记录版本、程序版本与完整转换参数、源/输出均为普通文件、大小与 mtime_ns、
    源/输出 SHA-256；webp 输出还须通过 WebP 头校验。任何异常/缺失/不匹配都视为未完成。
    """
    if not isinstance(records, dict) or not records:
        return {}
    if threads is None:
        threads = min(16, max(1, os.cpu_count() or 4))
    sigs = {"compress": conversion_signature(args), "copy": copy_signature(args)}
    items = list(records.items())
    total = len(items)
    valid = {}
    checked = [0]
    last_cb = [0.0]

    def tick(n=1):
        checked[0] += n
        if progress_cb:
            now = time.time()
            if checked[0] >= total or now - last_cb[0] >= 0.25:
                last_cb[0] = now
                try:
                    progress_cb(checked[0], total)
                except Exception:  # noqa
                    pass

    def check(item):
        key, rec = item
        try:
            if not isinstance(rec, dict) or rec.get("schema") != FILE_STATE_VERSION:
                return None
            kind = rec.get("kind")
            if kind in ("webp", "orig"):
                expected = sigs["compress"]
            elif kind == "copy":
                expected = sigs["copy"]
            else:
                return None
            if rec.get("signature") != expected:
                return None
            src, out = rec.get("src"), rec.get("out_path")
            if not src or not out or norm_key(src) != key or norm_key(out) == norm_key(src) and kind == "webp":
                return None
            ss, so = os.stat(src), os.stat(out)
            if not stat.S_ISREG(ss.st_mode) or not stat.S_ISREG(so.st_mode):
                return None
            if (rec.get("src_size") != ss.st_size or rec.get("src_mtime_ns") != ss.st_mtime_ns
                    or rec.get("out_size") != so.st_size or rec.get("out_mtime_ns") != so.st_mtime_ns):
                return None
            src_hash, out_hash = file_sha256(src), file_sha256(out)
            if rec.get("src_sha256") != src_hash or rec.get("out_sha256") != out_hash:
                return None
            if kind in ("orig", "copy") and out_hash != src_hash:
                return None
            if kind == "webp" and not core.is_webp_file(out):
                return None
            return key, rec
        except (OSError, ValueError, TypeError):
            return None

    if total <= 4 or threads <= 1:
        for item in items:
            res = check(item)
            if res:
                valid[res[0]] = res[1]
            tick()
    else:
        with cf.ThreadPoolExecutor(max_workers=min(threads, total)) as ex:
            futs = [ex.submit(check, item) for item in items]
            for fut in cf.as_completed(futs):
                try:
                    res = fut.result()
                except Exception:  # noqa
                    res = None
                if res:
                    valid[res[0]] = res[1]
                tick()
    return valid


def copy_one(task):
    """原样复制一个文件到输出目录（写临时文件后原子改名）。"""
    (idx, src, dst) = task
    t0 = time.perf_counter()
    rec = {"idx": idx, "src": src, "dst": dst, "src_bytes": 0, "out_bytes": 0, "status": "", "err": "", "ms": 0}
    tmp = None
    try:
        rec["src_bytes"] = os.path.getsize(src)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dst)):
            rec["status"] = "copied"
            rec["out_bytes"] = rec["src_bytes"]
            rec["mode"] = "copy(same)"
            return rec
        if os.path.lexists(dst):
            raise FileExistsError(f"destination already exists: {dst}")
        tmp = dst + f".part.{os.getpid()}.{threading.get_ident()}"
        shutil.copy2(src, tmp)
        # os.rename 在 Windows 上目标已存在会失败，绝不静默覆盖既有输出
        os.rename(tmp, dst)
        rec["status"] = "copied"
        rec["out_bytes"] = os.path.getsize(dst)
        rec["mode"] = "copy"
    except Exception as e:  # noqa
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:  # noqa
            pass
        rec["status"] = "error"
        rec["err"] = f"copy failed: {e}"[:160]
    rec["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return rec


class App(ctk.CTk, _DND_MIXIN):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("light")
        self.title("WebP 批量压缩工具")
        # 明确放在屏幕左上角附近：高 DPI（如 150% 缩放）下默认居中可能把底部日志区推到屏幕外
        self.geometry("1240x900+16+16")
        self.minsize(1080, 820)
        self.configure(fg_color=BG)
        ico = os.path.join(RES_DIR, "app_icon.ico")
        if os.path.isfile(ico):
            try:
                self.iconbitmap(ico)
            except Exception:  # noqa
                pass

        # 运行状态
        self.sources = []            # [{path, kind, n_files, copy_files, bytes}]
        self._source_keys = set()
        self.running = False
        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()   # set 表示用户请求暂停
        self._paused_confirmed = False
        self._total_done = 0.0
        self._total_all = 0
        self._last_ui = 0.0
        self.output_dir = ""
        self._last_dir = os.path.expanduser("~")
        self._state_lock = threading.Lock()
        self._ui_ready = False
        saved = load_state()
        self._job = saved.get("job") if isinstance(saved.get("job"), dict) else {}
        self._last_run = saved.get("last_run") if isinstance(saved.get("last_run"), dict) else None
        init_workers = DEFAULT_WORKERS
        try:
            init_workers = max(1, min(MAX_WORKERS, int(saved.get("workers", DEFAULT_WORKERS))))
        except Exception:  # noqa
            pass
        self.workers = init_workers
        self.workers_var = ctk.StringVar(value=str(init_workers))
        self.lock_label_var = ctk.StringVar(value="")
        self.include_subfolders_var = ctk.BooleanVar(value=True)
        self.preserve_tree_var = ctk.BooleanVar(value=True)
        self.archive_mode_var = ctk.BooleanVar(value=False)
        self._options_hint_var = ctk.StringVar(value="")
        self._drop_queue = queue.SimpleQueue()
        self._drop_hook = None
        self._drag_backend = None
        self._run_sources = []
        self._run_options = {}
        self._run_dest = ""
        self._run_workers = init_workers
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._restore_session(saved)
        self._ui_ready = True
        self._refresh_options_hint()
        self._setup_drag_drop()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        f_title = ctk.CTkFont(family=FONT_FAMILY, size=24, weight="bold")
        f_body = ctk.CTkFont(family=FONT_FAMILY, size=14)
        f_body_b = ctk.CTkFont(family=FONT_FAMILY, size=15, weight="bold")
        f_small = ctk.CTkFont(family=FONT_FAMILY, size=12)
        f_small13 = ctk.CTkFont(family=FONT_FAMILY, size=13)
        f_btn = ctk.CTkFont(family=FONT_FAMILY, size=13)
        f_primary = ctk.CTkFont(family=FONT_FAMILY, size=15, weight="bold")
        f_mono = ctk.CTkFont(family="Consolas", size=13)

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # 顶部标题栏
        top = ctk.CTkFrame(self, height=56, fg_color=BG, corner_radius=0)
        top.grid(row=0, column=0, sticky="ew", padx=32, pady=(20, 12))
        top.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(top, text="WebP 批量压缩工具", font=f_title, text_color=TEXT).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(top, text=FIXED_RULE_TEXT, font=f_small, text_color=SUB).grid(row=1, column=0, sticky="w", pady=(6, 0))
        ctk.CTkLabel(top, textvariable=self.lock_label_var, font=f_small13, text_color=SUB).grid(row=0, column=1, rowspan=2, sticky="e")

        body = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        body.grid(row=1, column=0, sticky="nsew", padx=32, pady=(0, 20))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)
        body.grid_rowconfigure(1, weight=0)
        body.grid_rowconfigure(2, weight=1)

        # ---------- 卡片 1：添加文件（标题与按钮同一行，列表占满剩余高度） ----------
        card1 = ctk.CTkFrame(body, fg_color=CARD, corner_radius=12, border_width=1, border_color=LINE)
        card1.grid(row=0, column=0, sticky="nsew")
        card1.grid_columnconfigure(0, weight=1)
        card1.grid_rowconfigure(1, weight=1)

        hrow = ctk.CTkFrame(card1, fg_color="transparent")
        hrow.grid(row=0, column=0, sticky="ew", padx=24, pady=(16, 10))
        hrow.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(hrow, text="① 添加文件或文件夹（可多选，支持拖入）", font=f_body_b, text_color=TEXT).grid(row=0, column=0, sticky="w")
        self.lbl_summary = ctk.CTkLabel(hrow, text="", font=f_small13, text_color=SUB, anchor="e")
        self.lbl_summary.grid(row=0, column=1, sticky="e", padx=(12, 16))
        self.btn_add_dir = ctk.CTkButton(hrow, text="添加文件夹", width=122, height=36, corner_radius=8, font=f_btn,
                                         fg_color=SOFT, text_color=TEXT, hover_color="#EAF2FB", border_width=1, border_color=LINE,
                                         command=self._pick_folder)
        self.btn_add_dir.grid(row=0, column=2, padx=(0, 10))
        self.btn_add_files = ctk.CTkButton(hrow, text="添加文件", width=104, height=36, corner_radius=8, font=f_btn,
                                           fg_color=SOFT, text_color=TEXT, hover_color="#EAF2FB", border_width=1, border_color=LINE,
                                           command=self._pick_files)
        self.btn_add_files.grid(row=0, column=3, padx=(0, 10))
        self.btn_clear = ctk.CTkButton(hrow, text="清空列表", width=92, height=36, corner_radius=8, font=f_btn,
                                       fg_color="transparent", text_color=SUB, hover_color="#F0F0F0", border_width=0,
                                       command=self._clear_sources)
        self.btn_clear.grid(row=0, column=4)

        self.list_frame = ctk.CTkScrollableFrame(card1, width=300, height=230, fg_color="#FAFBFC", corner_radius=10,
                                                 border_width=1, border_color=LINE)
        self.list_frame.grid(row=1, column=0, sticky="nsew", padx=24, pady=(0, 12))
        self.list_frame.grid_columnconfigure(0, weight=1)
        self._empty_label = ctk.CTkLabel(self.list_frame, text="还没有添加内容。点「添加文件夹」或「添加文件」选择；也可以直接把文件/文件夹从资源管理器拖到本窗口。",
                                         font=f_small13, text_color=SUB, wraplength=900)
        self._empty_label.grid(row=0, column=0, pady=104)
        ctk.CTkLabel(card1, text="提示：可多选添加，也可直接把文件/文件夹拖入窗口。原文件不会被修改或删除；同一输出目录再次开始会自动跳过已完成文件（断点续传）。",
                     font=f_small, text_color=SUB).grid(row=2, column=0, sticky="w", padx=24, pady=(0, 14))

        # ---------- 卡片 2：输出位置 + 并行进程数（单行紧凑） ----------
        card2 = ctk.CTkFrame(body, fg_color=CARD, corner_radius=12, border_width=1, border_color=LINE)
        card2.grid(row=1, column=0, sticky="ew", pady=(14, 0))
        card2.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(card2, text="② 输出位置：", font=f_body_b, text_color=TEXT).grid(row=0, column=0, sticky="w", padx=(24, 4), pady=14)
        self.dest_var = ctk.StringVar(value="")
        self.entry_dest = ctk.CTkEntry(card2, textvariable=self.dest_var, height=38, corner_radius=8, font=f_body,
                                       fg_color="#FFFFFF", border_color=LINE, text_color=TEXT,
                                       placeholder_text="选择压缩后的输出文件夹…")
        self.entry_dest.grid(row=0, column=1, sticky="ew", padx=(4, 10), pady=14)
        self.entry_dest.bind("<FocusOut>", lambda _e: self._save_session())
        self.entry_dest.bind("<Return>", lambda _e: self._save_session())
        ctk.CTkButton(card2, text="选择文件夹", width=108, height=38, corner_radius=8, font=f_btn,
                      fg_color=SOFT, text_color=TEXT, hover_color="#EAF2FB", border_width=1, border_color=LINE,
                      command=self._pick_dest).grid(row=0, column=2, padx=(0, 24), pady=14)
        ctk.CTkFrame(card2, width=1, height=26, fg_color=LINE).grid(row=0, column=3, sticky="ns", pady=22)
        ctk.CTkLabel(card2, text="并行进程数：", font=f_body, text_color=TEXT).grid(row=0, column=4, sticky="w", padx=(20, 4), pady=14)
        self.opt_workers = ctk.CTkOptionMenu(card2, values=[str(i) for i in range(1, MAX_WORKERS + 1)], variable=self.workers_var,
                                             width=84, height=34, corner_radius=8, font=f_btn,
                                             fg_color=SOFT, button_color=SOFT, button_hover_color="#EAF2FB",
                                             text_color=TEXT, dropdown_fg_color="#FFFFFF", dropdown_text_color=TEXT,
                                             dropdown_hover_color="#EAF2FB", command=self._on_workers_change)
        self.opt_workers.grid(row=0, column=5, padx=(4, 10), pady=14)
        ctk.CTkLabel(card2, text=f"1–{MAX_WORKERS}，默认 {DEFAULT_WORKERS}（本机 {CPU_THREADS} 线程，低优先级不卡前台）",
                     font=f_small, text_color=SUB).grid(row=0, column=6, sticky="w", padx=(0, 24), pady=14)

        # 处理选项（第二行）
        opts = ctk.CTkFrame(card2, fg_color="transparent")
        opts.grid(row=1, column=0, columnspan=7, sticky="ew", padx=24, pady=(0, 12))
        opts.grid_columnconfigure(3, weight=1)
        chk_style = dict(width=22, height=22, corner_radius=6, border_width=2, font=f_small13,
                         fg_color=ACCENT, hover_color=ACCENT_HOVER, border_color="#9AA4AE",
                         checkmark_color="#FFFFFF", text_color=TEXT)
        self.chk_recursive = ctk.CTkCheckBox(opts, text="包括子文件夹", variable=self.include_subfolders_var,
                                             command=self._on_scan_options_change, **chk_style)
        self.chk_recursive.grid(row=0, column=0, sticky="w", padx=(0, 28))
        self.chk_preserve = ctk.CTkCheckBox(opts, text="保留目录结构", variable=self.preserve_tree_var,
                                            command=self._on_output_options_change, **chk_style)
        self.chk_preserve.grid(row=0, column=1, sticky="w", padx=(0, 28))
        self.chk_archives = ctk.CTkCheckBox(opts, text="自动解压压缩包并重新打包（ZIP / 7Z；RAR→ZIP）", variable=self.archive_mode_var,
                                            command=self._on_scan_options_change, **chk_style)
        self.chk_archives.grid(row=0, column=2, sticky="w")
        ctk.CTkLabel(opts, textvariable=self._options_hint_var, font=f_small, text_color=SUB, anchor="w",
                     justify="left").grid(row=1, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self._on_workers_change(self.workers_var.get())

        # ---------- 卡片 3：执行与进度（日志区随窗口拉伸） ----------
        card3 = ctk.CTkFrame(body, fg_color=CARD, corner_radius=12, border_width=1, border_color=LINE)
        card3.grid(row=2, column=0, sticky="nsew", pady=(14, 0))
        card3.grid_columnconfigure(0, weight=1)
        card3.grid_rowconfigure(2, weight=1)
        rowb = ctk.CTkFrame(card3, fg_color="transparent")
        rowb.grid(row=0, column=0, sticky="ew", padx=24, pady=(16, 8))
        rowb.grid_columnconfigure(1, weight=1)
        self.btn_primary = ctk.CTkButton(rowb, text="开始压缩", width=168, height=46, corner_radius=8, font=f_primary,
                                         fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color="#FFFFFF",
                                         command=self._on_primary)
        self.btn_primary.grid(row=0, column=0, rowspan=2, padx=(0, 12))
        self.btn_pause = ctk.CTkButton(rowb, text="暂停", width=96, height=38, corner_radius=8, font=f_btn,
                                       fg_color="#E8F1FB", hover_color="#D7E8F8", text_color="#0B4F8A",
                                       border_width=1, border_color="#B8D4EE", command=self._on_pause, state="disabled")
        self.btn_pause.grid(row=0, column=2, rowspan=2, padx=(0, 8))
        self.btn_cancel = ctk.CTkButton(rowb, text="取消压缩", width=104, height=38, corner_radius=8, font=f_btn,
                                        fg_color="#FBEAEA", hover_color="#F7D6D6", text_color="#A4262C",
                                        border_width=1, border_color="#F0B9BC", command=self._on_cancel, state="disabled")
        self.btn_cancel.grid(row=0, column=3, rowspan=2, padx=(0, 8))
        self.status_var = ctk.StringVar(value="等待添加文件")
        self.detail_var = ctk.StringVar(value="")
        ctk.CTkLabel(rowb, textvariable=self.status_var, font=f_body_b, text_color=TEXT, anchor="w").grid(row=0, column=1, sticky="w")
        ctk.CTkLabel(rowb, textvariable=self.detail_var, font=f_small13, text_color=SUB, anchor="w").grid(row=1, column=1, sticky="w", pady=(2, 0))
        self.btn_open = ctk.CTkButton(rowb, text="打开输出文件夹", width=128, height=36, corner_radius=8, font=f_btn,
                                      fg_color=SOFT, text_color=TEXT, hover_color="#EAF2FB", border_width=1, border_color=LINE,
                                      command=self._open_output, state="disabled")
        self.btn_open.grid(row=0, column=4, rowspan=2, sticky="e")

        # 两级进度：上方粗条是包含续传已完成部分的「总进度」，下方细条是当前阶段的进度
        prog = ctk.CTkFrame(card3, fg_color="transparent")
        prog.grid(row=1, column=0, sticky="ew", padx=24, pady=(0, 12))
        prog.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(prog, text="总进度", font=f_small13, text_color=TEXT, width=64, anchor="w").grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.total_text_var = ctk.StringVar(value="尚未开始")
        self.total_progress = ctk.CTkProgressBar(prog, height=16, corner_radius=8, fg_color="#E8ECF0", progress_color=ACCENT)
        self.total_progress.grid(row=0, column=1, sticky="ew")
        self.total_progress.set(0)
        ctk.CTkLabel(prog, textvariable=self.total_text_var, font=f_small, text_color=SUB, width=190, anchor="e").grid(row=0, column=2, sticky="e", padx=(10, 0))
        ctk.CTkLabel(prog, text="当前阶段", font=f_small, text_color=SUB, width=64, anchor="w").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=(8, 0))
        self.progress = ctk.CTkProgressBar(prog, height=8, corner_radius=4, fg_color="#E8ECF0", progress_color="#5B9BD5")
        self.progress.grid(row=1, column=1, sticky="ew", pady=(8, 0))
        self.progress.set(0)

        self.log_box = ctk.CTkTextbox(card3, height=120, corner_radius=10, border_width=1, border_color=LINE, fg_color="#FAFBFC",
                                      text_color="#444444", font=f_mono, state="disabled", wrap="none")
        self.log_box.grid(row=2, column=0, sticky="nsew", padx=24, pady=(0, 18))

    def _on_workers_change(self, value):
        try:
            n = int(value)
        except Exception:  # noqa
            n = DEFAULT_WORKERS
        self.workers = max(1, min(MAX_WORKERS, n))
        self.lock_label_var.set(f"并行 {self.workers} 进程 · 子进程低优先级")
        if getattr(self, "_ui_ready", False):
            self._save_session()

    # ----------------------------------------------------------- 处理选项
    def _current_options(self):
        return {
            "include_subfolders": bool(self.include_subfolders_var.get()),
            "preserve_tree": bool(self.preserve_tree_var.get()),
            "archive_mode": bool(self.archive_mode_var.get()),
        }

    def _refresh_options_hint(self):
        opt = self._current_options()
        scan = "文件夹：连同各级子文件夹一起处理" if opt["include_subfolders"] else "文件夹：只处理所选文件夹最顶层"
        out = "输出：保留原目录结构" if opt["preserve_tree"] else "输出：全部平铺到输出文件夹（重名自动加序号）"
        arc = ("压缩包：ZIP/7Z 同格式重打包；RAR/RAR5 解压压缩图片后转打包为 ZIP（只输出新包，原包不动）" if opt["archive_mode"]
               else "压缩包：不自动解压，按普通文件原样复制")
        self._options_hint_var.set(f"{scan}  ·  {out}  ·  {arc}")

    def _on_output_options_change(self):
        self._refresh_options_hint()
        if getattr(self, "_ui_ready", False):
            self._save_session()

    def _on_scan_options_change(self):
        self._refresh_options_hint()
        if not self.sources or self.running:
            return
        old_count = len(self.sources)
        rebuilt = []
        unavailable_kept = 0
        for s in self.sources:
            p = s.get("path", "")
            exists = os.path.isdir(p) if s.get("kind") == "folder" else os.path.isfile(p)
            if not exists:
                # P2-1：与上游“掉盘保留来源”一致，当前不可访问的条目原样保留（含原统计/压缩包计数）
                rebuilt.append(dict(s))
                unavailable_kept += 1
                continue
            ns = self._classify_source(s["path"], keep_empty=True)
            if ns is not None:
                rebuilt.append(ns)
        self.sources = rebuilt
        self._source_keys = {os.path.normcase(s["path"]) for s in self.sources}
        dropped = old_count - len(self.sources)
        msg = "已按新选项重新扫描可用来源"
        if unavailable_kept:
            msg += f"（{unavailable_kept} 项当前不可访问，已原样保留）"
        if dropped:
            msg += f"（{dropped} 项已移除）"
        self._append_log(msg)
        self._refresh_list()
        if getattr(self, "_ui_ready", False):
            self._save_session()

    def _classify_source(self, path, keep_empty=False):
        """根据当前选项把单个路径归类为 folder / archive / file，并统计数量与字节数。"""
        path = os.path.abspath(path)
        include = bool(self.include_subfolders_var.get())
        auto_arc = bool(self.archive_mode_var.get())
        if os.path.isdir(path):
            cn, cb, pn, pb, an, ab = self._scan_folder(path, include, auto_arc)
            if cn == 0 and pn == 0 and an == 0 and not keep_empty:
                return None
            return {"path": path, "kind": "folder", "n_files": cn, "copy_files": pn, "archive_files": an, "bytes": cb + pb + ab}
        try:
            if not os.path.isfile(path):
                return None
            size = os.path.getsize(path)
        except OSError:
            return None
        ext = os.path.splitext(path)[1].lower()
        if ext in core.SRC_EXTS:
            return {"path": path, "kind": "file", "n_files": 1, "copy_files": 0, "archive_files": 0, "bytes": size}
        if auto_arc and ext in archives.ARCHIVE_EXTS:
            return {"path": path, "kind": "archive", "n_files": 0, "copy_files": 0, "archive_files": 1, "bytes": size}
        return {"path": path, "kind": "file", "n_files": 0, "copy_files": 1, "archive_files": 0, "bytes": size}

    # ---------------------------------------------------------- 拖放添加
    def _drag_diag(self, msg):
        """写入界面日志；设置环境变量 WEBP_FORGE_DRAG_LOG 时另写一份诊断文件（排查拖放问题用）。"""
        self._append_log(msg)
        path = os.environ.get("WEBP_FORGE_DRAG_LOG", "").strip()
        if path:
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(time.strftime("%H:%M:%S ") + msg + "\n")
            except OSError:
                pass

    def _setup_drag_drop(self):
        # 首选：tkinterdnd2 自带的原生 tkdnd（Windows 下使用 OLE2 IDropTarget），
        # 它能正确处理拖到 Canvas/Label/Entry 等任意子控件上的情况。
        if TkinterDnD is not None:
            try:
                TkinterDnD.require(self)
                self.drop_target_register(DND_FILES)
                self.dnd_bind("<<DropEnter>>", lambda _e: _DND_COPY)
                self.dnd_bind("<<DropPosition>>", lambda _e: _DND_COPY)
                self.dnd_bind("<<Drop>>", self._on_tkdnd_drop)
                self._drag_backend = "tkinterdnd2"
                self.after(120, self._poll_drops)
                self._drag_diag(f"拖放已就绪：tkinterdnd2 / tkdnd {self.tk.call('package', 'present', 'tkdnd')}（OLE2），可拖到窗口任意位置")
                return
            except Exception as e:  # noqa
                self._drag_diag(f"TkDND 拖放初始化失败，尝试兼容模式：{e}")
        # 兼容回退：没有安装 tkinterdnd2 时使用纯 ctypes 的 WM_DROPFILES
        if DropFilesHook is None:
            self._drag_diag("拖放支持不可用：请安装 tkinterdnd2（pip install tkinterdnd2）")
            return
        try:
            self.update_idletasks()
            self._drop_hook = DropFilesHook(self.winfo_id(), self._on_native_drop)
            self._drop_hook.install()
            self._drag_backend = "wm_dropfiles"
            self.after(120, self._poll_drops)
            self._drag_diag("拖放已就绪（兼容模式 WM_DROPFILES）")
        except Exception as e:  # noqa
            self._drop_hook = None
            self._drag_diag(f"拖放初始化失败（仍可用按钮添加）：{e}")

    def _on_tkdnd_drop(self, event):
        """TkDND <<Drop>> 回调：解析 Tcl 列表格式的路径，入队后交给主线程轮询处理。"""
        try:
            data = event.data
            if isinstance(data, str):
                try:
                    items = self.tk.splitlist(data)
                except Exception:  # noqa
                    items = [data]
            else:
                items = list(data or [])
            for p in items:
                if p:
                    self._drop_queue.put(str(p))
        except Exception as e:  # noqa
            self._append_log(f"读取拖入内容失败：{e}")
        # 一律按“复制”接收，绝不移动/删除资源管理器里的原文件
        return _DND_COPY

    def _on_native_drop(self, paths):
        """兼容模式窗口过程里被调用：只入队，不在 Windows 消息回调中直接操作 Tk 控件。"""
        for p in paths:
            self._drop_queue.put(p)

    def _poll_drops(self):
        dropped = []
        while True:
            try:
                dropped.append(self._drop_queue.get_nowait())
            except queue.Empty:
                break
        if dropped:
            if self.running:
                self._append_log("正在压缩中，已忽略本次拖入；完成或取消后再拖入即可")
            else:
                self._handle_drop_paths(dropped)
        try:
            if self.winfo_exists():
                self.after(120, self._poll_drops)
        except Exception:  # noqa
            pass

    def _handle_drop_paths(self, paths):
        """处理拖入的文件或文件夹：文件夹走文件夹逻辑，文件按类型自动归类。"""
        if self.running:
            return
        seen = set()
        dirs, files = [], []
        for raw in paths:
            p = os.path.abspath(raw.strip().strip('"')) if raw else ""
            if not p:
                continue
            key = os.path.normcase(p)
            if key in seen:
                continue
            seen.add(key)
            if os.path.isdir(p):
                dirs.append(p)
            elif os.path.isfile(p):
                files.append(p)
        if dirs or files:
            self._last_dir = os.path.dirname((dirs or files)[0]) or os.path.expanduser("~")
            self._append_log(f"拖入：{len(dirs)} 个文件夹、{len(files)} 个文件")
            if dirs:
                self.add_folders(dirs)
            if files:
                self.add_files(files)
        else:
            self._append_log("拖入的内容不存在或不是文件/文件夹，已忽略")

    # -------------------------------------------------------- 列表/日志工具
    def _append_log(self, msg):
        ts = time.strftime("%H:%M:%S")
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"[{ts}] {msg}\n")
        try:
            lines = int(self.log_box.index("end-1c").split(".")[0])
            if lines > 200:
                self.log_box.delete("1.0", f"{lines - 200}.0")
        except Exception:  # noqa
            pass
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _refresh_list(self):
        for w in self.list_frame.winfo_children():
            w.destroy()
        if not self.sources:
            self._empty_label = ctk.CTkLabel(self.list_frame, text="还没有添加内容。点「添加文件夹」或「添加文件」选择；也可以直接把文件/文件夹从资源管理器拖到本窗口。",
                                             font=ctk.CTkFont(family=FONT_FAMILY, size=13), text_color=SUB, wraplength=900)
            self._empty_label.grid(row=0, column=0, pady=104)
            self.lbl_summary.configure(text="")
            return
        total_compress = sum(s["n_files"] for s in self.sources)
        total_copy = sum(s["copy_files"] for s in self.sources)
        total_archives = sum(s.get("archive_files", 0) for s in self.sources)
        total_bytes = sum(s["bytes"] for s in self.sources)
        summary = f"{len(self.sources)} 项 · {total_compress} 张图片"
        if total_archives:
            summary += f" · {total_archives} 个压缩包"
        summary += f" · {total_copy} 个原样复制 · {human_size(total_bytes)}"
        self.lbl_summary.configure(text=summary)
        for i, s in enumerate(self.sources):
            row = ctk.CTkFrame(self.list_frame, fg_color="#FFFFFF", corner_radius=8, border_width=1, border_color=LINE)
            row.grid(row=i, column=0, sticky="ew", padx=4, pady=4)
            row.grid_columnconfigure(1, weight=1)
            is_missing = ((s["kind"] == "folder" and not os.path.isdir(s["path"]))
                          or (s["kind"] in ("file", "archive") and not os.path.isfile(s["path"])))
            if is_missing:
                badge, bgc, fgc = "不可用", "#FDF0E6", "#A2460F"
                meta = "路径当前不可访问（磁盘未连接或已移动）· 接回磁盘后可直接续传"
            elif s["kind"] == "folder":
                badge, bgc, fgc = "文件夹", "#E8F1FB", "#0B4F8A"
                meta = f'{s["n_files"]} 张图片'
                if s.get("archive_files", 0):
                    meta += f' · {s["archive_files"]} 个压缩包（解压 → 压缩 → 重新打包）'
                meta += f' · {s["copy_files"]} 个原样复制 · {human_size(s["bytes"])}'
            elif s["kind"] == "archive":
                badge, bgc, fgc = "压缩包", "#F1EAFE", "#6035A6"
                _out_ext = archives.archive_output_ext(os.path.splitext(s["path"])[1]) or os.path.splitext(s["path"])[1].lower()
                _how = "解压 → 压缩图片 → 重新打包为 ZIP" if os.path.splitext(s["path"])[1].lower() == ".rar" else "解压 → 压缩图片 → 同格式重新打包"
                meta = f'{_how}（输出 {_out_ext}） · {human_size(s["bytes"])}'
            elif s["n_files"]:
                badge, bgc, fgc = "文件", "#E3F5EF", "#0B6B5B"
                meta = f'1 个待压缩文件 · {human_size(s["bytes"])}'
            else:
                badge, bgc, fgc = "复制", "#FDF0E6", "#A2460F"
                meta = f'非压缩格式，原样复制 · {human_size(s["bytes"])}'
            ctk.CTkLabel(row, text=badge, width=60, height=26, corner_radius=6, font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
                         fg_color=bgc, text_color=fgc).grid(row=0, column=0, rowspan=2, padx=(12, 12), pady=9)
            ctk.CTkLabel(row, text=s["path"], font=ctk.CTkFont(family=FONT_FAMILY, size=14), text_color=TEXT, anchor="w").grid(row=0, column=1, sticky="w", pady=(8, 0), padx=(0, 10))
            ctk.CTkLabel(row, text=meta, font=ctk.CTkFont(family=FONT_FAMILY, size=12), text_color=SUB, anchor="w").grid(row=1, column=1, sticky="w", pady=(1, 8), padx=(0, 10))
            btn = ctk.CTkButton(row, text="移除", width=64, height=28, corner_radius=6, font=ctk.CTkFont(family=FONT_FAMILY, size=12),
                                fg_color="transparent", text_color=SUB, hover_color="#F0F0F0", border_width=0,
                                command=lambda idx=i: self._remove_source(idx))
            btn.grid(row=0, column=2, rowspan=2, padx=(10, 12))
            if self.running:
                btn.configure(state="disabled")

    def _set_controls_running(self, running):
        state = "disabled" if running else "normal"
        for b in (self.btn_add_dir, self.btn_add_files, self.btn_clear, self.entry_dest, self.opt_workers,
                  self.chk_recursive, self.chk_preserve, self.chk_archives):
            try:
                b.configure(state=state)
            except Exception:  # noqa
                pass
        if running:
            self.btn_primary.configure(text="开始压缩", state="disabled")
            self.btn_pause.configure(state="normal", text="暂停")
            self.btn_cancel.configure(state="normal")
        else:
            self.btn_primary.configure(text="开始压缩", state="normal", fg_color=ACCENT, hover_color=ACCENT_HOVER)
            self.btn_pause.configure(state="disabled", text="暂停")
            self.btn_cancel.configure(state="disabled")

    # ------------------------------------------------------------ 添加来源
    def _pick_folder(self):
        if self.running:
            return
        try:
            if pick_folders_native is None:
                raise RuntimeError("原生对话框模块未加载")
            try:
                owner = ctypes.windll.user32.GetParent(self.winfo_id())
            except Exception:  # noqa
                owner = None
            paths = pick_folders_native(owner_hwnd=owner, title="选择文件夹（可多选，按住 Ctrl 或 Shift 可选多个）",
                                        initial_dir=self._last_dir if os.path.isdir(self._last_dir) else None)
        except Exception as e:  # noqa
            self._append_log(f"系统多选文件夹对话框不可用（{e}），改用单文件夹选择")
            d = filedialog.askdirectory(parent=self, title="选择要压缩的文件夹",
                                        initialdir=self._last_dir if os.path.isdir(self._last_dir) else None)
            paths = [d] if d else []
        if paths:
            self._last_dir = os.path.dirname(paths[0]) if os.path.dirname(paths[0]) else paths[0]
            self.add_folders(paths)

    def _pick_files(self):
        if self.running:
            return
        init = self._last_dir if os.path.isdir(self._last_dir) else os.path.expanduser("~")
        files = filedialog.askopenfilenames(parent=self, title="选择要压缩的图片/文件（可按住 Ctrl 或 Shift 多选）", initialdir=init,
                                            filetypes=[("支持的图片", "*.jpg *.jpeg *.png *.tif *.tiff *.gif *.bmp"),
                                                       ("所有文件（非图片将原样复制）", "*.*")])
        if files:
            self._last_dir = os.path.dirname(files[0])
            self.add_files(list(files))

    def _pick_dest(self):
        if self.running:
            return
        d = filedialog.askdirectory(parent=self, title="选择输出文件夹", initialdir=self._last_dir if os.path.isdir(self._last_dir) else None)
        if d:
            d = os.path.normpath(d)
            self.dest_var.set(d)
            self._append_log(f"输出文件夹：{d}")
            self._save_session()

    def _is_under(self, path, folder):
        try:
            p = os.path.normcase(os.path.abspath(path))
            f = os.path.normcase(os.path.abspath(folder))
            return os.path.commonpath([p, f]) == f
        except ValueError:
            return False

    @staticmethod
    def _scan_folder(path, include_subfolders=True, include_archives=False):
        """返回 (压缩文件数, 压缩字节, 复制文件数, 复制字节, 压缩包数, 压缩包字节)。"""
        cn = cb = pn = pb = an = ab = 0
        for dp, dn, fns in os.walk(path):
            dn[:] = [d for d in dn if d not in ("$RECYCLE.BIN", "System Volume Information")]
            if not include_subfolders:
                dn[:] = []
            for fn in fns:
                full = os.path.join(dp, fn)
                try:
                    sz = os.path.getsize(full)
                except OSError:
                    continue
                ext = os.path.splitext(fn)[1].lower()
                if ext in core.SRC_EXTS:
                    cn += 1; cb += sz
                elif include_archives and ext in archives.ARCHIVE_EXTS:
                    an += 1; ab += sz
                else:
                    pn += 1; pb += sz
        return cn, cb, pn, pb, an, ab

    def add_folder(self, path):
        self.add_folders([path])

    def add_folders(self, paths):
        added = 0
        skipped = 0
        # 浅层路径优先，父目录已选时自动跳过其子目录
        for path in sorted([os.path.abspath(p) for p in paths], key=lambda s: (s.count(os.sep), s.casefold())):
            if not os.path.isdir(path):
                skipped += 1
                continue
            key = os.path.normcase(path)
            if key in self._source_keys or any(s["kind"] == "folder" and self._is_under(path, s["path"]) for s in self.sources):
                skipped += 1
                continue
            ns = self._classify_source(path)
            if ns is None or ns["kind"] != "folder":
                skipped += 1
                continue
            # 新加入的是父文件夹：把列表中已被它完全覆盖的旧条目合并掉，避免重复输出
            covered = [s for s in self.sources if self._is_under(s["path"], path)]
            for old in covered:
                self.sources.remove(old)
                self._source_keys.discard(os.path.normcase(old["path"]))
                self._append_log(f"已由新加入的父文件夹覆盖：{old['path']}")
            self.sources.append(ns)
            self._source_keys.add(key)
            added += 1
            detail = f'压缩 {ns["n_files"]} 张'
            if ns.get("archive_files", 0):
                detail += f' · 压缩包 {ns["archive_files"]} 个'
            detail += f' · 原样复制 {ns["copy_files"]} 个 · {human_size(ns["bytes"])}'
            self._append_log(f"添加文件夹：{path}（{detail}）")
        if skipped:
            self._append_log(f"已忽略 {skipped} 个重复/已包含/空文件夹")
        self._refresh_list()
        self._save_session()

    def add_files(self, paths):
        added = 0
        comp = cp = arc = 0
        for p in paths:
            p = os.path.abspath(p)
            key = os.path.normcase(p)
            if key in self._source_keys:
                continue
            if any(s["kind"] == "folder" and self._is_under(p, s["path"]) for s in self.sources):
                continue
            ns = self._classify_source(p)
            if ns is None or ns["kind"] == "folder":
                continue
            self.sources.append(ns)
            self._source_keys.add(key)
            added += 1
            if ns.get("archive_files", 0):
                arc += 1
            elif ns["n_files"]:
                comp += 1
            else:
                cp += 1
        if added:
            msg = f"添加文件：{added} 个（待压缩 {comp} 张"
            if arc:
                msg += f" · 压缩包 {arc} 个（解压 → 压缩 → 重新打包）"
            msg += f" · 原样复制 {cp} 个）"
            self._append_log(msg)
        self._refresh_list()
        self._save_session()

    def _remove_source(self, idx):
        if self.running or idx < 0 or idx >= len(self.sources):
            return
        s = self.sources.pop(idx)
        self._source_keys.discard(os.path.normcase(s["path"]))
        self._append_log(f"移除：{s['path']}")
        self._refresh_list()
        self._save_session()

    def _clear_sources(self):
        if self.running:
            return
        self.sources.clear()
        self._source_keys.clear()
        self._refresh_list()
        self._append_log("已清空列表")
        self._save_session()

    # ------------------------------------------------------------- 构建任务
    def build_tasks(self, args, dest, verified_files=None, verified_archives=None):
        """返回 (copies, compress_tasks, fallback_map, archive_tasks)。

        copies: [(idx, src, dst)]；compress_tasks: [(idx, src, dst, args)]；
        fallback_map: {normcase(dst_webp): 原图回退副本路径}（压缩后没变小时把原图原样复制到这里）；
        archive_tasks: [(idx, src_archive, dst_archive)]（仅 process_archives=True 时）。
        选项从 args.include_subfolders / args.preserve_structure / args.process_archives 读取
        （缺省：递归、保留目录结构、不处理压缩包，保持 v1.6.2 行为）。

        v1.10：每个新目标都同时检查本次已占用路径和磁盘上已有文件/目录/链接；已存在一律追加
        (2)、(3)…，绝不覆盖。只有调用方传入的、刚通过内容摘要校验的自有输出记录
        （verified_files / verified_archives，按源路径 norm_key 索引）才允许复用原输出路径。
        """
        verified_files = verified_files or {}
        verified_archives = verified_archives or {}
        copies = []
        tasks = []
        fallbacks = {}
        archive_tasks = []
        c_idx = 0
        t_idx = 0
        a_idx = 0
        include_sub = getattr(args, "include_subfolders", True)
        preserve = getattr(args, "preserve_structure", True)
        auto_arc = getattr(args, "process_archives", False)
        # P0-1：在生成任何任务前统一校验输出根与源目录不重叠（也供 _on_primary 预先拦截）
        root_map = {os.path.normcase(src_root): out_root for src_root, out_root in check_output_overlap(dest, self.sources, preserve)}

        def _taken(path, used):
            return norm_key(path) in used or os.path.lexists(path)

        def unique_dst(dst, used):
            """为新输出挑选一个既不占用内存路径、也不存在于磁盘的名字。"""
            if not _taken(dst, used):
                used.add(norm_key(dst))
                return dst
            stem, ext = os.path.splitext(dst)
            k = 2
            while True:
                cand = f"{stem} ({k}){ext}"
                if not _taken(cand, used):
                    used.add(norm_key(cand))
                    return cand
                k += 1

        def claim_owned(paths, used):
            """复用已验证的自有输出路径（实际输出文件存在，另一候选通常不存在）；冲突则拒绝。"""
            if not paths or any(not p for p in paths):
                return None
            keys = [norm_key(p) for p in paths]
            if len(set(keys)) != len(keys) or any(k in used for k in keys):
                return None
            used.update(keys)
            return list(paths)

        used_paths = set()
        for s in self.sources:
            if s["kind"] == "folder":
                root = os.path.abspath(s["path"])
                out_base = root_map[os.path.normcase(root)]
                entries = []
                if include_sub:
                    for dp, dn, fns in os.walk(root):
                        dn[:] = [d for d in dn if d not in ("$RECYCLE.BIN", "System Volume Information")]
                        dn.sort()
                        for fn in sorted(fns):
                            full = os.path.join(dp, fn)
                            entries.append((full, os.path.relpath(full, root)))
                else:
                    # 只处理所选文件夹顶层，不进入任何子文件夹
                    try:
                        for fn in sorted(os.listdir(root)):
                            full = os.path.join(root, fn)
                            if os.path.isfile(full):
                                entries.append((full, fn))
                    except OSError:
                        pass
                # 第一遍：非支持格式原样复制 / 压缩包重新打包，保留原始文件名（优先占位）
                for full, rel in entries:
                    ext = os.path.splitext(full)[1].lower()
                    if ext in core.SRC_EXTS:
                        continue
                    rel_out = rel if preserve else os.path.basename(rel)
                    if auto_arc and ext in archives.ARCHIVE_EXTS:
                        out_rel = os.path.splitext(rel_out)[0] + archives.archive_output_ext(ext)
                        dst = None
                        vrec = verified_archives.get(norm_key(full))
                        if isinstance(vrec, dict) and vrec.get("dst"):
                            claimed = claim_owned([vrec.get("dst")], used_paths)
                            if claimed:
                                dst = claimed[0]
                        if dst is None:
                            dst = unique_dst(os.path.join(out_base, out_rel), used_paths)
                        a_idx += 1
                        archive_tasks.append((a_idx, full, dst))
                    else:
                        dst = None
                        vrec = verified_files.get(norm_key(full))
                        if isinstance(vrec, dict) and vrec.get("kind") == "copy" and vrec.get("out_path"):
                            claimed = claim_owned([vrec.get("out_path")], used_paths)
                            if claimed:
                                dst = claimed[0]
                        if dst is None:
                            dst = unique_dst(os.path.join(out_base, rel_out), used_paths)
                        c_idx += 1
                        copies.append((c_idx, full, dst))
                # 第二遍：支持格式压缩为 .webp，避开已复制的同名文件；同时预留原图回退副本路径
                for full, rel in entries:
                    ext = os.path.splitext(full)[1].lower()
                    if ext in core.SRC_EXTS:
                        rel_out = rel if preserve else os.path.basename(rel)
                        cand = os.path.join(out_base, os.path.splitext(rel_out)[0] + ".webp")
                        dst = orig_dst = None
                        vrec = verified_files.get(norm_key(full))
                        if isinstance(vrec, dict) and vrec.get("kind") in ("webp", "orig"):
                            claimed = claim_owned([vrec.get("webp_path"), vrec.get("orig_path")], used_paths)
                            if claimed:
                                dst, orig_dst = claimed
                        if dst is None or orig_dst is None:
                            # 非已验证任务：原图回退副本名与 .webp 名都避开磁盘已有文件和其他任务占位
                            orig_dst = unique_dst(os.path.join(out_base, rel_out), used_paths)
                            dst = unique_dst(cand, used_paths)
                        fallbacks[os.path.normcase(dst)] = orig_dst
                        t_idx += 1
                        tasks.append((t_idx, full, dst, args))
            else:
                if s["kind"] == "archive" or s.get("archive_files", 0):
                    out_ext = archives.archive_output_ext(os.path.splitext(s["path"])[1]) or os.path.splitext(s["path"])[1]
                    dst = None
                    vrec = verified_archives.get(norm_key(s["path"]))
                    if isinstance(vrec, dict) and vrec.get("dst"):
                        claimed = claim_owned([vrec.get("dst")], used_paths)
                        if claimed:
                            dst = claimed[0]
                    if dst is None:
                        dst = unique_dst(os.path.join(dest, os.path.splitext(os.path.basename(s["path"]))[0] + out_ext), used_paths)
                    a_idx += 1
                    archive_tasks.append((a_idx, s["path"], dst))
                elif s["n_files"]:
                    stem = os.path.splitext(os.path.basename(s["path"]))[0]
                    dst = orig_dst = None
                    vrec = verified_files.get(norm_key(s["path"]))
                    if isinstance(vrec, dict) and vrec.get("kind") in ("webp", "orig"):
                        claimed = claim_owned([vrec.get("webp_path"), vrec.get("orig_path")], used_paths)
                        if claimed:
                            dst, orig_dst = claimed
                    if dst is None or orig_dst is None:
                        orig_dst = unique_dst(os.path.join(dest, os.path.basename(s["path"])), used_paths)
                        dst = unique_dst(os.path.join(dest, stem + ".webp"), used_paths)
                    fallbacks[os.path.normcase(dst)] = orig_dst
                    t_idx += 1
                    tasks.append((t_idx, s["path"], dst, args))
                else:
                    dst = None
                    vrec = verified_files.get(norm_key(s["path"]))
                    if isinstance(vrec, dict) and vrec.get("kind") == "copy" and vrec.get("out_path"):
                        claimed = claim_owned([vrec.get("out_path")], used_paths)
                        if claimed:
                            dst = claimed[0]
                    if dst is None:
                        dst = unique_dst(os.path.join(dest, os.path.basename(s["path"])), used_paths)
                    c_idx += 1
                    copies.append((c_idx, s["path"], dst))

        def _sz(t):
            try:
                return -os.path.getsize(t[1])
            except OSError:
                return 0
        tasks.sort(key=_sz)
        archive_tasks.sort(key=_sz)
        return copies, tasks, fallbacks, archive_tasks

    # ------------------------------------------------------------ 进度保存
    def _restore_session(self, saved):
        """启动时恢复上次任务（来源列表、输出目录、进度提示），不重新扫描文件。"""
        opt = saved.get("options") if isinstance(saved.get("options"), dict) else {}
        if "include_subfolders" in opt:
            self.include_subfolders_var.set(bool(opt.get("include_subfolders")))
        if "preserve_tree" in opt:
            self.preserve_tree_var.set(bool(opt.get("preserve_tree")))
        if "archive_mode" in opt:
            self.archive_mode_var.set(bool(opt.get("archive_mode")))
        self._refresh_options_hint()
        restored = 0
        missing = 0
        for s in (saved.get("sources") or []):
            if not isinstance(s, dict) or not s.get("path"):
                continue
            p = s["path"]
            kind = s.get("kind", "folder")
            try:
                entry = {"path": p, "kind": kind, "n_files": int(s.get("n_files", 0)),
                         "copy_files": int(s.get("copy_files", 0)),
                         "archive_files": int(s.get("archive_files", 0)), "bytes": int(s.get("bytes", 0))}
            except Exception:  # noqa
                continue
            # 路径暂不可访问也保留在列表里（外接盘未连接时不清空任务；接回后可继续，也可手动移除）
            if kind == "folder" and not os.path.isdir(p):
                missing += 1
            elif kind in ("file", "archive") and not os.path.isfile(p):
                missing += 1
            key = os.path.normcase(p)
            if key in self._source_keys:
                continue
            self.sources.append(entry)
            self._source_keys.add(key)
            restored += 1
        saved_dest = saved.get("dest") if isinstance(saved.get("dest"), str) else ""
        if saved_dest:
            self.dest_var.set(saved_dest)
        if restored:
            self._refresh_list()
        if restored or saved_dest:
            msg = f"已恢复上次任务：{len(self.sources)} 项来源"
            if saved_dest:
                msg += f" → {saved_dest}"
            if missing:
                msg += f"（其中 {missing} 项路径当前不可访问，可能磁盘未连接或已移动）"
            self._append_log(msg)
        lr = saved.get("last_run") if isinstance(saved.get("last_run"), dict) else None
        if missing:
            self.status_var.set(f"已恢复上次任务：{len(self.sources)} 项中有 {missing} 项当前不可访问（磁盘未连接？）")
            self.detail_var.set("请接回对应磁盘后直接点「开始压缩」续传，或移除不可用条目")
        elif lr and lr.get("all_total"):
            st = lr.get("status", "")
            st_cn = {"completed": "已完成", "cancelled": "上次已取消", "running": "上次运行中断", "paused": "上次已暂停"}.get(st, st or "已保存")
            self._update_total(lr.get("processed", 0), lr.get("all_total", 0), " · 上次已暂停" if st == "paused" else "")
            self.status_var.set(f"已恢复上次任务：{st_cn} {lr.get('processed', 0)} / {lr.get('all_total', 0)}，点「开始压缩」继续")
            self.detail_var.set("进度已保存，再次开始会直接跳过已完成的输出与已判定未变小的文件")

    def _save_session(self):
        if not getattr(self, "_ui_ready", False):
            return
        dest_str = self.dest_var.get().strip().strip('"')
        dest_norm, paths = job_identity(dest_str, self.sources)
        with self._state_lock:
            job = self._job if isinstance(self._job, dict) else {}
            if not (dest_norm and paths and job.get("dest") == dest_norm and job.get("source_paths") == paths):
                job = {"dest": dest_norm, "source_paths": paths, "skipped_larger": {}}
                self._job = job
                self._last_run = None
            data = {"version": STATE_VERSION, "saved_at": time.time(),
                    "sources": [dict(s) for s in self.sources],
                    "dest": dest_str, "workers": self.workers,
                    "options": self._current_options(),
                    "job": job, "last_run": getattr(self, "_last_run", None)}
            save_state(data)

    def _save_run_progress(self, job, last_run):
        """工作线程保存任务进度（含上次未变小记录）；节流由调用方控制。"""
        with self._state_lock:
            self._job = job
            self._last_run = last_run
            data = {"version": STATE_VERSION, "saved_at": time.time(),
                    "sources": getattr(self, "_run_sources", [dict(s) for s in self.sources]),
                    "dest": getattr(self, "_run_dest", self.dest_var.get()),
                    "workers": getattr(self, "_run_workers", self.workers),
                    "options": dict(getattr(self, "_run_options", {}) or self._current_options()),
                    "job": job, "last_run": last_run}
            save_state(data)

    # ------------------------------------------------------- 总进度/暂停/取消
    def _update_total(self, done_count, total_count, suffix=None):
        """刷新总进度条与右侧文字。done_count 可为小数（压缩包内阶段性进度）。"""
        try:
            done_val = max(0.0, float(done_count))
            total_val = max(0, int(total_count))
            self._total_done = min(done_val, float(total_val)) if total_val else done_val
            self._total_all = total_val
            if total_val <= 0:
                self.total_progress.set(0)
                self.total_text_var.set("准备中…" if suffix is None or suffix == "" else suffix)
                return
            frac = max(0.0, min(1.0, done_val / float(total_val)))
            self.total_progress.set(frac)
            if suffix is None:
                if self.pause_event.is_set():
                    suffix = " · 已暂停" if getattr(self, "_paused_confirmed", False) else " · 正在暂停…"
                else:
                    suffix = ""
            shown = int(done_val + 1e-9)
            pct = int(frac * 100 + 1e-9)
            self.total_text_var.set(f"{shown} / {total_val} 项 · {pct}%{suffix}")
        except Exception:  # noqa
            pass

    def _on_pause(self):
        if not self.running:
            return
        if self.pause_event.is_set():
            # 继续
            self._paused_confirmed = False
            self.pause_event.clear()
            self.btn_pause.configure(text="暂停")
            self._update_total(self._total_done, self._total_all)
            self.status_var.set("正在继续压缩…")
            self.detail_var.set("从暂停处继续，已完成的结果不会重复处理")
            self._append_log("继续压缩")
        else:
            # 暂停：不再派发新任务，等待正在处理的文件/图片完成
            self._paused_confirmed = False
            self.pause_event.set()
            self.btn_pause.configure(text="继续")
            self._update_total(self._total_done, self._total_all)
            self.status_var.set("正在暂停…")
            self.detail_var.set("不再派发新任务，正在等待当前文件处理完成；已完成的结果都会保留")
            self._append_log("收到暂停请求：当前正在处理的文件完成后暂停")

    def _on_cancel(self):
        if not self.running or self.cancel_event.is_set():
            return
        self.cancel_event.set()
        self.pause_event.clear()
        self._paused_confirmed = False
        self.btn_pause.configure(state="disabled", text="暂停")
        self.btn_cancel.configure(state="disabled")
        self._update_total(self._total_done, self._total_all)
        self.status_var.set("正在取消…")
        self.detail_var.set("正在终止编码进程；已完成的结果会保留，下次可断点续传")
        self._append_log("收到取消指令，正在终止编码进程…")
        core.terminate_active()

    def _ui_paused(self, done_count, all_total, elapsed):
        if not self.running or not self.pause_event.is_set():
            return
        self._paused_confirmed = True
        if done_count is not None:
            self._total_done = max(0.0, float(done_count))
        if all_total:
            self._total_all = int(all_total)
        self._update_total(self._total_done, self._total_all)
        if self._total_all and abs(self._total_done - round(self._total_done)) > 1e-6:
            # 压缩包内部按阶段推进（如正在压缩第 n 张图），此时完成项是小数
            pct = int(100 * self._total_done / self._total_all)
            self.status_var.set(f"已暂停：总进度 {pct}%（正在处理第 {min(self._total_all, int(self._total_done) + 1)} / {self._total_all} 项），点「继续」恢复")
        else:
            self.status_var.set(f"已暂停：已完成 {int(round(self._total_done))} / {self._total_all} 项，点「继续」恢复")
        self.detail_var.set(f"当前正在处理的文件已安全收尾，所有已完成输出均已保留 · 已用 {fmt_secs(elapsed)} · 可点「继续」或「取消压缩」")

    def _ui_checking(self, checked, total):
        if not self.running or not total:
            return
        self.status_var.set(f"正在核对已有进度 {checked} / {total}…")
        self.detail_var.set("已完成的输出与上次判定未变小的文件会直接跳过，不会重新压缩")
        try:
            self.progress.set(min(0.999, checked / total))
            self._update_total(0, 0, "正在核对续传进度…")
        except Exception:  # noqa
            pass

    # --------------------------------------------------------------- 主流程
    def _on_primary(self):
        if self.running:
            return
        if not self.sources:
            messagebox.showinfo("提示", "请先添加要压缩的文件夹或文件。")
            return
        missing_src = []
        for s in self.sources:
            p = s["path"]
            if (s["kind"] == "folder" and not os.path.isdir(p)) or (s["kind"] in ("file", "archive") and not os.path.isfile(p)):
                missing_src.append(p)
        if missing_src:
            shown = "\n".join(missing_src[:5])
            if len(missing_src) > 5:
                shown += f"\n…（共 {len(missing_src)} 项）"
            msg = f"以下来源路径当前不可用（磁盘未连接或路径已改变）：\n{shown}\n\n请接回对应的磁盘/设备后重试，或移除这些条目。"
            self.status_var.set("未开始：来源路径不可用（磁盘未连接？）")
            self.detail_var.set("")
            self._append_log(f"错误：{len(missing_src)} 项来源路径当前不可用（磁盘未连接？）")
            messagebox.showerror("来源路径不可用", msg)
            return
        dest = self.dest_var.get().strip().strip('"')
        if not dest:
            messagebox.showinfo("提示", "请先选择输出文件夹位置。")
            return
        dest = os.path.normpath(os.path.abspath(dest))
        drive = os.path.splitdrive(dest)[0]
        if drive:
            root = drive + "\\"
            if not os.path.isdir(root):
                msg = f"输出位置所在磁盘 {root} 不存在或未连接：\n{dest}\n\n请接回该磁盘/设备后重试，或重新选择输出文件夹。"
                self.status_var.set(f"未开始：磁盘 {root} 不存在或未连接")
                self.detail_var.set("")
                self._append_log(f"错误：输出位置所在磁盘 {root} 不存在或未连接")
                messagebox.showerror("输出文件夹不可用", msg)
                return
        # P0-1：在创建输出目录/写任何文件之前校验输出根不会等于、落入或包含任一源文件夹
        try:
            check_output_overlap(dest, self.sources, bool(self.preserve_tree_var.get()))
        except OutputLayoutError as e:
            self.status_var.set("未开始：输出目录会写回源文件夹，已拒绝")
            self.detail_var.set("")
            self._append_log("错误：" + str(e).replace("\n", " "))
            messagebox.showerror("输出文件夹不可用", str(e))
            return
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError as e:
            msg = f"无法创建或访问输出文件夹：\n{dest}\n\n{e}"
            self.status_var.set("未开始：输出文件夹不可用")
            self._append_log("错误：" + msg.replace("\n", " "))
            messagebox.showerror("输出文件夹不可用", msg)
            return
        if not os.path.isdir(dest):
            messagebox.showerror("输出文件夹不可用", "目标不是文件夹。")
            return
        cwebp = find_tool("cwebp.exe")
        if not cwebp:
            messagebox.showerror("缺少组件", "找不到 cwebp.exe（应位于程序目录的 tools 文件夹）。")
            return
        gif2webp = find_tool("gif2webp.exe")
        self._on_workers_change(self.workers_var.get())
        self.output_dir = dest
        self.cancel_event.clear()
        self.pause_event.clear()
        self._paused_confirmed = False
        self.running = True
        self._last_ui = 0.0
        self._set_controls_running(True)
        self.btn_open.configure(state="disabled")
        self.progress.set(0)
        self._update_total(0, 0, "准备中…")
        self.status_var.set("正在扫描待处理文件…")
        self.detail_var.set("")
        self._append_log(f"开始：{len(self.sources)} 项来源 → {dest}（并行 {self.workers} 进程）")
        self._append_log("处理选项：" + self._options_hint_var.get())
        self._save_session()
        self._run_sources = [dict(s) for s in self.sources]
        self._run_dest = self.dest_var.get().strip().strip('"')
        self._run_workers = self.workers
        self._run_options = self._current_options()
        args = SimpleNamespace(
            cwebp=cwebp, gif2webp=gif2webp, dry_run=False, overwrite=False, keep_icc=False, no_sharp_yuv=False,
            jpg_quality=82, png_quality=85, effort=6, nl_level=60, nl_ratio=0.30,
            gif_mode="lossless", gif_quality=82, avif_quality=60, keep_larger=False, replace=False,
            include_subfolders=self._run_options["include_subfolders"],
            preserve_structure=self._run_options["preserve_tree"],
            process_archives=self._run_options["archive_mode"],
            sevenzip=find_tool("7z.exe"),
            max_extract_bytes=archives.DEFAULT_MAX_EXTRACT_BYTES,
            max_extract_ratio=archives.DEFAULT_MAX_EXTRACT_RATIO,
        )
        threading.Thread(target=self._worker, args=(args, dest, self.workers), daemon=True).start()

    def _ui_progress(self, snap):
        self.progress.set(snap["frac"])
        if "overall_done" in snap:
            self._update_total(snap["overall_done"], snap.get("all_total", 0))
        el = max(0.001, snap["elapsed"])
        line1 = f"正在处理 {snap['done']} / {snap['total']}：{snap['current']}"
        rate = snap["done"] / el
        if snap["phase"] == "copy":
            line1 = f"正在复制未压缩格式文件 {snap['done']} / {snap['total']}：{snap['current']}"
        line2 = (f"压缩成功 {snap['ok']} · 原样复制 {snap['copied']} · 未变小存原图 {snap['skip']} · 失败 {snap['err']} · {rate:.1f} 文件/s · "
                 f"{human_size(snap['src_bytes'] / el)}/s · 已用 {fmt_secs(el)}")
        if snap["done"] > 0:
            eta = (snap["total"] - snap["done"]) / max(rate, 1e-9)
            line2 += f" · 预计剩余 {fmt_secs(eta)}"
        self.status_var.set(line1)
        self.detail_var.set(line2)

    def _ui_archive_progress(self, snap):
        self.progress.set(snap["frac"])
        if "overall_done" in snap:
            self._update_total(snap["overall_done"], snap.get("all_total", 0))
        el = max(0.001, snap["elapsed"])
        stage = snap["stage"]
        if stage == "extract":
            what = "正在解压…"
        elif stage == "compress":
            what = f"正在压缩包内图片 {snap['sub_done']} / {snap['sub_total']} · {snap['current']}"
        elif stage == "pack":
            what = "正在重新打包并校验…"
        else:
            what = ""
        line1 = f"正在处理压缩包 {snap['archive_no']} / {snap['archive_count']}：{snap['archive_name']}"
        line2 = (f"{what} · 已完成重打包 {snap['arch_ok']} 个 · 保留原包 {snap['arch_same']} 个 · "
                 f"包内已压缩图片 {snap['img_ok']} 张 · 已用 {fmt_secs(el)}")
        self.status_var.set(line1)
        self.detail_var.set(line2)

    def _worker(self, args, dest, workers):
        t_start = time.time()
        run_paths = [norm_key(s["path"]) for s in getattr(self, "_run_sources", self.sources)]
        prev_job = self._job if isinstance(getattr(self, "_job", None), dict) else {}
        same_job = prev_job.get("dest") == norm_key(dest) and prev_job.get("source_paths") == run_paths
        layout_sig = {"app_version": APP_VERSION, "preserve_structure": bool(getattr(args, "preserve_structure", True)),
                      "include_subfolders": bool(getattr(args, "include_subfolders", True))}
        # ---------- 断点续传：内容摘要 + 元数据 + 参数/版本校验（旧记录缺失/失效即重做） ----------
        try:
            verified_files = validate_file_records(
                dict(prev_job.get("file_results") or {}) if same_job else {}, args,
                progress_cb=lambda c, t: self.after(0, self._ui_checking, c, t))
            verified_archives = {}
            failed_archive_fallbacks = {}
            for old in (dict(prev_job.get("archive_results") or {}) if same_job else {}).values():
                if isinstance(old, dict) and old.get("status") == "error" and old.get("src") and old.get("dst"):
                    failed_archive_fallbacks[norm_key(old["src"])] = old
                if not isinstance(old, dict) or old.get("schema") != archives.ARCHIVE_STATE_VERSION:
                    continue
                if old.get("status") not in ("archive-ok", "archive-unchanged") or old.get("signature") != layout_sig:
                    continue
                try:
                    src_f, out_f = old["src"], old["dst"]
                    ss, ds = os.stat(src_f), os.stat(out_f)
                    if (old.get("src_size") == ss.st_size and old.get("src_mtime_ns") == ss.st_mtime_ns
                            and old.get("dst_size") == ds.st_size and old.get("dst_mtime_ns") == ds.st_mtime_ns
                            and ds.st_mtime >= ss.st_mtime - 1 and archives.is_valid_archive(out_f)):
                        verified_archives[norm_key(src_f)] = old
                except (OSError, ValueError, TypeError, KeyError):
                    pass
            copies, tasks, fallbacks, archive_tasks = self.build_tasks(args, dest, verified_files, verified_archives)
        except Exception as e:  # noqa
            self.after(0, self._finish, {"fatal": str(e)})
            return

        done_comp = done_copy = done_orig = done_archives = 0
        rem_tasks, rem_copies, rem_archives = [], [], []
        completed_file_keys = set()
        for t in tasks:
            key = norm_key(t[1])
            rec = verified_files.get(key)
            orig_dst = fallbacks.get(os.path.normcase(t[2]))
            if (isinstance(rec, dict) and rec.get("kind") == "webp" and norm_key(t[2]) == norm_key(rec.get("out_path"))
                    and rec.get("orig_path") == orig_dst):
                done_comp += 1
                completed_file_keys.add(key)
            elif (isinstance(rec, dict) and rec.get("kind") == "orig" and norm_key(t[2]) == norm_key(rec.get("webp_path"))
                    and orig_dst == rec.get("out_path")):
                done_orig += 1
                completed_file_keys.add(key)
            else:
                rem_tasks.append(t)
        for t in copies:
            key = norm_key(t[1])
            rec = verified_files.get(key)
            if isinstance(rec, dict) and rec.get("kind") == "copy" and norm_key(t[2]) == norm_key(rec.get("out_path")):
                done_copy += 1
                completed_file_keys.add(key)
            else:
                rem_copies.append(t)
        for t in archive_tasks:
            key = norm_key(t[1])
            rec = verified_archives.get(key)
            if isinstance(rec, dict) and norm_key(t[2]) == norm_key(rec.get("dst")):
                done_archives += 1
            else:
                rem_archives.append(t)
        tasks, copies, archive_tasks = rem_tasks, rem_copies, rem_archives
        file_results = {k: verified_files[k] for k in completed_file_keys}
        archive_results = {norm_key(rec["dst"]): rec for rec in verified_archives.values()}
        job_data = {"dest": norm_key(dest), "source_paths": run_paths,
                    "skipped_larger": dict(prev_job.get("skipped_larger") or {}) if same_job else {},
                    "archive_results": archive_results, "file_results": file_results, "app_version": APP_VERSION}
        self._job = job_data
        done_existing = done_comp + done_copy + done_orig + done_archives
        pf_sec = time.time() - t_start

        # 清理上次中断遗留的隐藏临时文件（只扫本次涉及的目标目录）
        dst_dirs = ({os.path.dirname(t[2]) for t in tasks} | {os.path.dirname(t[2]) for t in copies}
                    | {os.path.dirname(t[2]) for t in archive_tasks})
        cleaned = cleanup_stale_temps(dst_dirs)
        if cleaned:
            self.after(0, lambda n=cleaned: self._append_log(f"已清理上次中断遗留的临时文件 {n} 个"))

        total = len(copies) + len(tasks) + len(archive_tasks)
        all_total = done_existing + total
        if total == 0:
            last_run = {"started_at": t_start, "updated_at": time.time(),
                        "status": "completed" if done_existing else "empty",
                        "all_total": all_total, "processed": done_existing,
                        "ok": 0, "copied": 0, "skip_larger": 0, "err": 0,
                        "done_existing": done_existing, "done_comp": done_comp,
                        "done_copy": done_copy, "done_orig": done_orig, "done_archives": done_archives,
                        "arch_ok": 0, "arch_same": 0, "arch_err": 0}
            self._save_run_progress(job_data, last_run)
            if done_existing:
                self.after(0, self._finish, {"all_done": True, "done_existing": done_existing, "done_comp": done_comp,
                                             "done_copy": done_copy, "done_orig": done_orig, "done_archives": done_archives})
            else:
                self.after(0, self._finish, {"fatal": "没有找到可处理的文件。"})
            return
        if done_existing:
            done_detail = f"压缩 {done_comp} · 原样复制 {done_copy} · 未变小原图 {done_orig}"
            if done_archives:
                done_detail += f" · 压缩包 {done_archives}"
            self.after(0, lambda de=done_existing, dd=done_detail: self._append_log(
                f"断点续传：跳过已完成 {de} 个（{dd}），本次剩余 {total} 个，并行 {workers} 进程（核对耗时 {pf_sec:.1f}s）"))
        else:
            todo = f"待压缩 {len(tasks)} · 原样复制 {len(copies)}"
            if archive_tasks:
                todo += f" · 压缩包 {len(archive_tasks)}"
            pf_text = f"（核对耗时 {pf_sec:.1f}s）"
            self.after(0, lambda: self._append_log(
                f"待处理 {total} 个任务（{todo}），并行 {workers} 进程{pf_text}"))
        self.after(0, lambda: self.progress.set(0))
        self.after(0, lambda de=done_existing, at=all_total: self._update_total(de, at))

        done = ok = skip_larger = err = copied = 0
        copied_bytes = 0
        skip_bytes = 0
        ok_src_bytes = 0
        ok_out_bytes = 0
        out_bytes = 0
        modes = {}
        errors = []
        cancelled = False
        last_flush = [0.0]
        arch_ok = arch_same = arch_err = arch_imgs_ok = arch_imgs_kept = 0
        arch_src_bytes = arch_out_bytes = 0
        arch_modes = {}

        def make_last_run(status):
            # 取消时可能有正在编码的进程被强制终止；这些未完成的文件不能算进总进度
            if status == "cancelled":
                finished_units = min(done, copied + ok + skip_larger + arch_ok + arch_same + arch_err)
            else:
                finished_units = done
            return {"started_at": t_start, "updated_at": time.time(), "status": status,
                    "all_total": all_total,
                    "processed": min(all_total, done_existing + finished_units),
                    "ok": ok, "copied": copied, "skip_larger": skip_larger, "err": err,
                    "done_existing": done_existing, "done_comp": done_comp,
                    "done_copy": done_copy, "done_orig": done_orig, "done_archives": done_archives,
                    "arch_ok": arch_ok, "arch_same": arch_same, "arch_err": arch_err,
                    "arch_imgs_ok": arch_imgs_ok, "arch_imgs_kept": arch_imgs_kept}

        def flush_progress(status="running", force=False):
            now = time.time()
            if not force and now - last_flush[0] < 3.0:
                return
            last_flush[0] = now
            self._save_run_progress(job_data, make_last_run(status))

        def wait_if_paused():
            """协作式暂停：不再派发新任务，等活动中的任务收尾后停住，直到继续或取消。"""
            if not self.pause_event.is_set():
                return self.cancel_event.is_set()
            self.after(0, self._ui_paused, done_existing + done, all_total, time.time() - t_start)
            flush_progress("paused", force=True)
            while self.pause_event.is_set() and not self.cancel_event.is_set():
                time.sleep(0.05)
            return self.cancel_event.is_set()

        conv_sig = conversion_signature(args)
        cp_sig = copy_signature(args)

        def record_file_result(kind, src_f, out_f, **extra):
            """写入可验证的续传记录：源/输出大小、mtime_ns、SHA-256、参数签名。失败仅导致下次重做。"""
            try:
                ss, so = os.stat(src_f), os.stat(out_f)
                if not stat.S_ISREG(ss.st_mode) or not stat.S_ISREG(so.st_mode):
                    raise OSError("not regular file")
                data = {
                    "schema": FILE_STATE_VERSION, "kind": kind, "src": src_f, "out_path": out_f,
                    "src_size": ss.st_size, "src_mtime_ns": ss.st_mtime_ns, "src_sha256": file_sha256(src_f),
                    "out_size": so.st_size, "out_mtime_ns": so.st_mtime_ns, "out_sha256": file_sha256(out_f),
                    "signature": dict(conv_sig if kind in ("webp", "orig") else cp_sig),
                    "app_version": APP_VERSION,
                }
                data.update(extra)
                file_results[norm_key(src_f)] = data
            except Exception:  # noqa
                file_results.pop(norm_key(src_f), None)

        # ---------- 阶段 1：原样复制（非压缩格式） ----------
        if copies and not self.cancel_event.is_set():
            copy_workers = min(8, max(2, workers))
            with cf.ThreadPoolExecutor(max_workers=copy_workers) as ex:
                it_c = iter(copies)
                pending_c = set()
                c_cancelled = False
                copy_exhausted = [False]

                def fill_c():
                    # 暂停/取消时不派发新复制任务；最多保持当前正在并行复制的数量，暂停时很快收尾
                    while (len(pending_c) < copy_workers and not self.cancel_event.is_set()
                           and not self.pause_event.is_set()):
                        try:
                            t = next(it_c)
                        except StopIteration:
                            copy_exhausted[0] = True
                            return
                        pending_c.add(ex.submit(copy_one, t))

                fill_c()
                while pending_c or (not copy_exhausted[0] and not self.cancel_event.is_set()):
                    if not pending_c:
                        # 所有在途复制已收尾；若仍暂停则在这里等待继续/取消，恢复后继续派发剩余复制
                        if wait_if_paused():
                            cancelled = True
                            break
                        fill_c()
                        if not pending_c:
                            if copy_exhausted[0] or self.cancel_event.is_set():
                                break
                        continue
                    done_c, pending_c = cf.wait(pending_c, return_when=cf.FIRST_COMPLETED)
                    if self.cancel_event.is_set() and not c_cancelled:
                        c_cancelled = True
                        for f in list(pending_c):
                            f.cancel()
                    for fut in done_c:
                        if fut.cancelled():
                            continue
                        rec = fut.result()
                        if rec["status"] == "copied":
                            copied += 1
                            copied_bytes += rec["out_bytes"]
                            out_bytes += rec["out_bytes"]
                            record_file_result("copy", rec["src"], rec["dst"])
                        elif not self.cancel_event.is_set():
                            err += 1
                            errors.append({"src": rec["src"], "err": rec["err"]})
                            file_results.pop(norm_key(rec["src"]), None)
                        done += 1
                        flush_progress()
                        now = time.time()
                        if now - self._last_ui >= 0.08 or done == total:
                            self._last_ui = now
                            snap = {"done": done, "total": total, "ok": ok, "copied": copied, "skip": skip_larger, "err": err,
                                    "current": os.path.basename(rec.get("src", "")), "elapsed": now - t_start,
                                    "frac": min(1.0, done / max(total, 1)), "src_bytes": ok_src_bytes + copied_bytes + skip_bytes, "phase": "copy",
                                    "overall_done": done_existing + done, "all_total": all_total}
                            self.after(0, self._ui_progress, snap)
                        if self.cancel_event.is_set():
                            cancelled = True
                            break
                    if not self.cancel_event.is_set() and not self.pause_event.is_set():
                        fill_c()
            if self.cancel_event.is_set():
                cancelled = True
        if not cancelled and wait_if_paused():
            cancelled = True

        # ---------- 阶段 2：压缩（进程池 / 线程调度子进程） ----------
        pending = set()
        it = iter(tasks)
        tasks_exhausted = [False]

        def submit_more(ex):
            # 暂停/取消时不再提交；队列只保留与并发数相同的在途任务，暂停等待时间可控
            while (len(pending) < max(1, workers) and not self.cancel_event.is_set()
                   and not self.pause_event.is_set()):
                try:
                    t = next(it)
                except StopIteration:
                    tasks_exhausted[0] = True
                    return
                pending.add(ex.submit(core.convert_one, t))

        if tasks and not self.cancel_event.is_set() and not cancelled:
            with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                submit_more(ex)
                while pending or (not tasks_exhausted[0] and not self.cancel_event.is_set() and not cancelled):
                    if not pending:
                        # 在途编码已收尾；暂停时在此阻塞，继续后派发剩余任务
                        if wait_if_paused():
                            cancelled = True
                            break
                        submit_more(ex)
                        if not pending:
                            if tasks_exhausted[0] or self.cancel_event.is_set():
                                break
                        continue
                    done_set, pending = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
                    if self.cancel_event.is_set() and not cancelled:
                        cancelled = True
                        for f in list(pending):
                            f.cancel()
                        core.terminate_active()
                    for fut in done_set:
                        if fut.cancelled():
                            continue
                        try:
                            rec = fut.result()
                        except Exception as e:  # noqa
                            err += 1
                            errors.append({"src": "(unknown)", "err": str(e)[:120]})
                            done += 1
                            continue
                        st = rec["status"]
                        if st == "ok":
                            ok += 1
                            out_bytes += rec["out_bytes"]
                            ok_src_bytes += rec["src_bytes"]
                            ok_out_bytes += rec["out_bytes"]
                            modes[rec["mode"]] = modes.get(rec["mode"], 0) + 1
                            record_file_result("webp", rec["src"], rec["dst"], webp_path=rec["dst"],
                                               orig_path=fallbacks.get(os.path.normcase(rec["dst"])))
                        elif st == "error":
                            file_results.pop(norm_key(rec["src"]), None)
                            if not cancelled:
                                err += 1
                                errors.append({"src": rec["src"], "err": rec["err"]})
                        else:
                            # 压缩后没变小（skip-larger 等）：把原图原样复制到输出目录，保证输出完整
                            orig_dst = fallbacks.get(os.path.normcase(rec["dst"])) if rec.get("dst") else None
                            if orig_dst:
                                crec = copy_one((0, rec["src"], orig_dst))
                                if crec["status"] == "copied":
                                    skip_larger += 1
                                    skip_bytes += rec["src_bytes"]
                                    out_bytes += crec["out_bytes"]
                                    modes["orig-copy"] = modes.get("orig-copy", 0) + 1
                                    record_file_result("orig", rec["src"], orig_dst, webp_path=rec["dst"], orig_path=orig_dst)
                                elif not cancelled:
                                    err += 1
                                    errors.append({"src": rec["src"], "err": "原图复制失败: " + str(crec.get("err", ""))[:120]})
                                    file_results.pop(norm_key(rec["src"]), None)
                            else:
                                skip_larger += 1
                                skip_bytes += rec["src_bytes"]
                                file_results.pop(norm_key(rec["src"]), None)
                        done += 1
                        flush_progress()
                        now = time.time()
                        if now - self._last_ui >= 0.08 or done == total:
                            self._last_ui = now
                            snap = {"done": done, "total": total, "ok": ok, "copied": copied, "skip": skip_larger, "err": err,
                                    "current": os.path.basename(rec.get("src", "")), "elapsed": now - t_start,
                                    "frac": min(1.0, done / max(total, 1)), "src_bytes": ok_src_bytes + copied_bytes + skip_bytes, "phase": "compress",
                                    "overall_done": done_existing + done, "all_total": all_total}
                            self.after(0, self._ui_progress, snap)
                    if not cancelled:
                        submit_more(ex)
        elif self.cancel_event.is_set():
            cancelled = True
        if not cancelled and wait_if_paused():
            cancelled = True

        # ---------- 阶段 3：压缩包（解压 → 压缩包内图片 → 重新打包） ----------
        if archive_tasks and not self.cancel_event.is_set() and not cancelled:
            arch_count = len(archive_tasks)
            for pos, (_a_idx, src_f, dst_f) in enumerate(archive_tasks, 1):
                if wait_if_paused():
                    cancelled = True
                    break
                if self.cancel_event.is_set():
                    cancelled = True
                    break
                archive_name = os.path.basename(src_f)
                done_before = done

                def _arc_progress(ev, _name=archive_name, _pos=pos, _done=done_before):
                    now = time.time()
                    stage = ev.get("stage", "")
                    # 解压/打包事件一定显示；包内逐张进度限制刷新频率
                    if stage == "compress" and now - self._last_ui < 0.08 and ev.get("done", 0) not in (0, ev.get("total", 0)):
                        return
                    self._last_ui = now
                    if stage == "extract":
                        weight = 0.04
                    elif stage == "compress":
                        weight = 0.10 + 0.76 * (ev.get("done", 0) / max(1, ev.get("total", 0)))
                    elif stage == "pack":
                        weight = 0.90
                    else:
                        weight = 0.99
                    snap = {
                        "frac": min(1.0, (_done + weight) / max(total, 1)), "elapsed": now - t_start,
                        "stage": stage, "archive_no": _pos, "archive_count": arch_count, "archive_name": _name,
                        "sub_done": ev.get("done", 0), "sub_total": ev.get("total", 0), "current": ev.get("current", ""),
                        "arch_ok": arch_ok, "arch_same": arch_same, "img_ok": arch_imgs_ok,
                        "overall_done": done_existing + _done + weight, "all_total": all_total,
                    }
                    self.after(0, self._ui_archive_progress, snap)

                rec = archives.process_archive(pos, src_f, dst_f, args, sevenzip=getattr(args, "sevenzip", None),
                                               cancel_event=self.cancel_event, progress_cb=_arc_progress, workers=workers,
                                               pause_event=self.pause_event,
                                               pause_cb=lambda: self.after(0, self._ui_paused, None, all_total, time.time() - t_start))
                st = rec.get("status", "error")
                arch_src_bytes += rec.get("src_bytes", 0)
                arch_out_bytes += rec.get("out_bytes", 0)
                arch_imgs_ok += rec.get("images_ok", 0)
                arch_imgs_kept += rec.get("images_kept", 0)
                for k_mode, n_mode in (rec.get("modes") or {}).items():
                    arch_modes[k_mode] = arch_modes.get(k_mode, 0) + n_mode
                if st == "archive-cancelled":
                    cancelled = True
                    break
                # P0-2：记录可验证的结果；只有 archive-ok / archive-unchanged 允许下次续传跳过
                try:
                    old_rec = failed_archive_fallbacks.get(norm_key(src_f))
                    out_path = rec.get("dst") or dst_f
                    ss = os.stat(src_f)
                    try:
                        ds = os.stat(out_path)
                        dst_size, dst_mtime_ns = ds.st_size, ds.st_mtime_ns
                    except OSError:
                        dst_size, dst_mtime_ns = 0, 0
                    # 旧记录若是一次失败回退生成的 .rar 副本，而本次已成功转换为 ZIP，则清掉旧回退副本
                    if (st == "archive-ok" and isinstance(old_rec, dict) and old_rec.get("status") == "error"):
                        stale = old_rec.get("dst")
                        if (stale and norm_key(stale) != norm_key(dst_f)
                                and stale.lower().endswith(".rar")
                                and norm_key(os.path.dirname(stale)) == norm_key(os.path.dirname(dst_f))):
                            try:
                                os.remove(stale)
                            except OSError:
                                pass
                    archive_results[norm_key(dst_f)] = {
                        "schema": archives.ARCHIVE_STATE_VERSION, "status": st,
                        "app_version": APP_VERSION, "signature": dict(layout_sig),
                        "src": src_f, "dst": out_path, "src_size": ss.st_size, "src_mtime_ns": ss.st_mtime_ns,
                        "dst_size": dst_size, "dst_mtime_ns": dst_mtime_ns,
                        "output_ext": rec.get("output_ext", ""), "mode": rec.get("mode", ""),
                        "err": (rec.get("err") or "")[:240],
                    }
                except OSError:
                    archive_results.pop(norm_key(dst_f), None)
                if st == "archive-ok":
                    arch_ok += 1
                    out_bytes += rec.get("out_bytes", 0)
                    if rec.get("ext") == ".rar":
                        self.after(0, lambda r=rec: self._append_log(
                            f"RAR 已解压、压缩图片并重新打包为 ZIP：{os.path.basename(r['src'])} → {os.path.basename(r['dst'])}"
                            f"（{human_size(r['src_bytes'])} → {human_size(r['out_bytes'])}，包内压缩图片 {r.get('images_ok', 0)} 张，"
                            f"保留原图 {r.get('images_kept', 0)} 张）"))
                    else:
                        self.after(0, lambda r=rec: self._append_log(
                            f"压缩包已重新打包：{os.path.basename(r['src'])}（{human_size(r['src_bytes'])} → {human_size(r['out_bytes'])}，"
                            f"包内压缩图片 {r.get('images_ok', 0)} 张，保留原图 {r.get('images_kept', 0)} 张）"))
                elif st == "archive-unchanged":
                    arch_same += 1
                    out_bytes += rec.get("out_bytes", 0)
                    self.after(0, lambda r=rec: self._append_log(
                        f"压缩包保留原样：{os.path.basename(r['src'])}（重打包未变小或没有可收益的图片，已原样复制到输出目录；"
                        f"包内压缩 {r.get('images_ok', 0)} 张）"))
                else:
                    arch_err += 1
                    err += 1
                    errors.append({"src": rec.get("src", src_f), "err": rec.get("err", "压缩包处理失败")})
                for ie in rec.get("errors") or []:
                    err += 1
                    errors.append({"src": os.path.join(rec.get("src", ""), str(ie.get("src", ""))), "err": str(ie.get("err", ""))})
                done += 1
                flush_progress()
                now = time.time()
                self._last_ui = now
                snap = {
                    "frac": min(1.0, done / max(total, 1)), "elapsed": now - t_start, "stage": "done",
                    "archive_no": pos, "archive_count": arch_count, "archive_name": archive_name,
                    "sub_done": 0, "sub_total": 0, "current": "",
                    "arch_ok": arch_ok, "arch_same": arch_same, "img_ok": arch_imgs_ok,
                    "overall_done": done_existing + done, "all_total": all_total,
                }
                self.after(0, self._ui_archive_progress, snap)

        elapsed = time.time() - t_start
        flush_progress("cancelled" if cancelled else "completed", force=True)
        processed_new = min(done, copied + ok + skip_larger + arch_ok + arch_same + arch_err) if cancelled else done
        result = {"total": total, "processed_new": processed_new, "ok": ok, "copied": copied, "copied_bytes": copied_bytes, "skip_larger": skip_larger,
                  "skip_bytes": skip_bytes, "err": err,
                  "errors": errors[:8], "elapsed": elapsed, "out_bytes": out_bytes, "ok_src_bytes": ok_src_bytes,
                  "ok_out_bytes": ok_out_bytes, "modes": modes, "cancelled": cancelled,
                  "done_existing": done_existing, "done_comp": done_comp, "done_copy": done_copy, "done_orig": done_orig,
                  "done_archives": done_archives, "all_total": all_total,
                  "arch_ok": arch_ok, "arch_same": arch_same, "arch_err": arch_err, "arch_imgs_ok": arch_imgs_ok,
                  "arch_imgs_kept": arch_imgs_kept, "arch_src_bytes": arch_src_bytes, "arch_out_bytes": arch_out_bytes,
                  "arch_modes": arch_modes}
        self.after(0, self._finish, result)

    def _finish(self, res):
        self.running = False
        self.pause_event.clear()
        self._paused_confirmed = False
        self._set_controls_running(False)
        if res.get("fatal"):
            self.progress.set(0)
            self._update_total(0, 0, "未开始")
            self.status_var.set("未开始：" + res["fatal"])
            self.detail_var.set("")
            self._append_log("错误：" + res["fatal"])
            messagebox.showerror("提示", res["fatal"])
            return
        if res.get("all_done"):
            de = res["done_existing"]
            self.progress.set(1.0)
            self._update_total(de, de)
            self.status_var.set(f"全部已完成：{de} 个输出已存在（断点续传），无需重新处理")
            self.detail_var.set("进度已保存；如需强制重压，可清空输出文件夹后重试")
            done_detail = (f"压缩 {res['done_comp']} · 原样复制 {res['done_copy']} · "
                           f"未变小原图 {res.get('done_orig', 0)}")
            if res.get("done_archives"):
                done_detail += f" · 压缩包 {res['done_archives']}"
            msg = f"断点续传：已完成 {de} 个（{done_detail}），无需重新处理"
            self._append_log(msg)
            if os.path.isdir(self.output_dir):
                self.btn_open.configure(state="normal")
            return
        ok = res["ok"]
        copied = res["copied"]
        skip_larger = res["skip_larger"]
        total = res["total"]
        el = res["elapsed"]
        skip_b = res.get("skip_bytes", 0)
        arch_ok = res.get("arch_ok", 0)
        arch_same = res.get("arch_same", 0)
        arch_err = res.get("arch_err", 0)
        arch_done = arch_ok + arch_same + arch_err
        total_in = res["ok_src_bytes"] + res["copied_bytes"] + skip_b + res.get("arch_src_bytes", 0)
        total_out = res["ok_out_bytes"] + res["copied_bytes"] + skip_b + res.get("arch_out_bytes", 0)
        if res["cancelled"]:
            overall_done = res.get("done_existing", 0) + res.get("processed_new", ok + copied + skip_larger + arch_done)
            self._update_total(overall_done, res.get("all_total", overall_done))
            extra = f" · 未变小存原图 {skip_larger}" if skip_larger else ""
            arch_extra = f" · 压缩包 {arch_done}" if arch_done else ""
            self.status_var.set(f"已取消：已完成 {ok + copied + skip_larger + arch_done} / {total}（压缩 {ok} · 复制 {copied}{extra}{arch_extra}）")
            self.detail_var.set(f"输出 {human_size(res['out_bytes'])} · 用时 {fmt_secs(el)} · 进度已保存，下次自动续传")
            self._append_log(f"已取消：压缩 {ok} · 复制 {copied} · 压缩包 {arch_done} / 共 {total}，输出 {human_size(res['out_bytes'])}，用时 {fmt_secs(el)}")
            self._append_log("进度已保存：下次打开会自动恢复任务，点「开始压缩」即可直接续传")
        else:
            pct = (1 - total_out / total_in) * 100 if total_in else 0.0
            self.progress.set(1.0)
            self._update_total(res.get("all_total", total), res.get("all_total", total))
            msg = f"完成：压缩成功 {ok} 张"
            if arch_ok:
                msg += f" · 压缩包重打包 {arch_ok} 个"
                if res.get("arch_imgs_ok"):
                    msg += f"（包内压缩图片 {res['arch_imgs_ok']} 张）"
            if arch_same:
                msg += f" · 压缩包保留原样 {arch_same} 个（重新打包未变小）"
            if copied:
                msg += f" · 原样复制 {copied} 个"
            if skip_larger:
                msg += f" · 未变小存原图 {skip_larger} 张"
            if res.get("done_existing"):
                msg += f" · 已存在跳过 {res['done_existing']} 个（续传）"
            if res["err"]:
                msg += f" · 失败 {res['err']} 个"
            self.status_var.set(msg)
            change = f"-{pct:.1f}%" if pct >= 0 else f"+{abs(pct):.1f}%"
            detail = (f"{human_size(total_in)} → {human_size(total_out)}（{change}）· "
                      f"用时 {fmt_secs(el)}（{(ok + copied + skip_larger + arch_done) / max(el, 0.001):.1f} 文件/s）")
            self.detail_var.set(detail)
            self._append_log(msg)
            self._append_log(detail)
            if res["modes"]:
                self._append_log("编码模式：" + "，".join(f"{k}×{v}" for k, v in sorted(res["modes"].items())))
            if res.get("arch_modes"):
                self._append_log("压缩包内编码模式：" + "，".join(f"{k}×{v}" for k, v in sorted(res["arch_modes"].items())))
            for e in res["errors"]:
                self._append_log(f"失败：{os.path.basename(e['src'])} — {e['err']}")
        if os.path.isdir(self.output_dir):
            self.btn_open.configure(state="normal")

    def _open_output(self):
        if self.output_dir and os.path.isdir(self.output_dir):
            try:
                os.startfile(self.output_dir)
            except Exception as e:  # noqa
                self._append_log(f"无法打开输出文件夹：{e}")

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno("正在压缩", "压缩仍在进行，确定退出吗？\n未完成的文件不会写入输出文件夹；已完成文件会保留，下次自动续传。"):
                return
            self.cancel_event.set()
            self.pause_event.clear()
            core.terminate_active()
        if self._drop_hook is not None:
            try:
                self._drop_hook.uninstall()
            except Exception:  # noqa
                pass
            self._drop_hook = None
        try:
            self._save_session()
        except Exception:  # noqa
            pass
        self.destroy()


def main():
    try:
        app = App()
        app.mainloop()
    except BaseException:
        # 可选诊断：设置 WEBP_FORGE_ERROR_LOG 时把启动/运行异常写入文件
        err_path = os.environ.get("WEBP_FORGE_ERROR_LOG", "").strip()
        if err_path:
            try:
                import traceback
                with open(err_path, "w", encoding="utf-8") as f:
                    f.write(traceback.format_exc())
            except Exception:  # noqa
                pass
        raise


if __name__ == "__main__":
    main()
