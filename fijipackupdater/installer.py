"""解压、进程检测、备份替换与用户文件恢复。"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable, Optional

from .util import format_bytes

log = logging.getLogger(__name__)

CancelCheck = Optional[Callable[[], bool]]
ExtractProgress = Optional[Callable[[int, int], None]]

EXTRA_DIRS = ("plugins", "macros", "scripts", "luts", "jars", "lib")
LAUNCHERS = ("fiji-windows-x64.exe", "fiji.bat", "fiji", "ImageJ-win64.exe", "fiji.exe")

_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


class ExtractionError(Exception):
    pass


class InstallCancelled(Exception):
    pass


def find_7z() -> Optional[str]:
    for name in ("7z.exe", "7z"):
        found = shutil.which(name)
        if found:
            return found
    for path in (
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\7-Zip\7z.exe"),
    ):
        if os.path.isfile(path):
            return path
    return None


def is_app_root(path: Path) -> bool:
    path = Path(path)
    return (path / "jars").is_dir() and any((path / name).exists() for name in LAUNCHERS)


def detect_app_root(staging: Path) -> Path:
    staging = Path(staging)
    if is_app_root(staging):
        return staging
    candidates = []
    try:
        children = [p for p in staging.iterdir() if p.name not in ("__MACOSX", ".DS_Store", "desktop.ini")]
    except OSError as exc:
        raise ExtractionError(f"无法读取解压目录：{exc}") from exc
    if len(children) == 1 and children[0].is_dir() and is_app_root(children[0]):
        return children[0]
    for child in children:
        if child.is_dir():
            if is_app_root(child):
                candidates.append(child)
                continue
            try:
                for sub in child.iterdir():
                    if sub.is_dir() and is_app_root(sub):
                        candidates.append(sub)
            except OSError:
                pass
    candidates = list(dict.fromkeys(candidates))
    if len(candidates) == 1:
        return candidates[0]
    listing = ", ".join(p.name for p in children[:10]) or "（空）"
    if candidates:
        raise ExtractionError(f"压缩包里有多个可能的 Fiji 目录：{', '.join(str(p) for p in candidates)}")
    raise ExtractionError(f"压缩包结构不符合预期，顶层内容：{listing}")


# --------------------------------------------------------------------------
# 解压
# --------------------------------------------------------------------------

def extract_archive(zip_path: Path, dest: Path, progress: ExtractProgress = None,
                    cancel: threading.Event | None = None,
                    prefer_7z: bool = True) -> None:
    zip_path = Path(zip_path)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    seven = find_7z() if prefer_7z else None
    if seven:
        log.info("使用 7-Zip 解压：%s", seven)
        if _extract_7z(seven, zip_path, dest, progress, cancel):
            return
        if cancel and cancel.is_set():
            raise InstallCancelled("已取消")
        log.warning("7-Zip 解压失败，改用 Python zipfile 重试…")
        _clear_dir(dest)
    else:
        log.info("未找到 7-Zip，使用 Python zipfile 解压（较慢）…")
    _extract_python(zip_path, dest, progress, cancel)


def _clear_dir(path: Path) -> None:
    try:
        for child in path.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _extract_7z(exe: str, zip_path: Path, dest: Path, progress: ExtractProgress,
                cancel: threading.Event | None) -> bool:
    cmd = [exe, "x", "-y", "-bsp1", "-bso1", "-bse2", f"-o{dest}", str(zip_path)]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=_CREATE_NO_WINDOW)
    except OSError as exc:
        log.warning("无法启动 7-Zip：%s", exc)
        return False

    stderr_chunks: list[bytes] = []

    def drain_stderr() -> None:
        try:
            while True:
                data = proc.stderr.read(4096)
                if not data:
                    break
                stderr_chunks.append(data)
                if sum(len(c) for c in stderr_chunks) > 256 * 1024:
                    stderr_chunks.pop(0)
        except Exception:
            pass

    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stderr_thread.start()

    buffer = b""
    last_progress = -1
    try:
        fd = proc.stdout.fileno()
        while True:
            if cancel and cancel.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return False
            data = os.read(fd, 8192)
            if not data:
                break
            buffer += data
            while True:
                positions = [pos for pos in (buffer.find(b"\r"), buffer.find(b"\n")) if pos >= 0]
                if not positions:
                    break
                pos = min(positions)
                line = buffer[:pos].decode("utf-8", "replace").strip()
                buffer = buffer[pos + 1:]
                if not line:
                    continue
                match = re.search(r"(\d{1,3})%", line)
                if match:
                    pct = min(100, int(match.group(1)))
                    if pct != last_progress and progress:
                        last_progress = pct
                        progress(pct, 100)
        code = proc.wait()
        stderr_thread.join(timeout=2)
        if code == 0:
            if progress:
                progress(100, 100)
            return True
        err = b"".join(stderr_chunks).decode("utf-8", "replace").strip()
        log.warning("7-Zip 退出码 %s：%s", code, err[-800:] if err else "（无错误输出）")
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("7-Zip 解压异常：%s", exc)
        try:
            proc.kill()
        except Exception:
            pass
        return False
    finally:
        try:
            stderr_thread.join(timeout=2)
        except Exception:
            pass
        for pipe in (proc.stdout, proc.stderr):
            try:
                pipe.close()
            except Exception:
                pass


def _extract_python(zip_path: Path, dest: Path, progress: ExtractProgress,
                    cancel: threading.Event | None) -> None:
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ExtractionError(f"无法打开压缩包：{exc}") from exc
    with zf:
        infos = zf.infolist()
        total = sum(info.file_size for info in infos) or 1
        done = 0
        root = dest.resolve()
        for info in infos:
            if cancel and cancel.is_set():
                raise InstallCancelled("已取消")
            name = info.filename
            if name.endswith("/"):
                target_dir = (dest / name).resolve()
                try:
                    target_dir.relative_to(root)
                except ValueError as exc:
                    raise ExtractionError(f"压缩包包含非法路径：{name}") from exc
                target_dir.mkdir(parents=True, exist_ok=True)
                continue
            target = (dest / name).resolve()
            try:
                target.relative_to(root)
            except ValueError as exc:
                raise ExtractionError(f"压缩包包含非法路径：{name}") from exc
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as out:
                while True:
                    if cancel and cancel.is_set():
                        raise InstallCancelled("已取消")
                    block = src.read(1024 * 1024)
                    if not block:
                        break
                    out.write(block)
                    done += len(block)
                    if progress:
                        progress(done, total)
            try:
                mtime = time.mktime(info.date_time + (0, 0, -1))
                os.utime(target, (mtime, mtime))
            except (OverflowError, OSError, ValueError):
                pass
        if progress:
            progress(total, total)


# --------------------------------------------------------------------------
# 进程检测
# --------------------------------------------------------------------------

def running_fiji_processes(install_dir: Path) -> list[dict]:
    root = os.path.abspath(str(install_dir))
    try:
        import psutil  # type: ignore
    except ImportError:
        psutil = None
    found: list[dict] = []
    fiji_names = {"java.exe", "javaw.exe", "fiji-windows-x64.exe", "fiji.exe", "imagej-win64.exe"}
    if psutil is not None:
        for proc in psutil.process_iter(["pid", "name", "exe", "cmdline"]):
            try:
                exe = proc.info.get("exe") or ""
                name = (proc.info.get("name") or "").lower()
                cmdline = " ".join(proc.info.get("cmdline") or [])
                hit = bool(exe) and exe.lower().startswith(root.lower() + os.sep)
                if not hit and name in fiji_names and root.lower() in cmdline.lower():
                    hit = True
                if not hit and name == "fiji-windows-x64.exe":
                    hit = True
                if hit:
                    found.append({"pid": proc.info.get("pid"), "name": proc.info.get("name"),
                                  "path": exe})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return found

    if sys.platform != "win32":
        return found

    quoted = root.replace("'", "''")
    script = f"""
