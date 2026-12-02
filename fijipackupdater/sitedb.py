"""读取官方更新站 db.xml.gz，用版本历史判断本地文件是否被修改过。

官方更新器（net.imagej.updater）的 db.xml.gz 记录了每个文件的当前版本校验和、
文件大小以及 previous-version 历史。本模块只读取元数据，不调用内置更新器，
也不下载更新站的文件；完整包仍是下载来源。
"""

from __future__ import annotations

import gzip
import hashlib
import logging
import platform
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import config
from .downloader import DownloadCancelled
from .net import HttpClient, NetworkError

log = logging.getLogger(__name__)

DEFAULT_SITE_URL = "https://sites.imagej.net/Fiji/"

# URL（去掉末尾 /）→ 欧洲镜像基准
SITE_MIRRORS = {
    "https://sites.imagej.net/Fiji": "https://downloads.micron.ox.ac.uk/fiji_update/mirrors/sites-fiji",
    "https://update.imagej.net": "https://downloads.micron.ox.ac.uk/fiji_update/mirrors/imagej",
    "https://update.fiji.sc": "https://downloads.micron.ox.ac.uk/fiji_update/mirrors/fiji",
    "https://sites.imagej.net/Java-8": "https://downloads.micron.ox.ac.uk/fiji_update/mirrors/java-8",
}

OFFICIAL_SITE_NAMES = {
    "fiji-latest", "fiji", "imagej", "java-8",
    "fiji-latest (europe mirror)", "imagej (europe mirror)", "fiji (europe mirror)",
    "java-8 (europe mirror)", "fiji-hotfixes",
}

OFFICIAL_HOSTS = {
    "sites.imagej.net", "update.imagej.net", "update.fiji.sc",
    "downloads.imagej.net", "downloads.micron.ox.ac.uk",
}

_MAX_DB_BYTES = 16 * 1024 * 1024


@dataclass
class SiteDb:
    source_url: str = ""
    site_timestamp: str = ""
    # filename -> 当前版本 + 所有历史版本校验和
    known_checksums: dict[str, set[str]] = field(default_factory=dict)
    # filename -> 当前版本校验和
    current_checksum: dict[str, str] = field(default_factory=dict)
    # 历史文件名 -> 校验和（timestamp-obsolete 非 0）
    obsolete_files: dict[str, str] = field(default_factory=dict)
    # 历史文件名 -> 取代它的当前文件名
    replaced_by: dict[str, str] = field(default_factory=dict)
    # 当前版本文件名集合
    files: set[str] = field(default_factory=set)
    # 当前 db 中没有 <version> 的文件名（更新站已移除，本地若仍存在则 obsolete）
    obsolete_current: set[str] = field(default_factory=set)

    def known(self, filename: str) -> set[str]:
        return self.known_checksums.get(filename) or set()

    def merge(self, other: "SiteDb") -> "SiteDb":
        for filename, checksums in other.known_checksums.items():
            self.known_checksums.setdefault(filename, set()).update(checksums)
        for filename, checksum in other.current_checksum.items():
            self.current_checksum.setdefault(filename, checksum)
        self.files.update(other.files)
        self.obsolete_current.update(other.obsolete_current)
        for filename, checksum in other.obsolete_files.items():
            self.obsolete_files.setdefault(filename, checksum)
        for filename, current in other.replaced_by.items():
            self.replaced_by.setdefault(filename, current)
        if other.site_timestamp > self.site_timestamp:
            self.site_timestamp = other.site_timestamp
        if other.source_url and not self.source_url:
            self.source_url = other.source_url
        elif other.source_url and other.source_url not in self.source_url:
            self.source_url = f"{self.source_url}, {other.source_url}"
        return self


@dataclass
class LocalDb:
    db: SiteDb
    enabled_sites: list[tuple[str, str]]  # (name, url)


# --------------------------------------------------------------------------
# 平台
# --------------------------------------------------------------------------

def current_platform() -> str:
    machine = platform.machine().lower()
    arm = machine in ("arm64", "aarch64")
    x64 = machine in ("amd64", "x86_64", "x64")
    if sys.platform.startswith("win"):
        return "win-arm64" if arm else ("win64" if x64 else "win32")
    if sys.platform.startswith("linux"):
        return "linux-arm64" if arm else ("linux64" if x64 else "linux32")
    if sys.platform == "darwin":
        if arm:
            return "macos-arm64"
        return "macosx"
    name = re.sub(r"[^a-z0-9_-]", "", (sys.platform or "").lower())
    return name or "unknown"


