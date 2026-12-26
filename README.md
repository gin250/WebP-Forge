# WebP Forge

**A focused, benchmark-tuned batch WebP compressor for Windows.**

Add folders or files (or simply drag them into the window), pick an output folder, press **Start** — WebP Forge shrinks your image library with fixed, sensible settings, never touches your originals, and stays out of your way while it works.

> 中文说明见文末 [中文简介](#中文简介)。界面目前为中文。

---

## Features

- **Folders or files, multi-select or drag-and-drop** — pick several folders at once in the native Windows dialog (Ctrl/Shift), select many files, or drag files and folders from Explorer straight onto the window. Drag-and-drop uses tkinterdnd2's native tkdnd backend (OLE2); dropping a parent folder later merges any already-listed children so nothing is processed twice.
- **Scan & output options (v1.7)** —
  - **包括子文件夹 / Include subfolders**: on by default. When off, only the top level of each selected folder is processed.
  - **保留目录结构 / Keep directory structure**: on by default. When off, all outputs from folder sources go directly into the output folder; name collisions get ` (2)`, ` (3)`… suffixes. (Standalone files are always written directly to the output folder.) Original-file fallback copies for images that would not shrink follow the same rules.
- **Optional automatic archive pipeline (ZIP / 7Z / RAR→ZIP, v1.9)** — tick **自动解压压缩包并重新打包** and every added `.zip`, `.7z`, `.rar` / `.RAR` (including archives found inside selected folders) is extracted into an isolated temp folder, every image inside is compressed with the same fixed presets, and the result is repacked. `.zip` stays `.zip`, `.7z` stays `.7z`, and **RAR/RAR5 is always repacked as a genuine `.zip`** (even when the ZIP is not smaller or no image shrank). Non-image files are kept byte-for-byte, images that would not shrink stay their original bytes, internal sub-folders and empty folders are preserved, and name clashes (e.g. an existing `a.webp`, or an archive directory named `a.webp/`) are resolved with ` (2)`, ` (3)`… Images inside one archive are encoded in parallel using the app's worker count. Only rebuilt output archives are written; the original archive is never modified. For same-format ZIP/7Z, if repacking does not make the archive smaller (or no image shrank), the original archive is copied unchanged. Output layout: `album.zip → <output>\album.zip`, `album.rar → <output>\album.zip`, `photos\set\album.7z → <output>\photos\set\album.7z`.
- **Fixed presets tuned on real data** (200-image benchmark):

  | Input | What happens |
  |---|---|
  | JPG / JPEG / TIFF | `cwebp -q 82 -m 6 -sharp_yuv`, metadata stripped |
  | PNG | `cwebp -q 85`; if the result is still > 30% of the original (dense screentone/noise), it also tries `-near_lossless 60` and keeps the smaller one |
  | GIF | `gif2webp` **lossless** with `-min_size`: pixel-identical, timing and loop preserved, duplicate frames merged |
  | BMP | Decoded to a temporary PNG, then the PNG preset |
  | JPG / PNG / TIFF / BMP that would get **bigger** as WebP | Compressed result is discarded and the **original file is copied as-is** (same name/extension, `name (2).jpg` on collision) — the output folder stays a complete replacement for the source |
  | Anything else (incl. existing `.webp`) | Copied to the output **as-is**, byte for byte — nothing is lost |

- **Safe by default** — originals are never modified or deleted; if an image wouldn't get smaller as WebP, the original is copied to the output as-is (so the output folder is a complete replacement for the source); a name collision (e.g. `a.jpg` + existing `a.webp`) is resolved by naming the converted file `a (2).webp`.
- **Safe archive handling (v1.9 hardened)** — archives are only unpacked into a private random-named temp work folder which is cleaned up afterwards. ZIP entries are preflighted for absolute / `..` paths, drive letters, symlink mode, entry count/depth and declared size, then checked again while streaming CRC-verified bytes. After 7Z/RAR extraction every path is checked against the real extraction root, and symlinks / Windows reparse points / junctions / non-regular files are rejected. Extraction is limited to **32 GiB and 1000× the original archive size** (with a 256 MiB allowance for tiny high-ratio archives; constants `DEFAULT_MAX_EXTRACT_BYTES`, `DEFAULT_MAX_EXTRACT_RATIO`, overridable through `args.max_extract_bytes` / `args.max_extract_ratio`, 0 disables). Oversize/bomb, corrupt, encrypted or unsafe archives are reported and fall back to an untouched copy of the original (`<stem>.rar` keeps its `.rar` extension; it is never disguised as `.zip`). Archives nested inside archives are treated as ordinary files.
- **Fast without freezing your PC** — parallel encoder processes (default: CPU threads − 2, adjustable 1–N in the app), all running at *below-normal* priority. Idle cores are fully used; foreground apps still win.
- **Total progress + Pause/Continue + Cancel (v1.8, improved v1.9)** — the **总进度 / Total progress** bar shows `completed / total items · percent · state`, including resumed outputs and fractional progress inside ZIP/7Z/RAR jobs; a thinner **当前阶段 / Current stage** bar tracks the active phase. Start is locked during a run; separate **暂停 / Pause** and **取消压缩 / Cancel** buttons are enabled. Pause stops dispatching new copies/images; in-flight items finish safely, then progress freezes and completed outputs remain. **继续 / Continue** resumes without redoing work. Cancel works while running or paused; active encoders are terminated and never counted as completed. Inside archives, ZIP chunk reads/writes check pause/cancel at every block. A long 7-Zip extraction, compression or integrity test is killed promptly on Cancel; on Pause the external 7-Zip stage is stopped, its partial output discarded, and that stage restarts automatically after Continue. Completed images within an archive are kept across pause. Temporary folders are removed on cancel/error/exit.
- **Never silently overwrite existing outputs (v1.10)** — every newly planned destination is checked against both in-run reservations and actual disk entries (files, directories, links). Existing `a.webp`, fallback original `a.jpg`, plain-copy files, and archive outputs are left untouched; new results automatically use `a (2).webp`, `a (3).webp`, … The same no-clobber rule is enforced at write time with non-overwriting renames and GUI tasks call encoders with `overwrite=False`. Only an output path owned by a verified session record may be reused (and then it is skipped, not rewritten). Archive copies/final publishes also choose a fresh numbered name on a race instead of replacing an existing file.
- **Content-verified resume (v1.10)** — before skipping any compression/fallback/copy task, WebP Forge re-hashes both source and output with SHA-256 and compares stored source/output size, nanosecond mtime, output digest, conversion parameters, encoder fingerprints, layout options, and application version. A valid WebP from another picture, an altered output, a changed source with older mtime, a different quality setting, or a different program version all fail validation and are reprocessed into a new numbered path while the existing output stays untouched. Records are written only after successful output; a crash/cancel/failure cannot mark unfinished work as done. Archive outputs keep their v1.9 signed result records (schema v2 includes app version/layout signature).
- **Single-file exe, no install, no network** — everything (encoders, 7-Zip and tkdnd included) is bundled in one self-contained executable.

> Note on GPU: WebP encoding via libwebp is CPU-only; there is no GPU encoding path, so the app deliberately uses none. Performance comes from multi-process CPU parallelism.

---

## Download & use

1. Download **`WebP-Forge-v1.10.0.exe`** from this fork's [v1.10.0 Release](https://github.com/gin250/WebP-Forge/releases/tag/v1.10.0) (or build it yourself with the command below). Upstream [fengziX releases](https://github.com/fengziX/WebP-Forge/releases/latest) do not include the v1.7–v1.10 fork additions.
2. Double-click it (Windows 10/11, 64-bit). The first launch takes 1–3 seconds to unpack.
   The exe is unsigned, so SmartScreen may show *"Windows protected your PC"* → **More info → Run anyway**.
3. Add or drag in folders/files/ZIP/7Z/RAR → pick your options and output folder → **Start**. Drag files into the window content, and do not run the app elevated when dragging from a normal Explorer.

During a run you get total + current-stage progress, speed, ETA and a log. **Pause/Continue** freezes dispatch and resumes; **Cancel** stops active work; completed files stay valid and the next Start resumes automatically.

---

## Command line (optional)

The GUI is built on a single-file CLI with the same defaults:

```powershell
# mirror a folder tree into a separate output folder (originals untouched)
python convert_to_webp.py --src "D:\pictures" --out "D:\pictures_webp" --workers 12

# convert in place: delete the original only after a smaller, valid output is written
python convert_to_webp.py --src "D:\pictures" --replace --workers 12
```

Useful options: `--jpg-quality 85`, `--png-quality 90`, `--effort 4` (faster), `--keep-icc`,
`--gif-mode mixed|lossy|avif|skip` (GIF experiments: `mixed` is lossy WebP, `avif` writes animated AVIF and is much smaller but needs a player that supports it).

> The v1.7–v1.10 features (include subfolders, keep directory structure, ZIP/7Z/RAR archive pipeline, drag-and-drop, total progress and pause/continue/cancel, no-overwrite planning and digest-verified resume) live in the GUI. The CLI keeps its original recursive-mirror behaviour.

---

## Run from source

Requires **Python 3.10+** (tested on 3.14) on Windows x64.

```powershell
pip install -r requirements.txt
python scripts/fetch_tools.py     # downloads official cwebp.exe + gif2webp.exe + 7z.exe + 7z.dll into tools/
python webp_gui.py
```

`fetch_tools.py` pulls the official Windows x64 zip from Google's libwebp release storage (only the two encoder tools are extracted), then downloads the official **7-Zip 26.06 x64** package from 7-zip.org. Both the bootstrap `7zr.exe` and the 26.06 installer are verified against pinned SHA-256 values before execution/extraction (the installer digest matches GitHub's official release asset). It extracts `7z.exe`, the full `7z.dll` (with RAR/RAR5 decoders) and `7zip-License.txt` into `tools/`; it never installs 7-Zip system-wide. `.zip` works without 7-Zip, `.7z` and `.rar` need both `7z.exe` and `7z.dll`. Binaries are not committed to this repo.