# FIJIUPDATER_PROCESS_QUERY_9f3a
$root = '{quoted}'
$rootP = [IO.Path]::GetFullPath($root).TrimEnd('\\')
$fijiNames = @('java.exe','javaw.exe','fiji-windows-x64.exe','fiji.exe','imagej-win64.exe')
$items = @()
foreach ($p in Get-CimInstance Win32_Process) {{
  $hit = $false
  $exe = $p.ExecutablePath
  $cmd = $p.CommandLine
  $name = if ($p.Name) {{ $p.Name.ToLower() }} else {{ '' }}
  if ($cmd -and $cmd.IndexOf('FIJIUPDATER_PROCESS_QUERY_9f3a', [StringComparison]::Ordinal) -ge 0) {{ continue }}
  if ($exe) {{
    try {{
      $full = [IO.Path]::GetFullPath($exe)
      if ($full.StartsWith($rootP, [StringComparison]::OrdinalIgnoreCase)) {{ $hit = $true }}
    }} catch {{ }}
  }}
  if (-not $hit -and $cmd -and ($fijiNames -contains $name) -and $cmd.IndexOf($rootP, [StringComparison]::OrdinalIgnoreCase) -ge 0) {{ $hit = $true }}
  if (-not $hit -and $name -eq 'fiji-windows-x64.exe') {{ $hit = $true }}
  if ($hit) {{ $items += ("{{0}}`t{{1}}`t{{2}}" -f $p.ProcessId, $p.Name, $exe) }}
}}
$items
"""
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=30, creationflags=_CREATE_NO_WINDOW,
        )
        for line in (result.stdout or "").splitlines():
            parts = line.strip().split("\t")
            if len(parts) >= 2 and parts[0].isdigit():
                found.append({"pid": int(parts[0]), "name": parts[1],
                              "path": parts[2] if len(parts) > 2 else ""})
    except Exception as exc:  # noqa: BLE001
        log.debug("PowerShell 进程查询失败：%s", exc)
        try:
            result = subprocess.run(["tasklist", "/FI", "IMAGENAME eq fiji-windows-x64.exe"],
                                    capture_output=True, text=True, timeout=15,
                                    creationflags=_CREATE_NO_WINDOW)
            if "fiji-windows-x64.exe" in (result.stdout or "").lower():
                found.append({"pid": "?", "name": "fiji-windows-x64.exe", "path": ""})
        except Exception:
            pass
    return found


def describe_processes(processes: list[dict]) -> str:
    lines = []
    for item in processes:
        line = f"PID {item.get('pid')}  {item.get('name')}"
        if item.get("path"):
            line += f"\n    {item['path']}"
        lines.append(line)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 备份与替换
# --------------------------------------------------------------------------

def make_staging_dir(target: Path) -> Path:
    parent = Path(target).resolve().parent
    stamp = time.strftime("%Y%m%d-%H%M%S")
    staging = parent / f".fiji-pack-updater-staging-{stamp}-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    return staging


def make_backup_dir(target: Path, keep_backup: bool) -> Path:
    """为增量更新创建只保存被替换/删除文件的备份目录（命名与完整更新一致）。"""
    target = Path(target)
    parent = target.parent
    stamp = time.strftime("%Y%m%d-%H%M%S")
    label = "backup" if keep_backup else "old"
    backup = parent / f"{target.name}.{label}-{stamp}"
    counter = 1
    while backup.exists():
        backup = parent / f"{target.name}.{label}-{stamp}-{counter}"
        counter += 1
    backup.mkdir(parents=True)
    return backup


def backup_and_swap(target: Path, app_root: Path, keep_backup: bool) -> Path:
    """把旧安装改名为备份，再把新目录改名为安装目录；失败自动回滚。"""
    target = Path(target)
    app_root = Path(app_root)
    parent = target.parent
    stamp = time.strftime("%Y%m%d-%H%M%S")
    label = "backup" if keep_backup else "old"
    backup = parent / f"{target.name}.{label}-{stamp}"
    counter = 1
    while backup.exists():
        backup = parent / f"{target.name}.{label}-{stamp}-{counter}"
        counter += 1

    log.info("备份旧安装：%s -> %s", target, backup.name)
    os.rename(target, backup)
    try:
        log.info("启用新安装：%s", target)
        os.rename(app_root, target)
    except Exception:
        log.exception("替换安装目录失败，正在回滚…")
        try:
            os.rename(backup, target)
        except Exception:
            log.error("回滚也失败了！旧安装仍在：%s", backup)
        raise
    return backup


def restore_extras(backup: Path, target: Path,
                   cancel: threading.Event | None = None) -> dict:
    """从备份恢复新完整包中没有的额外文件（用户插件、更新站依赖等）。

    对 jars/ 额外做版本族检查：如果新安装已有同名“族”的另一个版本，
    则不再恢复旧版本，避免同一个库出现两个版本。
    """
    backup = Path(backup)
    target = Path(target)
    new_jar_families: dict[str, set[str]] = {}
    new_jars_dir = target / "jars"
    if new_jars_dir.is_dir():
        for item in new_jars_dir.glob("*.jar"):
            family = _jar_family(item.name)
            if family:
                new_jar_families.setdefault(family, set()).add(item.name.lower())

    copied: list[str] = []
    skipped_conflict: list[str] = []
    failed: list[str] = []
    for rel_dir in EXTRA_DIRS:
        src_dir = backup / rel_dir
        if not src_dir.is_dir():
            continue
        for src in src_dir.rglob("*"):
            if cancel and cancel.is_set():
                raise InstallCancelled("已取消")
            if not src.is_file():
                continue
            rel = src.relative_to(backup)
            dst = target / rel
            if dst.exists():
                continue
            if src.suffix.lower() == ".jar" and rel.parts[0] in ("jars", "lib"):
                family = _jar_family(src.name)
                if family and family in new_jar_families and src.name.lower() not in new_jar_families[family]:
                    skipped_conflict.append(str(rel))
                    continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied.append(str(rel))
            except OSError as exc:
                failed.append(f"{rel}（{exc}）")
    if copied:
        log.info("已从备份恢复 %d 个额外文件，例如：%s", len(copied), "、".join(copied[:8]))
    if skipped_conflict:
        log.info("跳过 %d 个旧版本 jar（新安装中已有同名库）：%s",
                 len(skipped_conflict), "、".join(skipped_conflict[:6]))
    if failed:
        log.warning("有 %d 个文件恢复失败：%s", len(failed), "；".join(failed[:5]))
    return {"copied": copied, "skipped": skipped_conflict, "failed": failed}


def _jar_family(filename: str) -> Optional[str]:
    if not filename.lower().endswith(".jar"):
        return None
    stem = filename[:-4]
    match = re.match(r"^(.*?)-v?\d[\w.\-+]*$", stem, re.IGNORECASE)
    return (match.group(1) if match else stem).lower()


def cleanup_old_backups(target: Path, keep: int) -> list[str]:
    """只清理本工具创建的 .backup-/.old- 目录。"""
    target = Path(target)
    parent = target.parent
    removed = []
    candidates = []
    for pattern in (f"{target.name}.backup-*", f"{target.name}.old-*"):
        candidates.extend(parent.glob(pattern))
    candidates = [p for p in candidates if p.is_dir()]
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    keep = max(0, int(keep))
    for old in candidates[keep:]:
        try:
            shutil.rmtree(old)
            removed.append(old.name)
            log.info("已清理旧备份：%s", old.name)
        except OSError as exc:
            log.warning("清理旧备份失败 %s：%s", old.name, exc)
    return removed


def remove_tree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def free_space(path: Path) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def space_report(path: Path, needed: int) -> str:
    free = free_space(path)
    return f"需要约 {format_bytes(needed)}，当前可用 {format_bytes(free)}"