def platform_matches(tag: str, current: str) -> bool:
    tag = (tag or "").strip()
    if not tag:
        return True
    if tag == current:
        return True
    if tag == "linuxx" and current.startswith("linux"):
        return True
    if tag == "macosx" and current.startswith("macos"):
        return True
    if tag == "winx" and current.startswith("win"):
        return True
    return False


def _plugin_matches(plugin: ET.Element, current: str) -> bool:
    tags = [(node.text or "").strip() for node in plugin.findall("platform")]
    if not tags:
        return True
    return any(platform_matches(tag, current) for tag in tags)


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------

def _decompress(data: bytes) -> bytes:
    if data[:2] == b"\x1f\x8b":
        return gzip.decompress(data)
    return data


def _parse_root(root: ET.Element, source_url: str,
                platform_name: Optional[str] = None,
                allowed_sites: Optional[set[str]] = None) -> SiteDb:
    current = platform_name or current_platform()
    db = SiteDb(source_url=source_url)
    for site in root.findall("update-site"):
        timestamp = (site.get("timestamp") or "").strip()
        if timestamp and timestamp != "0" and timestamp > db.site_timestamp:
            db.site_timestamp = timestamp
    for plugin in root.findall("plugin"):
        filename = plugin.get("filename")
        if not filename or not _plugin_matches(plugin, current):
            continue
        update_site = (plugin.get("update-site") or "").strip().lower()
        if allowed_sites is not None and update_site and update_site not in allowed_sites:
            continue
        checksums: set[str] = set()
        version = plugin.find("version")
        if version is not None:
            checksum = (version.get("checksum") or "").lower()
            if checksum:
                checksums.add(checksum)
                db.current_checksum[filename] = checksum
                db.files.add(filename)
        else:
            db.obsolete_current.add(filename)
        for previous in plugin.findall("previous-version"):
            checksum = (previous.get("checksum") or "").lower()
            if not checksum:
                continue
            old_name = previous.get("filename") or filename
            checksums.add(checksum)
            db.known_checksums.setdefault(old_name, set()).add(checksum)
            obsolete = (previous.get("timestamp-obsolete") or "").strip()
            if obsolete and obsolete != "0":
                db.obsolete_files[old_name] = checksum
                db.replaced_by.setdefault(old_name, filename)
        if checksums:
            db.known_checksums.setdefault(filename, set()).update(checksums)
    return db


def parse_db(data: bytes, source_url: str = "",
              platform_name: Optional[str] = None,
              allowed_sites: Optional[set[str]] = None) -> SiteDb:
    raw = _decompress(data)
    root = ET.fromstring(raw)
    return _parse_root(root, source_url, platform_name, allowed_sites)


def read_local_db(install_dir: Path) -> Optional[LocalDb]:
    path = Path(install_dir) / "db.xml.gz"
    if not path.is_file():
        return None
    try:
        data = path.read_bytes()
        raw = _decompress(data)
        root = ET.fromstring(raw)
        sites: list[tuple[str, str]] = []
        for site in root.findall("update-site"):
            name = (site.get("name") or "").strip()
            url = (site.get("url") or "").strip()
            if name and url:
                sites.append((name, url))
        # 只用官方站点的条目判断“完整包文件是否被修改”；
        # 第三方站点（CopilotJ 等）可能故意固定旧版本，不能当作官方基线。
        official = {name.lower() for name, url in sites if _is_official_site(name, url)}
        db = _parse_root(root, str(path), None, allowed_sites=official)
        return LocalDb(db=db, enabled_sites=sites)
    except Exception as exc:  # noqa: BLE001
        log.warning("无法解析本地 db.xml.gz：%s", exc)
        return None


# --------------------------------------------------------------------------
# 站点选择与下载
# --------------------------------------------------------------------------