Drag-and-drop uses **tkinterdnd2** (its native tkdnd backend, OLE2 `IDropTarget` on Windows). This is required because CustomTkinter's interface is made of many child windows; the older `WM_DROPFILES` method only registered the Tk root and could miss real Explorer drops over controls. `win_drag_drop.py` remains only as a dependency-free fallback when tkinterdnd2 is unavailable. `requirements.txt` lists `pillow`, `customtkinter` and `tkinterdnd2`.

## Build the single exe

```powershell
pip install pyinstaller pillow customtkinter tkinterdnd2
python scripts/fetch_tools.py
pyinstaller --noconfirm --clean --onefile --console --hide-console hide-early --name "WebP-Forge" --icon app_icon.ico ^
  --collect-all customtkinter --collect-all tkinterdnd2 --add-data "tools;tools" --add-data "app_icon.ico;." ^
  --hidden-import PIL.Image --hidden-import PIL.PngImagePlugin webp_gui.py
```

The result is `dist/WebP-Forge.exe`. `tools/` contains `cwebp.exe`, `gif2webp.exe`, `7z.exe`, `7z.dll` and `7zip-License.txt`; all are bundled by `--add-data "tools;tools"` (the upstream license requires reproducing its notice in binary redistributions). `--console --hide-console hide-early` hides the console immediately while avoiding overlay-hook crashes seen with the `--windowed` bootloader on some systems. (Encoders and 7-Zip run at below-normal priority without console windows.) If a one-file build is copied into a folder whose path contains non-ASCII characters and fails with "Could not create temporary directory", copy it to an ASCII-only path such as `%LOCALAPPDATA%\Programs\WebP-Forge\`.

---

## Project layout

```
webp_gui.py             Windows GUI (CustomTkinter, Chinese UI)
convert_to_webp.py      converter core + CLI (cwebp / gif2webp / Pillow for BMP)
archive_pipeline.py     safe ZIP / 7Z / RAR→ZIP extract → parallel compress images → repack pipeline
win_folder_dialog.py    native multi-select folder dialog (Windows COM, pure ctypes)
win_drag_drop.py        legacy WM_DROPFILES fallback (primary drag-drop is tkinterdnd2/tkdnd)
scripts/fetch_tools.py  downloads official libwebp + hash-pinned 7-Zip 26.06 (7z.exe, 7z.dll)
tests/test_features.py  regression tests (options, drag-drop helpers, archive pipeline)
requirements.txt        runtime Python dependencies for running from source
app_icon.ico            application icon
LICENSE                 MIT
```

`tools/` is created by `fetch_tools.py` and ignored by git.

---

## Notes & limitations

- If an external drive is disconnected or a saved source path is missing, the app keeps the saved task, marks unavailable sources in the list, and tells you exactly which source path or which drive (`X:\`) is missing instead of showing a raw `WinError 3`.
- Output-layout guard: the destination may not equal, be inside, or be the parent/ancestor of a selected folder source when the effective output root would overlap it. Example: source `D:\pics` with destination `D:\` is rejected before any directory or file is written.
- Windows 10/11 x64 only; the UI text is currently Chinese.
- Archive auto-processing supports `.zip`, `.7z`, and `.rar` (RAR4/RAR5 extraction through official 7-Zip 26.06; output is always `.zip`). RAR is never created by WebP Forge. TAR/other containers, password-protected, or multi-volume archives are not processed automatically; they are logged as errors and fall back to the untouched original. `.7z`/`.rar` need both `tools/7z.exe` and `tools/7z.dll` from `fetch_tools.py` / the bundled exe.
- Archive extraction limits default to 32 GiB and 1000× original size with a 256 MiB minimum allowance; they are safety ceilings for untrusted archives, not a promise that a 32 GiB archive fits your disk. Free working space on the system temp drive should exceed the extracted size. To raise/lower limits programmatically use `args.max_extract_bytes` and `args.max_extract_ratio` (0 disables that limit). Images inside an archive are compressed in parallel with the same worker count as ordinary images.
- EXIF orientation is not applied (metadata is stripped) — rotate photos with orientation ≠ 1 beforehand.
- TIFF is routed through cwebp but wasn't present in the test library; 16-bit PNG / multi-page TIFF are untested.
- Upgrading from v1.6.1 or earlier: re-run the same task once — for any images that didn't shrink, the original will be copied to the output folder at that time (source files must still be in place).
- Upgrading from v1.8.0: archive resume now uses verified per-task result records. Existing archive outputs without a record are deliberately reprocessed once; failed fallback copies are retried on the next Start. Checkpoints and image conversions from v1.8 remain valid. The older `tools/7za.exe` is replaced by `7z.exe` + `7z.dll`; re-run `fetch_tools.py` or use the v1.9 exe.
- Upgrading from v1.9.0 or earlier: those versions did not store per-file SHA-256 records, so existing outputs are treated as not verifiable. They are kept untouched, not overwritten; on the first v1.10 run their sources are reprocessed and results get ` (2)` names. Outputs from earlier v1.9 archive records (schema v1) are also reprocessed once under schema v2. After that, verified resume works normally. To avoid duplicate names, start with an empty output folder or remove obsolete outputs yourself; WebP Forge never deletes user files automatically.
- Third-party components: [libwebp](https://developers.google.com/speed/webp/) (`cwebp`, `gif2webp`; BSD-3-Clause), [7-Zip](https://www.7-zip.org/) 26.06 (`7z.exe`, `7z.dll`; GNU LGPL-2.1-or-later with unRAR restriction in the DLL; full license in `tools/7zip-License.txt` and embedded in the exe), [tkinterdnd2](https://pypi.org/project/tkinterdnd2/) / tkdnd (MIT / permissive), CustomTkinter (MIT), Pillow (HPND), PyInstaller bootloader (GPL-2.0 with bundling exception). See [LICENSE](LICENSE) for the bundled component notices.

## License

[MIT](LICENSE)

---

## 中文简介

- **v1.10.0** 基于上游 v1.6.2 + v1.7–v1.9 扩展，修复两个高风险缺陷：**已有输出文件不再被静默覆盖**、**续传必须通过源/输出 SHA-256 等内容校验**；同时保留 v1.9 的审查修复及 **RAR/RAR5 → 压缩图片 → ZIP**。从本 fork 的 [v1.10.0 Release](https://github.com/gin250/WebP-Forge/releases/tag/v1.10.0) 下载 `WebP-Forge-v1.10.0.exe`，或按下文自行构建；上游 Releases 不包含这些扩展。Windows 10/11 64 位，未签名程序 SmartScreen 选「更多信息 → 仍要运行」。
- **添加方式**：「添加文件夹」支持系统原生多选（Ctrl/Shift）；「添加文件」支持多选；也可以直接把一个或多个文件/文件夹从资源管理器拖到窗口内容区域。拖放使用 tkinterdnd2 的原生 tkdnd（Windows OLE2）后端，v1.10 exe 已内置；从源码运行需 `pip install -r requirements.txt`。启动后日志会显示「拖放已就绪」。从普通权限的资源管理器拖入时不要以管理员身份运行本程序。
- **处理选项（界面第二行）**：
  - ☑ **包括子文件夹**：默认开启；取消后只处理所选文件夹最顶层，不进入任何子文件夹。
  - ☑ **保留目录结构**：默认开启，输出为 `输出目录\所选文件夹名\原始相对路径`；取消后所有结果平铺到输出目录根下，重名自动追加 ` (2)`、` (3)`…（扩展名保持不变），未变小原图的回退副本同样遵循此规则。
  - ☐ **自动解压压缩包并重新打包（ZIP / 7Z；RAR→ZIP）**：默认关闭；开启后支持 `.zip`、`.7z`、`.rar`/`.RAR`（含大小写扩展名），压缩包可单独拖入，也可位于所选文件夹中。程序在隔离的随机临时目录解压 → 用同样的固定规则压缩包内图片 → 重新打包，只把新压缩包写到输出目录。**ZIP 保持 ZIP、7Z 保持 7Z；RAR/RAR5 始终产出真正的新 ZIP**，即使重打包后的 ZIP 没有比原 RAR 小、或包内没有图片变小，也照常输出 ZIP，不丢原图。原压缩包永不改动。包内非图片文件字节不变，没变小的图片保留原图，子目录（含空目录）保留；已有 `a.webp`（包括同名目录）与 `a.jpg` 转换结果重名时原内容保留，转换结果自动改名 `a (2).webp`。同一压缩包内多张图片按界面设定的并行数同时压缩。同格式 ZIP/7Z 若重打包没变小或没有图片缩小，则原样复制原压缩包到输出目录；RAR 转换失败时原 RAR 以 `.rar` 回退副本保留，绝不会把 RAR 字节伪装成 `.zip`。示例：`album.zip → 输出目录\album.zip`、`album.rar → 输出目录\album.zip`、`photos\set\album.7z → 输出目录\photos\set\album.7z`。不会递归处理“压缩包里的压缩包”。
- 固定规则：JPG/JPEG/TIFF → q82；PNG → q85（有损不划算时自动改用 near-lossless 60 取更小者）；GIF → 无损动图 WebP（保留时长与循环）；BMP → q85；其他格式（含已有 `.webp`）原样复制到输出目录；支持的图片若压缩后反而没变小，则把原图原样复制到输出目录（保持原名/扩展名），不丢图。
- 原文件永不修改；压缩后没变小的原图会被原样复制到输出目录（输出目录可完整替代源目录，压缩完可放心删除待压缩）；同名冲突时原文件保留原名，转换结果自动加 `(2)`。
- 并行进程数可在界面 1–CPU 线程数之间调整（默认 CPU−2，低优先级运行，不卡前台）。
- **总进度条 + 暂停/继续 + 取消按钮（v1.8，v1.9 加固）**：上方粗条为「总进度」，右侧显示如 `6 / 16 项 · 37% · 已暂停`，包含续传已完成项和压缩包内部阶段进度；下方细条为「当前阶段」。运行时「开始压缩」锁定，「暂停/继续」「取消压缩」独立可用。暂停不再派发新任务，正在处理的文件/图片安全收尾；点继续从断点接着做。压缩包内 ZIP 读写按块检查暂停/取消；耗时的 7-Zip 解压、打包或完整性测试会立即被取消终止；暂停时会停止外部 7-Zip 阶段并丢弃该阶段半成品，继续后自动重跑该阶段，已完成的图片不重做。暂停中可直接取消；正在编码但被中断的任务不会计入已完成，也不留半成品；下次开始按断点续传补齐。
- **安全与续传（v1.9，v1.10 增强）**：
  - 输出目录校验覆盖“保留目录结构/平铺”的真实输出根；输出根等于、位于或包含任何源文件夹时，在创建输出目录、写任何文件之前拒绝。例如源 `D:\pics`、输出选 `D:\` 会被拒绝。
  - 解压默认上限 32 GiB、原包体积 1000 倍（小包至少允许 256 MiB；可通过程序参数 `max_extract_bytes` / `max_extract_ratio` 调整，0 关闭对应限制）。ZIP 写盘前预检声明大小、路径、符号链接、条目数与深度，读写时按 1 MiB 分块复核实际大小/CRC；7Z/RAR 解压后统一校验真实路径、符号链接/Windows 重解析点/目录联接、普通文件类型、总字节、条目数与深度。超限、损坏、加密或不安全的包记录错误并回退原包。请确保系统临时盘有足够空间。
  - **压缩包续传不再只看目标是不是合法压缩包**。会话为每个压缩包记录 `archive-ok` / `archive-unchanged` / `error`、源与目标的大小/高精度修改时间。只有 `archive-ok` 或确认无收益的 `archive-unchanged` 且源/目标元数据完全匹配才跳过；`error`（包括失败回退副本、当时缺少 7-Zip）下次必定重试；没有记录的目标（旧模式原样复制的 ZIP、旧版本遗留输出）也先重跑一次，不会被误判完成。源压缩包改变后自动重做。
  - 会话恢复保留处理选项、压缩包来源与结果；切换「包括子文件夹/自动解压」时当前不可访问的离线来源原样保留，不再被清掉。
- **不覆盖已有输出（v1.10）**：任务规划同时检查本次内存占位和磁盘中真实存在的文件、目录、链接。输出目录中已有 `a.webp`、原图回退名 `a.jpg`、普通复制同名文件或同名压缩包时，原文件保持原样，新结果自动改为 `a (2).webp`、`a (3).webp`…；原图回退副本、普通文件、归档输出全部遵循同一规则。编码/复制/归档发布阶段再用不覆盖的原子改名兜底，GUI 调用编码器使用 `overwrite=False`。只有会话中持有且通过校验的自有输出路径可以复用（复核通过后直接跳过，不重写）。
- **内容摘要续传（v1.10）**：对每张压缩图（成功 `.webp` 或未变小原图回退）及每个原样复制文件，成功后保存源与输出的大小、高精度 mtime、SHA-256，以及完整转换参数（JPEG/PNG 质量、effort、sharp_yuv、near-lossless、GIF/AVIF 模式与质量、ICC、编码器二进制指纹等）、布局选项和程序版本。每次续传并行重新计算源与输出的 SHA-256，任何一项不匹配（换成别的有效 WebP、输出被改、源内容改变但旧 WebP 更新、大小/时间不符、质量参数或版本变化）都重新处理，旧输出保留，新结果另起编号。崩溃、取消、失败不会写入成功记录。
- **供应链/许可**：`fetch_tools.py` 固定 7-Zip 26.06 x64 与引导程序 7zr 26.04 的版本和 SHA-256，下载校验通过后才解包；只提取 `7z.exe`、完整 `7z.dll`（含 RAR/RAR5 解码）和许可文本到 `tools/`，不执行安装程序。`7zip-License.txt` 随 exe 一起分发，详见 [LICENSE](LICENSE)。
- 想用源码运行：`pip install -r requirements.txt` → `python scripts/fetch_tools.py`（下载 `cwebp.exe`、`gif2webp.exe`、`7z.exe`、`7z.dll`、`7zip-License.txt`）→ `python webp_gui.py`。
- 想运行回归测试：在仓库根目录执行 `python -m unittest discover -s tests -v`（会用到 `tools/` 下的真实编码器和 Pillow）。
- RAR 测试需要官方 WinRAR 的 `Rar.exe` 作为测试夹具生成器：设置环境变量 `WEBP_FORGE_TEST_RAR` 指向它，未设置时相关测试自动跳过；产品运行只用内置 7-Zip 解压，不依赖 WinRAR。
- 从 v1.9 或更早升级：旧版本没有保存单文件 SHA-256 记录，因此旧输出会被视为“无法验证归属”，首次 v1.10 运行不会覆盖它们，而是重新生成到 ` (2)` 等新名字；v1.9 的归档记录也已升级到 schema v2 并重做一次。之后正常校验续传。想避免重复文件名可换空输出目录或自行清理旧输出；本程序不会自动删除用户已有文件。
