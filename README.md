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
- **Optional automatic archive pipeline (ZIP / 7Z, v1.7)** — tick **自动解压压缩包并重新打包** and every added `.zip` / `.7z` (including archives found inside selected folders) is extracted into an isolated temp folder, every image inside is compressed with the same fixed presets, and the result is repacked in the same format. Non-image files are kept byte-for-byte, images that would not shrink stay untouched, internal sub-folders and empty folders are preserved, and name clashes (e.g. an existing `a.webp`) are resolved with ` (2)`, ` (3)`… Only the rebuilt archive is written to the output folder; the original archive is never modified. If repacking does not make the archive smaller (or no image shrank), the original archive is copied unchanged instead. Output keeps the archive's name and layout: a dragged `album.zip` becomes `<output>\album.zip`; `photos\set\album.7z` under a selected `photos` folder becomes `<output>\photos\set\album.7z`.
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
- **Safe archive handling** — archives are only unpacked into a private temp work folder which is cleaned up afterwards. Absolute / `..` paths, drive letters and symlink entries inside ZIPs are rejected (zip-slip protection), CRC errors and encrypted / corrupt archives are reported, and the original archive is copied unchanged as a fallback. Archives nested inside archives are treated as ordinary files (not recursively processed). RAR and other formats are not auto-processed — they are copied as-is.
- **Fast without freezing your PC** — parallel encoder processes (default: CPU threads − 2, adjustable 1–N in the app), all running at *below-normal* priority. Idle cores are fully used; foreground apps still win.
- **Cancel + resume, with saved progress** — stop anytime or just close the app: finished outputs are already safely written. Your sources, destination and progress are saved automatically (`%LOCALAPPDATA%\WebPForge\session.json`); reopen the app and just press **Start** to continue. Completed outputs (both `.webp` results and copied originals for images that didn't shrink) are verified in parallel and skipped (~9 s for 80k files on an HDD), stale hidden temp files are cleaned up, and changed sources are reconverted.
- **Single-file exe, no install, no network** — everything (encoders, 7-Zip and tkdnd included) is bundled in one self-contained executable.

> Note on GPU: WebP encoding via libwebp is CPU-only; there is no GPU encoding path, so the app deliberately uses none. Performance comes from multi-process CPU parallelism.

---

## Download & use

1. Run **`WebP-Forge-v1.7.0.exe`** (built in `dist/` from this source tree), or build it yourself with the command below. Upstream [fengziX releases](https://github.com/fengziX/WebP-Forge/releases/latest) do not include the v1.7 additions yet.
2. Double-click it (Windows 10/11, 64-bit). The first launch takes 1–3 seconds to unpack.
   The exe is unsigned, so SmartScreen may show *"Windows protected your PC"* → **More info → Run anyway**.
3. Add or drag in folders/files/ZIP/7Z → pick your options and output folder → **Start**.

During a run you get a progress bar, speed, ETA and a log. Press **Cancel** at any time; completed files stay valid and the next run resumes automatically.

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

> The v1.7 options (include subfolders, keep directory structure, archive extract → compress → repack, drag-and-drop) live in the GUI. The CLI keeps its original recursive-mirror behaviour.

---

## Run from source

Requires **Python 3.10+** (tested on 3.14) on Windows x64.

```powershell
pip install -r requirements.txt
python scripts/fetch_tools.py     # downloads official cwebp.exe + gif2webp.exe + 7za.exe into tools/
python webp_gui.py
```

`fetch_tools.py` pulls the official Windows x64 zip from Google's libwebp release storage (only the two encoder tools are extracted), then pulls the official 7-Zip 23.01 "extra" package from 7-zip.org and extracts its x64 console `7za.exe` (needed only for `.7z` archives; ZIP works without it). The binaries are not committed to this repo.

Drag-and-drop uses **tkinterdnd2** (its native tkdnd backend, OLE2 `IDropTarget` on Windows). This is required because CustomTkinter's interface is made of many child windows; the older `WM_DROPFILES` method only registered the Tk root and could miss real Explorer drops over controls. `win_drag_drop.py` remains only as a dependency-free fallback when tkinterdnd2 is unavailable. `requirements.txt` lists `pillow`, `customtkinter` and `tkinterdnd2`.

## Build the single exe

```powershell
pip install pyinstaller pillow customtkinter tkinterdnd2
python scripts/fetch_tools.py
pyinstaller --noconfirm --clean --onefile --console --hide-console hide-early --name "WebP-Forge" --icon app_icon.ico ^
  --collect-all customtkinter --collect-all tkinterdnd2 --add-data "tools;tools" --add-data "app_icon.ico;." ^
  --hidden-import PIL.Image --hidden-import PIL.PngImagePlugin webp_gui.py
```

The result is `dist/WebP-Forge.exe`. `tools/` contains `cwebp.exe`, `gif2webp.exe`, `7za.exe` and the 7-Zip license text; all are bundled by `--add-data "tools;tools"`. `--console --hide-console hide-early` hides the console immediately while avoiding overlay-hook crashes seen with the `--windowed` bootloader on some systems. (Encoders and 7-Zip run at below-normal priority without console windows, which the source already does.) If a one-file build is copied into a folder whose path contains non-ASCII characters and fails with "Could not create temporary directory", copy it to an ASCII-only path such as `%LOCALAPPDATA%\Programs\WebP-Forge\`.

---

## Project layout

```
webp_gui.py             Windows GUI (CustomTkinter, Chinese UI)
convert_to_webp.py      converter core + CLI (cwebp / gif2webp / Pillow for BMP)
archive_pipeline.py     safe ZIP / 7Z extract → compress images → repack pipeline
win_folder_dialog.py    native multi-select folder dialog (Windows COM, pure ctypes)
win_drag_drop.py        legacy WM_DROPFILES fallback (primary drag-drop is tkinterdnd2/tkdnd)
scripts/fetch_tools.py  downloads official cwebp.exe / gif2webp.exe / 7za.exe into tools/
tests/test_features.py  regression tests (options, drag-drop helpers, archive pipeline)
requirements.txt        runtime Python dependencies for running from source
app_icon.ico            application icon
LICENSE                 MIT
```

`tools/` is created by `fetch_tools.py` and ignored by git.

---

## Notes & limitations

- If an external drive is disconnected or a saved source path is missing, the app keeps the saved task, marks unavailable sources in the list, and tells you exactly which source path or which drive (`X:\`) is missing instead of showing a raw `WinError 3`.
- Windows 10/11 x64 only; the UI text is currently Chinese.
- Archive auto-processing supports `.zip` and `.7z` only. RAR, TAR, password-protected or multi-volume archives are not repacked (ordinary files are copied untouched). `.7z` needs `tools/7za.exe` from `fetch_tools.py` / the bundled exe; if it is missing, the original `.7z` is copied unchanged and the failure is logged.
- EXIF orientation is not applied (metadata is stripped) — rotate photos with orientation ≠ 1 beforehand.
- TIFF is routed through cwebp but wasn't present in the test library; 16-bit PNG / multi-page TIFF are untested.
- Upgrading from v1.6.1 or earlier: re-run the same task once — for any images that didn't shrink, the original will be copied to the output folder at that time (source files must still be in place).
- Third-party components: [libwebp](https://developers.google.com/speed/webp/) (`cwebp`, `gif2webp`; BSD-3-Clause), [7-Zip](https://www.7-zip.org/) 23.01 Extra (`7za.exe`; GNU LGPL-2.1+, license text is written to `tools/7zip-License.txt`), [tkinterdnd2](https://pypi.org/project/tkinterdnd2/) / tkdnd (MIT-style), CustomTkinter (MIT), Pillow (HPND), PyInstaller bootloader (GPL-2.0 with bundling exception). The built exe bundles libwebp, 7-Zip tools and tkdnd; their license terms apply.

## License

[MIT](LICENSE)

---

## 中文简介

- **v1.7.0** 在官方上游 v1.6.2 基础上加入本仓库的扩展，同时完整保留上游的会话/进度自动保存、并行续传核对、离线来源保留和「没变小则复制原图」：运行 `dist\WebP-Forge-v1.7.0.exe`，或按下文自行构建；上游 Releases 里的旧版尚不包含这些扩展。Windows 10/11 64 位，未签名程序 SmartScreen 选「更多信息 → 仍要运行」。
- **添加方式**：「添加文件夹」支持系统原生多选（Ctrl/Shift）；「添加文件」支持多选；也可以直接把一个或多个文件、文件夹从资源管理器拖进窗口。拖放使用 tkinterdnd2 的原生 tkdnd（Windows OLE2）后端，v1.7 exe 已内置；从源码运行需 `pip install -r requirements.txt`。启动后日志会显示「拖放已就绪」。
- **处理选项（界面第二行）**：
  - ☑ **包括子文件夹**：默认开启；取消后只处理所选文件夹最顶层，不进入任何子文件夹。
  - ☑ **保留目录结构**：默认开启，输出为 `输出目录\所选文件夹名\原始相对路径`；取消后所有结果平铺到输出目录根下，重名自动追加 ` (2)`、` (3)`…（扩展名保持不变），未变小原图的回退副本同样遵循此规则。
  - ☐ **自动解压压缩包并重新打包**：默认关闭；开启后支持 `.zip` 和 `.7z`。拖入压缩包，或所选文件夹里含有压缩包，程序会自动在隔离的临时目录解压 → 用同样的固定规则压缩包内图片 → 以原格式重新打包，只把新压缩包写到输出目录。压缩包内非图片文件原样保留、没变小的图片保留原图、子目录（含空目录）保留；已有 `a.webp` 与 `a.jpg` 转换结果重名时，原文件保留，转换结果改名 `a (2).webp`。原压缩包永不改动；如果重打包后没变小或没有图片缩小，则原样复制一份原压缩包到输出目录。损坏、加密或含不安全路径的压缩包会回退为原样复制并在日志中报错。`album.zip → 输出目录\album.zip`；不会递归处理“压缩包里的压缩包”，RAR 等其他格式按普通文件处理。
- 固定规则：JPG/JPEG/TIFF → q82；PNG → q85（有损不划算时自动改用 near-lossless 60 取更小者）；GIF → 无损动图 WebP（保留时长与循环）；BMP → q85；其他格式（含已有 `.webp`）原样复制到输出目录；支持的图片若压缩后反而没变小，则把原图原样复制到输出目录（保持原名/扩展名），不丢图。
- 原文件永不修改；压缩后没变小的原图会被原样复制到输出目录（输出目录可完整替代源目录，压缩完可放心删除待压缩）；同名冲突时原文件保留原名，转换结果自动加 `(2)`。
- 并行进程数可在界面 1–CPU 线程数之间调整（默认 CPU−2，低优先级运行，不卡前台）。
- 「取消压缩」或关窗口都安全，进度自动保存；下次打开会自动恢复上次的来源列表、输出目录与进度，直接点「开始压缩」即可续传（已完成的 .webp 与未变小原图副本都会跳过）。
- 想用源码运行：`pip install -r requirements.txt` → `python scripts/fetch_tools.py`（同时下载 `7za.exe`）→ `python webp_gui.py`。
- 想运行回归测试：在仓库根目录执行 `python -m unittest discover -s tests -v`（会用到 `tools/` 下的真实编码器和 Pillow）。
