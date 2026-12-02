"""路径、默认值与用户设置的读写。"""

from __future__ import annotations

import json
import os
import platform
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

APP_NAME = "FijiPackUpdater"
APP_TITLE = "FijiPack 更新器"
APP_DISCLAIMER = "非官方第三方工具，与 Fiji/ImageJ 官方项目无关"
APP_URL = "https://github.com/xylllll/fiji-pack-updater"
RECORD_NAME = ".fiji-pack-updater.json"

FILENAME_X64 = "fiji-latest-win64-jdk.zip"
FILENAME_ARM64 = "fiji-latest-win-arm64-jdk.zip"

MIRROR_OFFICIAL = "https://downloads.imagej.net/fiji/latest"
MIRROR_PASTEUR = "https://mirrors.pasteur.fr/fiji/downloads/latest"

KNOWN_MIRRORS = {
    "official": ("官方源（美国）", MIRROR_OFFICIAL),
    "pasteur": ("法国巴斯德镜像", MIRROR_PASTEUR),
}

MIN_CONNECTIONS = 2
MAX_CONNECTIONS = 14
DEFAULT_CONNECTIONS = 10
DEFAULT_CHUNK_MB = 8


def app_dir() -> Path:
    """程序所在目录（打包后是 exe 所在目录，而不是临时解压目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def assets_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        bundled = Path(sys._MEIPASS) / "assets"
        if bundled.exists():
            return bundled
    return app_dir() / "assets"


def default_install_dir() -> Path:
    """优先使用更新器旁边的 Fiji 目录，其次使用本机已知安装路径。"""
    home = Path.home()
    candidates = [
        app_dir().parent / "Fiji",
        home / "Fiji",
        Path(r"C:\Fiji"),
        Path(r"D:\Fiji"),
        Path(r"C:\Program Files\Fiji"),
    ]
    for candidate in candidates:
        if (candidate / "jars").is_dir():
            return candidate
    return candidates[0]


def zip_filename() -> str:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return FILENAME_ARM64
    return FILENAME_X64


def settings_path() -> Path:
    return app_dir() / "settings.json"


def download_dir() -> Path:
    return app_dir() / "downloads"


def cache_dir() -> Path:
    return app_dir() / "cache"


def logs_dir() -> Path:
    return app_dir() / "logs"


@dataclass
class Settings:
    install_dir: str = field(default_factory=lambda: str(default_install_dir()))
    update_mode: str = "incremental"  # incremental / full
    preserve_modified_files: bool = True
    only_update_site_files: bool = False
    mirror_mode: str = "auto"  # auto / official / pasteur / custom
    custom_mirror: str = ""
    connections: int = DEFAULT_CONNECTIONS
    chunk_mb: int = DEFAULT_CHUNK_MB
    backup_before_update: bool = True
    preserve_user_files: bool = True
    keep_backups: int = 2
    keep_downloaded_zip: bool = False

    def normalized(self) -> "Settings":
        self.install_dir = os.path.abspath(os.path.expandvars(os.path.expanduser(self.install_dir)))
        self.preserve_modified_files = bool(self.preserve_modified_files)
        self.only_update_site_files = bool(self.only_update_site_files)
        self.connections = max(MIN_CONNECTIONS, min(MAX_CONNECTIONS, int(self.connections)))
        self.chunk_mb = max(1, min(64, int(self.chunk_mb)))
        self.keep_backups = max(0, min(10, int(self.keep_backups)))
        if self.update_mode not in ("incremental", "full"):
            self.update_mode = "incremental"
        if self.mirror_mode not in ("auto", "official", "pasteur", "custom"):
            self.mirror_mode = "auto"
        self.custom_mirror = self.custom_mirror.strip().rstrip("/")
        return self

    def mirror_bases(self) -> list[str]:
        """按当前模式返回候选镜像（不含测速排序）。"""
        if self.mirror_mode == "custom" and self.custom_mirror:
            return [self.custom_mirror]
        if self.mirror_mode == "official":
            return [MIRROR_OFFICIAL]
        if self.mirror_mode == "pasteur":
            return [MIRROR_PASTEUR]
        return [MIRROR_PASTEUR, MIRROR_OFFICIAL]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)


def load_settings() -> Settings:
    path = settings_path()
    data: dict = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    known = {f.name for f in fields(Settings)}
    filtered = {k: v for k, v in data.items() if k in known}
    try:
        return Settings(**filtered).normalized()
    except Exception:
        return Settings().normalized()


def save_settings(settings: Settings) -> None:
    try:
        settings_path().write_text(settings.to_json() + "\n", encoding="utf-8")
    except OSError:
        pass


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
