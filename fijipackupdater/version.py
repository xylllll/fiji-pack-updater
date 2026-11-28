"""本地 Fiji 版本识别与安装记录。"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import __version__, config
from .util import format_datetime

log = logging.getLogger(__name__)


@dataclass
class LocalVersion:
    install_dir: Path
    record: Optional[dict] = None
    build_time: Optional[datetime] = None
    build_source: str = "未知"

    @property
    def sha512(self) -> Optional[str]:
        if self.record:
            value = self.record.get("sha512")
            if value:
                return str(value).lower()
        return None

    def describe(self) -> str:
        if not self.build_time:
            return "未知（首次使用，尚无安装记录）"
        suffix = "（安装记录）" if self.record and self.record.get("installed_build") else "（根据安装目录推断）"
        return format_datetime(self.build_time) + suffix


def record_path(install_dir: Path) -> Path:
    return Path(install_dir) / config.RECORD_NAME


def read_record(install_dir: Path) -> Optional[dict]:
    path = record_path(install_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        log.warning("无法读取安装记录：%s", path)
    return None


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def infer_build_time(install_dir: Path) -> tuple[Optional[datetime], str]:
    """在没有安装记录时，用不会被 FijiPack 更新器改动的目录时间做近似判断。

    zip 内的目录时间戳在解压后保留，java/ 目录通常对应完整包的构建时间。
    """
    install_dir = Path(install_dir)
    candidates = [
        (install_dir / "java", "java 目录时间"),
        (install_dir / "lib", "lib 目录时间"),
        (install_dir / "config" / "jaunch", "config/jaunch 目录时间"),
    ]
    for path, label in candidates:
        try:
            if path.exists():
                mtime = path.stat().st_mtime
                dt = datetime.fromtimestamp(mtime, timezone.utc)
                if 2000 <= dt.year <= datetime.now(timezone.utc).year + 1:
                    return dt, label
        except OSError:
            continue
    return None, "未知"


def local_version(install_dir: Path) -> LocalVersion:
    install_dir = Path(install_dir)
    record = read_record(install_dir)
    build = parse_iso(record.get("installed_build")) if record else None
    if build:
        return LocalVersion(install_dir, record, build, "安装记录")
    build, source = infer_build_time(install_dir)
    return LocalVersion(install_dir, record, build, source)


def validate_install_dir(install_dir: Path) -> tuple[bool, str]:
    path = Path(install_dir)
    if not path.exists():
        return False, f"目录不存在：{path}"
    if not path.is_dir():
        return False, f"不是目录：{path}"
    if not (path / "jars").is_dir():
        return False, "该目录不像 Fiji 安装目录（缺少 jars 子目录）"
    launchers = ["fiji-windows-x64.exe", "fiji.bat", "fiji", "ImageJ-win64.exe", "fiji.exe"]
    if not any((path / name).exists() for name in launchers):
        return False, "该目录缺少 Fiji 启动器（fiji-windows-x64.exe / fiji.bat）"
    return True, ""


def write_record(install_dir: Path, data: dict) -> None:
    payload = dict(data)
    payload.setdefault("tool_version", __version__)
    config.write_json_atomic(record_path(install_dir), payload)


def ensure_parent_writable(install_dir: Path) -> None:
    parent = Path(install_dir).resolve().parent
    probe = parent / (".fiji-pack-updater-write-test-" + str(os.getpid()))
    try:
        probe.write_text("test", encoding="utf-8")
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