def _normalize_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _is_official_site(name: str, url: str) -> bool:
    if name.strip().lower() in OFFICIAL_SITE_NAMES:
        return True
    host = ""
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        pass
    if host in OFFICIAL_HOSTS:
        # sites.imagej.net 也托管第三方站点；用名称排除
        if host == "sites.imagej.net" and name.strip().lower() not in OFFICIAL_SITE_NAMES:
            return False
        return True
    return False


def site_candidates(local: Optional[LocalDb]) -> list[str]:
    urls: list[str] = []
    if local:
        for name, url in local.enabled_sites:
            if _is_official_site(name, url):
                normalized = _normalize_url(url)
                if normalized and normalized not in urls:
                    urls.append(normalized)
    if not urls:
        urls.append(_normalize_url(DEFAULT_SITE_URL))
    return urls


def _cache_path(url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
    return config.cache_dir() / "sitedb" / f"{digest}.xml.gz"


def _save_cache(url: str, data: bytes) -> None:
    try:
        path = _cache_path(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    except OSError:
        pass


def _load_cache(url: str) -> Optional[bytes]:
    try:
        path = _cache_path(url)
        if path.is_file():
            return path.read_bytes()
    except OSError:
        pass
    return None


def _urls_for_site(url: str) -> list[str]:
    normalized = _normalize_url(url)
    urls = [normalized]
    mirror = SITE_MIRRORS.get(normalized)
    if mirror:
        urls.append(mirror.rstrip("/"))
    return urls


def _fetch_one(base_url: str, client: HttpClient, timeout: float,
               cancel: Optional[object]) -> Optional[SiteDb]:
    for base in _urls_for_site(base_url):
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            raise DownloadCancelled("已取消")
        db_url = f"{base.rstrip('/')}/db.xml.gz"
        try:
            status, _, body, final_url = client.fetch_bytes(
                db_url, max_size=_MAX_DB_BYTES, timeout=timeout)
            if status != 200 or not body:
                raise NetworkError(f"HTTP {status}")
            db = parse_db(body, source_url=base)
            if not db.known_checksums:
                raise NetworkError("db.xml.gz 中没有可用的文件条目")
            db.source_url = final_url.rsplit("/db.xml.gz", 1)[0]
            _save_cache(base_url, body)
            log.info("已读取更新站元数据：%s（站点时间 %s）", base, db.site_timestamp or "未知")
            return db
        except DownloadCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("读取更新站元数据失败 %s：%s", db_url, exc)
    cached = _load_cache(base_url)
    if cached:
        try:
            db = parse_db(cached, source_url=base_url)
            log.warning("网络不可用，使用缓存的更新站元数据：%s", base_url)
            return db
        except Exception as exc:  # noqa: BLE001
            log.warning("缓存元数据也无法解析 %s：%s", base_url, exc)
    return None


def fetch_site_db(urls: list[str], client: HttpClient, timeout: float = 25,
                  cancel: Optional[object] = None) -> Optional[SiteDb]:
    merged: Optional[SiteDb] = None
    for url in urls:
        db = _fetch_one(url, client, timeout, cancel)
        if db is None:
            continue
        if merged is None:
            merged = db
        else:
            merged.merge(db)
    return merged


def site_db_for_install(install_dir: Path, client: HttpClient,
                        timeout: float = 25,
                        cancel: Optional[object] = None) -> Optional[SiteDb]:
    """读取本地 db 中的启用站点，抓取并合并官方更新站元数据。"""
    local = read_local_db(install_dir)
    candidates = site_candidates(local)
    db = fetch_site_db(candidates, client, timeout=timeout, cancel=cancel)
    if local is not None:
        # 本地 db 记录了“已安装版本”，也作为官方版本历史的一部分；
        # 不要把本地文件路径混入远程 source_url，也不要用旧本地 db 的
        # obsolete 列表去删除文件（远程仍可能保留这些文件）。
        local.db.source_url = ""
        local.db.obsolete_current = set()
        local.db.obsolete_files = {}
        local.db.replaced_by = {}
        if db is None:
            log.warning("无法获取远程更新站元数据，退回使用本地 db.xml.gz 的官方条目（可能已过期）")
            local.db.source_url = str(Path(install_dir) / "db.xml.gz")
            return local.db
        remote_obsolete = set(db.obsolete_current)
        db.merge(local.db)
        db.obsolete_current = remote_obsolete
    return db
