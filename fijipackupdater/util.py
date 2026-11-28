"""通用小工具：格式化、哈希、文件的原子写入等。"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional


def format_bytes(value: float) -> str:
    value = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def format_speed(bps: Optional[float]) -> str:
    if not bps or bps <= 0:
        return "—"
    return format_bytes(bps) + "/s"


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0 or seconds != seconds:  # NaN
        return "—"
    seconds = int(seconds)
    if seconds > 99 * 3600:
        return ">99 小时"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_datetime(dt: Optional[datetime], with_time: bool = True) -> str:
    if not dt:
        return "未知"
    try:
        local = dt.astimezone()
    except (ValueError, OSError):
        local = dt
    if with_time:
        return local.strftime("%Y-%m-%d %H:%M")
    return local.strftime("%Y-%m-%d")


def sha512_file(path: Path, progress: Optional[Callable[[int, int], None]] = None,
                cancel_check: Optional[Callable[[], bool]] = None) -> str:
    """流式计算 SHA-512；progress(已读, 总大小)。"""
    total = path.stat().st_size
    done = 0
    digest = hashlib.sha512()
    with open(path, "rb") as fh:
        while True:
            if cancel_check and cancel_check():
                raise InterruptedError("cancelled")
            block = fh.read(4 * 1024 * 1024)
            if not block:
                break
            digest.update(block)
            done += len(block)
            if progress:
                progress(done, total)
    return digest.hexdigest()


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding=encoding)
    os.replace(tmp, path)


def path_is_within(child: str | Path, parent: str | Path) -> bool:
    try:
        child_abs = os.path.normcase(os.path.abspath(str(child)))
        parent_abs = os.path.normcase(os.path.abspath(str(parent)))
        return os.path.commonpath([child_abs, parent_abs]) == parent_abs
    except (ValueError, OSError):
        return False
