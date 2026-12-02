"""只下载 ZIP 中发生变化的成员，实现“增量更新”。

思路：完整包本身就是一个 ZIP。读取它末尾的中央目录（约几百 KB），逐项比较
本地文件的大小与 CRC-32；只对新增/变化的成员发起 HTTP Range 请求，解压后
按原路径替换。这样既保留完整包的精确文件集合（包括 Java 运行时和启动器），
又不需要每次都下载约 673 MB。

成员数据通过 Range 独立下载并校验 CRC-32；全部就绪后才写入安装目录，失败可回滚。
"""

from __future__ import annotations

import bz2
import hashlib
import json
import logging
import lzma
import os
import re
import shutil
import struct
import threading
import time
import zlib
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .downloader import DownloadCancelled
from .net import HttpClient
from .sitedb import SiteDb
from .updater_checksum import UpdaterChecksumError, match_checksum
from .util import path_is_within

log = logging.getLogger(__name__)

EOCD_SIG = b"PK\x05\x06"
ZIP64_EOCD_SIG = b"PK\x06\x06"
ZIP64_LOCATOR_SIG = b"PK\x06\x07"
CENTRAL_SIG = b"PK\x01\x02"
LOCAL_SIG = b"PK\x03\x04"

MANIFEST_NAME = ".fiji-pack-updater-package.json"
LAUNCHERS = ("fiji-windows-x64.exe", "fiji.bat", "fiji", "ImageJ-win64.exe", "fiji.exe")
IGNORED_DIR_NAMES = {"__macosx"}
IGNORED_ENTRY_NAMES = {".ds_store", "desktop.ini"}

# 本地缓存，不参与完整包比较，也不写入包清单
LOCAL_CACHE_FILES = {".checksums"}
# 本地更新站数据库：本地有修改时保留，避免丢失自定义更新站
LOCAL_METADATA_FILES = {"db.xml.gz"}

ProgressCallback = Callable[[int, int, float, Optional[float]], None]

MEMBER_ATTEMPTS = 4
MEMBER_RETRY_DELAYS = (1.0, 3.0, 6.0, 10.0)
READ_CHUNK = 64 * 1024
HEADER_SLACK = 4096
REQUEST_INTERVAL = 0.15
LARGE_MEMBER_COUNT = 100
RATE_LIMIT_COOLDOWN = 10.0
RESUME_THRESHOLD = 256 * 1024
RESUME_CHUNK = 8 * 1024 * 1024
RESUME_ATTEMPTS = 40


class PackageError(Exception):
    pass


class PackageRangeUnsupported(PackageError):
    pass


class PackageUnsafePath(PackageError):
    pass


class MemberError(PackageError):
    pass


@dataclass(frozen=True)
class ZipMember:
    name: str                    # ZIP 内路径，例如 Fiji/jars/x.jar
    rel_path: str                # 安装目录内相对路径（POSIX 分隔符），例如 jars/x.jar
    crc32: int
    compressed_size: int
    uncompressed_size: int
    method: int
    flags: int
    local_header_offset: int
    date_time: tuple[int, int, int, int, int, int]
    is_dir: bool = False

    @property
    def encrypted(self) -> bool:
        return bool(self.flags & 0x1)

    @property
    def supported(self) -> bool:
        return self.method in (0, 8, 12, 14)


@dataclass
class ZipPackage:
    url: str
    size: int
    members: list[ZipMember] = field(default_factory=list)
    dirs: list[str] = field(default_factory=list)
    prefix: str = ""
    cd_raw: bytes = b""
    source_base: str = ""

    @property
    def files(self) -> list[ZipMember]:
        return [m for m in self.members if not m.is_dir]

    def rel_set(self) -> set[str]:
        return {m.rel_path.lower() for m in self.files}

    def cd_sha256(self) -> str:
        return hashlib.sha256(self.cd_raw).hexdigest()


@dataclass
class PreservedFile:
    rel_path: str
    path: Path
    reason: str
    metadata: bool = False


@dataclass
class ManifestData:
    sha512: str = ""
    schema: int = 2
    # rel_path -> {"size": int, "crc32": int}
    files: dict[str, dict] = field(default_factory=dict)
    # 旧清单中的全部路径（schema 1 只有路径）
    paths: set[str] = field(default_factory=set)
    preserved: list[str] = field(default_factory=list)

    def record(self, rel_path: str) -> Optional[dict]:
        return self.files.get(rel_path)

    def has_path(self, rel_path: str) -> bool:
        return rel_path in self.paths or rel_path in self.files


@dataclass
class UpdatePlan:
    package: ZipPackage
    changed: list[ZipMember] = field(default_factory=list)   # 需要下载的文件（含本地缺失）
    missing: list[ZipMember] = field(default_factory=list)
    removals: list[Path] = field(default_factory=list)
    preserved: list[PreservedFile] = field(default_factory=list)
    preserved_metadata: list[PreservedFile] = field(default_factory=list)
    preserved_removals: list[PreservedFile] = field(default_factory=list)
    # 旧版本与已安装的当前版本冲突：即使本地修改过也移入备份，避免启动时报
    # “Multiple obsolete versions” 错误
    forced_removals: list[PreservedFile] = field(default_factory=list)
    skipped_conflicts: list[tuple[ZipMember, Path]] = field(default_factory=list)
    skipped_runtime: list[str] = field(default_factory=list)
    unchanged: int = 0
    up_to_date: int = 0
    unverified: int = 0
    overwritten_modified: int = 0
    total_compressed: int = 0
    total_uncompressed: int = 0

    @property
    def has_work(self) -> bool:
        return bool(self.changed or self.removals or self.preserved
                    or self.preserved_metadata or self.preserved_removals)

    @property
    def all_preserved(self) -> list[PreservedFile]:
        return [*self.preserved, *self.preserved_metadata, *self.preserved_removals]


# --------------------------------------------------------------------------
# ZIP 中央目录
# --------------------------------------------------------------------------

def _read_range(client: HttpClient, url: str, start: int, end: int,
                timeout: float) -> bytes:
    """读取闭区间 [start, end]；必须得到完整长度。"""
    if start < 0 or end < start:
        raise PackageError(f"无效的 Range：{start}-{end}")
    conn, resp, _ = client.open(url, headers={"Range": f"bytes={start}-{end}"},
                                timeout=timeout)
    try:
        if resp.status == 200 and start != 0:
            raise PackageRangeUnsupported("服务器忽略了 Range 请求")
        if resp.status not in (200, 206):
            raise PackageError(f"HTTP {resp.status}")
        if resp.status == 206:
            value = resp.getheader("Content-Range") or ""
            match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", value)
            if match and int(match.group(1)) != start:
                raise PackageError(f"Content-Range 起点不符：{value}")
        want = end - start + 1
        data = resp.read(want + 1)
        if len(data) > want:
            data = data[:want]
        if len(data) != want:
            raise PackageError(f"读取不完整：{len(data)}/{want} 字节")
        return data
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _open_range(client: HttpClient, url: str, start: int, end: int,
                timeout: float):
    conn, resp, _ = client.open(url, headers={"Range": f"bytes={start}-{end}"},
                                timeout=timeout)
    try:
        if resp.status == 200 and start != 0:
            raise PackageRangeUnsupported("服务器忽略了 Range 请求")
        if resp.status not in (200, 206):
            raise PackageError(f"HTTP {resp.status}")
        if resp.status == 206:
            value = resp.getheader("Content-Range") or ""
            match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", value)
            if match and int(match.group(1)) != start:
                raise PackageError(f"Content-Range 起点不符：{value}")
        return conn, resp, end - start + 1
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        raise


def _parse_eocd(tail: bytes, file_size: int) -> tuple[int, int, int]:
    """返回 (中央目录偏移, 大小, 条目数)。支持 ZIP64。"""
    length = len(tail)
    base = file_size - length
    search = length
    eocd_idx = -1
    while True:
        idx = tail.rfind(EOCD_SIG, 0, search)
        if idx < 0:
            break
        search = idx
        if idx + 22 <= length:
            comment_len = struct.unpack_from("<H", tail, idx + 20)[0]
            if idx + 22 + comment_len == length:
                eocd_idx = idx
                break
    if eocd_idx < 0:
        raise PackageError("找不到 ZIP 结束记录（EOCD），文件可能不是有效 ZIP")
    (_sig, disk, cd_disk, entries_disk, entries_total,
     cd_size, cd_offset, _comment_len) = struct.unpack_from("<IHHHHIIH", tail, eocd_idx)

    if (cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF
            or entries_total == 0xFFFF or disk == 0xFFFF):
        locator_idx = eocd_idx - 20
        if locator_idx < 0 or tail[locator_idx:locator_idx + 4] != ZIP64_LOCATOR_SIG:
            raise PackageError("ZIP64 目录缺少定位记录")
        zip64_offset = struct.unpack_from("<Q", tail, locator_idx + 8)[0]
        record = _slice_from_tail(tail, base, zip64_offset, 56)
        if record[:4] != ZIP64_EOCD_SIG:
            raise PackageError("ZIP64 结束记录签名错误")
        (entries_total, cd_size, cd_offset) = struct.unpack_from("<QQQ", record, 32)
        # 记录布局：4 签名 + 8 记录大小 + 2+2+4 + 8+8 + 8+8 + 8+8；条目数/大小/偏移在 32 起
    return int(cd_offset), int(cd_size), int(entries_total)


def _slice_from_tail(tail: bytes, base: int, offset: int, size: int) -> bytes:
    start = offset - base
    if start < 0 or start + size > len(tail):
        raise PackageError("ZIP64 记录不在已读取的尾部数据中")
    return tail[start:start + size]


def _decode_name(raw: bytes, flags: int) -> str:
    if flags & 0x800:
        return raw.decode("utf-8", "replace")
    try:
        return raw.decode("cp437")
    except UnicodeDecodeError:
        return raw.decode("latin-1", "replace")


def _dos_datetime(dos_time: int, dos_date: int) -> tuple[int, int, int, int, int, int]:
    year = ((dos_date >> 9) & 0x7F) + 1980
    month = (dos_date >> 5) & 0x0F
    day = dos_date & 0x1F
    hour = (dos_time >> 11) & 0x1F
    minute = (dos_time >> 5) & 0x3F
    second = (dos_time & 0x1F) * 2
    if not (1980 <= year <= 2107 and 1 <= month <= 12 and 1 <= day <= 31):
        return (1980, 1, 1, 0, 0, 0)
    return (year, month, day, hour, minute, second)


def _parse_central_directory(raw: bytes) -> list[ZipMember]:
    entries: list[ZipMember] = []
    pos = 0
    total = len(raw)
    while pos < total:
        if pos + 46 > total or raw[pos:pos + 4] != CENTRAL_SIG:
            raise PackageError(f"中央目录格式错误（偏移 {pos}）")
        (sig, ver_made, ver_need, flags, method, dos_time, dos_date,
         crc, csize, usize, nlen, elen, clen, disk_start, int_attr,
         ext_attr, local_offset) = struct.unpack_from("<IHHHHHHIIIHHHHHII", raw, pos)
        name_start = pos + 46
        name_end = name_start + nlen
        extra_end = name_end + elen
        comment_end = extra_end + clen
        if comment_end > total:
            raise PackageError("中央目录条目长度越界")
        raw_name = raw[name_start:name_end]
        extra = raw[name_end:extra_end]
        name = _decode_name(raw_name, flags).replace("\\", "/")

        # ZIP64 扩展字段：0x0001，按需出现的顺序为大小、压缩大小、偏移、磁盘号
        need64 = (usize == 0xFFFFFFFF or csize == 0xFFFFFFFF
                  or local_offset == 0xFFFFFFFF or disk_start == 0xFFFF)
        if need64:
            values: list[int] = []
            epos = 0
            while epos + 4 <= len(extra):
                tag, size = struct.unpack_from("<HH", extra, epos)
                data = extra[epos + 4:epos + 4 + size]
                if tag == 0x0001:
                    vpos = 0
                    if usize == 0xFFFFFFFF and vpos + 8 <= len(data):
                        usize = struct.unpack_from("<Q", data, vpos)[0]
                        vpos += 8
                    if csize == 0xFFFFFFFF and vpos + 8 <= len(data):
                        csize = struct.unpack_from("<Q", data, vpos)[0]
                        vpos += 8
                    if local_offset == 0xFFFFFFFF and vpos + 8 <= len(data):
                        local_offset = struct.unpack_from("<Q", data, vpos)[0]
                        vpos += 8
                    if disk_start == 0xFFFF and vpos + 4 <= len(data):
                        disk_start = struct.unpack_from("<I", data, vpos)[0]
                        vpos += 4
                    break
                epos += 4 + size

        is_dir = name.endswith("/") or (ext_attr & 0x10) != 0
        entries.append(ZipMember(
            name=name, rel_path="", crc32=int(crc), compressed_size=int(csize),
            uncompressed_size=int(usize), method=int(method), flags=int(flags),
            local_header_offset=int(local_offset),
            date_time=_dos_datetime(dos_time, dos_date), is_dir=is_dir,
        ))
        pos = comment_end
    return entries


def _detect_prefix(members: list[ZipMember]) -> str:
    tops = {m.name.split("/", 1)[0] for m in members if "/" in m.name}
    if not tops:
        return ""
    candidates: list[str] = []
    for top in sorted(tops):
        prefix = top + "/"
        if any(m.name == prefix + "jars/" or m.name.startswith(prefix + "jars/")
               for m in members):
            candidates.append(top)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        if len(tops) == 1:
            return next(iter(tops))
        return ""
    # 多个候选：优先带启动器的那个
    for top in candidates:
        prefix = top + "/"
        if any(m.name == prefix + launcher or m.name.startswith(prefix + launcher + ".")
               for m in members for launcher in LAUNCHERS):
            return top
    return candidates[0]


def _normalize_rel(rel: str) -> str:
    rel = rel.replace("\\", "/")
    if not rel or rel.startswith("/") or "\x00" in rel:
        raise PackageUnsafePath(f"不安全的压缩包路径：{rel!r}")
    parts: list[str] = []
    for part in rel.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or re.match(r"^[A-Za-z]:$", part):
            raise PackageUnsafePath(f"不安全的压缩包路径：{rel!r}")
        parts.append(part)
    if not parts:
        raise PackageUnsafePath(f"不安全的压缩包路径：{rel!r}")
    return "/".join(parts)


def local_path(install_dir: Path, rel: str) -> Path:
    path = Path(install_dir).joinpath(*rel.split("/"))
    if not path_is_within(path, install_dir):
        raise PackageUnsafePath(f"路径越出安装目录：{rel!r}")
    return path


def fetch_package(url: str, size: int, client: HttpClient,
                  timeout: float = 65) -> ZipPackage:
    """读取远端 ZIP 的中央目录并生成文件清单（只下载约几十到几百 KB）。"""
    if not size or size < 22:
        raise PackageError("ZIP 大小异常")
    tail_len = min(size, 65557 + 1024)
    tail_start = size - tail_len
    tail = _read_range(client, url, tail_start, size - 1, timeout)
    cd_offset, cd_size, count = _parse_eocd(tail, size)
    if cd_size <= 0 or cd_offset < 0 or cd_offset + cd_size > size:
        raise PackageError("中央目录位置无效")
    cd_raw = _read_range(client, url, cd_offset, cd_offset + cd_size - 1, timeout)
    members = _parse_central_directory(cd_raw)
    if not members:
        raise PackageError("ZIP 中央目录为空")
    if count and count != len(members):
        log.warning("ZIP 条目数不一致：EOCD 记录 %d，实际解析 %d", count, len(members))
    prefix = _detect_prefix(members)
    package = ZipPackage(url=url, size=size, members=members, cd_raw=cd_raw,
                         prefix=prefix)
    seen: set[str] = set()
    for member in members:
        if member.is_dir:
            rel = member.name[len(prefix) + 1:] if prefix and member.name.startswith(prefix + "/") else member.name
            rel = rel.rstrip("/")
            if rel:
                package.dirs.append(_normalize_rel(rel))
            continue
        if prefix:
            if not member.name.startswith(prefix + "/"):
                raise PackageError(f"ZIP 成员不在预期目录 {prefix}/ 下：{member.name}")
            rel = member.name[len(prefix) + 1:]
        else:
            rel = member.name
        rel = _normalize_rel(rel)
        base_name = rel.rsplit("/", 1)[-1].lower()
        if base_name in IGNORED_ENTRY_NAMES or any(
                part.lower() in IGNORED_DIR_NAMES for part in rel.split("/")[:-1]):
            continue
        if rel.lower() in seen:
            raise PackageError(f"ZIP 内存在重复路径：{rel}")
        seen.add(rel.lower())
        object.__setattr__(member, "rel_path", rel)
    return package


# --------------------------------------------------------------------------
# 本地比对
# --------------------------------------------------------------------------

def _crc32_file(path: Path, cancel: Optional[threading.Event] = None) -> int:
    crc = 0
    with open(path, "rb") as fh:
        while True:
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled("已取消")
            block = fh.read(1024 * 1024)
            if not block:
                break
            crc = zlib.crc32(block, crc)
    return crc & 0xFFFFFFFF


def _versioned_jar_family(filename: str) -> Optional[str]:
    if not filename.lower().endswith(".jar"):
        return None
    stem = filename[:-4]
    # 支持 1.2.3、20240303（日期型）等版本后缀
    match = re.match(
        r"^(.*?)-v?((?:\d+[.\-_])+\d+[A-Za-z0-9.+_-]*|\d{6,}[A-Za-z0-9.+_-]*)$",
        stem)
    return match.group(1).lower() if match else None


def manifest_path(install_dir: Path) -> Path:
    return Path(install_dir) / MANIFEST_NAME


def _record_crc(value: object) -> int:
    if isinstance(value, int):
        return value & 0xFFFFFFFF
    text = str(value or "").strip().lower()
    try:
        return int(text, 16)
    except ValueError:
        try:
            return int(text) & 0xFFFFFFFF
        except ValueError:
            return -1


def read_manifest(install_dir: Path) -> Optional[ManifestData]:
    path = manifest_path(install_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        log.warning("无法读取包清单：%s", path)
        return None
    if not isinstance(data, dict):
        return None
    files = data.get("files")
    manifest = ManifestData(
        sha512=str(data.get("sha512") or "").lower(),
        schema=int(data.get("schema") or 1),
        preserved=[str(item) for item in (data.get("preserved") or []) if item],
    )
    if isinstance(files, dict):
        for rel, record in files.items():
            if not isinstance(record, dict):
                continue
            try:
                size = int(record.get("size"))
            except (TypeError, ValueError):
                continue
            manifest.files[str(rel)] = {"size": size, "crc32": _record_crc(record.get("crc32"))}
            manifest.paths.add(str(rel))
        return manifest
    if isinstance(files, list):
        manifest.schema = 1
        manifest.paths = {str(item) for item in files if item}
        return manifest
    return None


def manifest_records(package: ZipPackage,
                     skipped: Optional[set[str]] = None) -> dict[str, dict]:
    """完整包目标状态的每文件大小/CRC（写入清单，用于下次判断本地是否被修改）。"""
    records: dict[str, dict] = {}
    skipped = skipped or set()
    for member in package.files:
        rel = member.rel_path
        if rel in skipped:
            continue
        if rel in LOCAL_CACHE_FILES or rel in LOCAL_METADATA_FILES:
            continue
        records[rel] = {"size": member.uncompressed_size, "crc32": member.crc32}
    return records


def write_manifest(install_dir: Path, sha512: str, records: dict[str, dict],
                   preserved: Optional[list[str]] = None) -> None:
    files = {
        rel: {"size": int(record.get("size", -1)),
              "crc32": f"{int(record.get('crc32', -1)) & 0xFFFFFFFF:08x}"}
        for rel, record in records.items()
    }
    data = {
        "schema": 2,
        "sha512": (sha512 or "").lower(),
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "files": dict(sorted(files.items())),
        "preserved": sorted(set(preserved or [])),
    }
    path = manifest_path(install_dir)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _detect_prefix_names(names: list[str]) -> str:
    tops = {name.split("/", 1)[0] for name in names if "/" in name}
    if not tops:
        return ""
    candidates: list[str] = []
    for top in sorted(tops):
        prefix = top + "/"
        if any(name == prefix + "jars/" or name.startswith(prefix + "jars/") for name in names):
            candidates.append(top)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        return next(iter(tops)) if len(tops) == 1 else ""
    for top in candidates:
        prefix = top + "/"
        if any(name == prefix + launcher or name.startswith(prefix + launcher + ".")
               for name in names for launcher in LAUNCHERS):
            return top
    return candidates[0]


def _scan_local_versioned_jars(install_dir: Path,
                               new_rel: set[str]) -> list[tuple[str, Path, str]]:
    """返回本地存在、但不在新包中的“带版本号 jar”：[(rel, path, family)]。"""
    found: list[tuple[str, Path, str]] = []
    for sub in ("jars", "plugins"):
        root = Path(install_dir) / sub
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if not d.lower().startswith(("_copilotj_backup", "update", "obsolete"))]
            for name in filenames:
                if not name.lower().endswith(".jar"):
                    continue
                family = _versioned_jar_family(name)
                if not family:
                    continue
                rel = Path(dirpath, name).relative_to(install_dir).as_posix()
                if rel.lower() in new_rel:
                    continue
                found.append((rel, Path(install_dir).joinpath(*rel.split("/")), family))
    return found


def _classify_local(path: Path, rel: str, manifest: Optional[ManifestData],
                    site_db: Optional[SiteDb],
                    cancel: Optional[threading.Event]) -> str:
    """判断本地文件相对“官方历史”的状态。

    返回：missing / current_site / unmodified / modified / unverified
    - current_site：内容等于更新站当前版本（即使完整包重打包导致 CRC 不同）
    - unmodified：官方当前或历史版本，可安全更新
    - modified：无法证明是官方版本（用户修改）
    - unverified：既无更新站元数据，也无旧清单
    """
    if not path.is_file():
        return "missing"
    record = manifest.record(rel) if manifest is not None else None
    if record is not None:
        try:
            size = path.stat().st_size
            crc = _crc32_file(path, cancel)
        except OSError:
            return "modified"
        if size == int(record.get("size", -1)) and crc == int(record.get("crc32", -1)):
            # 与上次安装的完整包目标一致：可信的“未修改”基线（也能识别重打包的官方 jar）
            return "unmodified"

    known = site_db.known(rel) if site_db is not None else set()
    if known:
        try:
            status = match_checksum(
                rel, path, known,
                site_db.current_checksum.get(rel) if site_db else None,
                cancel)
        except InterruptedError as exc:
            raise DownloadCancelled("已取消") from exc
        except UpdaterChecksumError as exc:
            log.warning("无法计算校验和，按本地修改处理：%s（%s）", rel, exc)
            return "modified"
        if status is not None:
            return status
        return "modified"
    if record is not None:
        return "modified"
    return "unverified"


def _ensure_supported(member: ZipMember) -> None:
    if member.encrypted:
        raise PackageError(f"ZIP 成员已加密，无法增量更新：{member.rel_path}")
    if not member.supported:
        raise PackageError(
            f"不支持的 ZIP 压缩方式 {member.method}：{member.rel_path}（请改用完整包模式）")


def _site_tracks(site_db: Optional[SiteDb], rel: str) -> bool:
    if site_db is None:
        return False
    return rel in site_db.files or bool(site_db.known(rel))


def _is_runtime_path(rel: str) -> bool:
    return rel.startswith("java/") or rel in LAUNCHERS


def build_plan(install_dir: Path, package: ZipPackage,
               manifest: Optional[ManifestData] = None,
               site_db: Optional[SiteDb] = None,
               preserve_modified: bool = True,
               only_site_files: bool = False,
               cancel: Optional[threading.Event] = None) -> UpdatePlan:
    plan = UpdatePlan(package=package)
    new_rel_lower = {m.rel_path.lower(): m for m in package.files}

    # “只更新更新站文件”模式：跳过更新站未跟踪的文件（Java 运行时、启动器等）。
    skipped_new: set[str] = set()
    if only_site_files:
        for member in package.files:
            rel = member.rel_path
            if rel in LOCAL_CACHE_FILES or rel in LOCAL_METADATA_FILES:
                continue
            if site_db is not None:
                if not _site_tracks(site_db, rel):
                    skipped_new.add(rel.lower())
            elif _is_runtime_path(rel):
                skipped_new.add(rel.lower())

    new_families: dict[str, set[str]] = {}
    for member in package.files:
        if member.rel_path.lower() in skipped_new:
            continue
        name = member.rel_path.rsplit("/", 1)[-1]
        family = _versioned_jar_family(name)
        if family:
            new_families.setdefault(family, set()).add(name.lower())

    removal_paths: set[Path] = set()
    preserved_removal_paths: set[Path] = set()

    # 1) 先评估本地同族旧 jar：官方旧版可移除；修改/未知则保留并阻止安装同族新文件
    family_conflicts: dict[str, Path] = {}
    for rel, path, family in _scan_local_versioned_jars(install_dir, set(new_rel_lower)):
        status = _classify_local(path, rel, manifest, site_db, cancel)
        if family not in new_families:
            # 新包没有同族文件：交给旧清单/普通删除逻辑处理
            continue
        if status in ("unmodified", "current_site") or not preserve_modified:
            if path not in removal_paths:
                plan.removals.append(path)
                removal_paths.add(path)
        else:
            family_conflicts.setdefault(family, path)
            if path not in preserved_removal_paths:
                plan.preserved_removals.append(PreservedFile(
                    rel_path=rel, path=path, reason="同族旧版本无法确认是否被修改"))
                preserved_removal_paths.add(path)

    # 2) 逐项处理完整包成员
    for member in package.files:
        rel = member.rel_path
        try:
            target = local_path(install_dir, rel)
        except PackageUnsafePath as exc:
            raise PackageError(str(exc)) from exc
        if target.is_dir():
            raise PackageError(f"无法替换：本地路径是目录：{rel}")

        if rel in LOCAL_CACHE_FILES:
            # 本地更新器缓存：不参与下载/清单/删除
            continue

        if rel in LOCAL_METADATA_FILES:
            if not target.is_file():
                _ensure_supported(member)
                plan.changed.append(member)
                plan.missing.append(member)
                plan.total_compressed += member.compressed_size
                plan.total_uncompressed += member.uncompressed_size
            else:
                try:
                    same = (target.stat().st_size == member.uncompressed_size
                            and _crc32_file(target, cancel) == member.crc32)
                except OSError:
                    same = False
                if same:
                    plan.unchanged += 1
                else:
                    # 保留自定义更新站条目（CopilotJ 等）
                    plan.preserved_metadata.append(PreservedFile(
                        rel_path=rel, path=target, reason="本地更新站数据库（自定义站点）",
                        metadata=True))
            continue

        if rel.lower() in skipped_new:
            if target.is_file():
                try:
                    same = (target.stat().st_size == member.uncompressed_size
                            and _crc32_file(target, cancel) == member.crc32)
                except OSError:
                    same = False
                if same:
                    plan.unchanged += 1
                    continue
            # 只统计“本来需要更新但被跳过”的文件，避免把未变化的运行时文件也算进去
            plan.skipped_runtime.append(rel)
            continue

        name = rel.rsplit("/", 1)[-1]
        family = _versioned_jar_family(name)
        if (not target.is_file()) and family and family in family_conflicts:
            local_old = family_conflicts[family]
            plan.skipped_conflicts.append((member, local_old))
            log.warning("跳过同族新文件 %s：本地有无法确认是否被修改的 %s",
                        rel, local_old.name)
            continue

        if not target.is_file():
            _ensure_supported(member)
            plan.changed.append(member)
            plan.missing.append(member)
            plan.total_compressed += member.compressed_size
            plan.total_uncompressed += member.uncompressed_size
            continue

        try:
            same = (target.stat().st_size == member.uncompressed_size
                    and _crc32_file(target, cancel) == member.crc32)
        except OSError:
            same = False
        if same:
            plan.unchanged += 1
            continue

        status = _classify_local(target, rel, manifest, site_db, cancel)
        if status == "current_site":
            plan.up_to_date += 1
            continue
        if status == "unmodified":
            _ensure_supported(member)
            plan.changed.append(member)
            plan.total_compressed += member.compressed_size
            plan.total_uncompressed += member.uncompressed_size
            continue
        if status == "modified":
            if preserve_modified:
                plan.preserved.append(PreservedFile(
                    rel_path=rel, path=target, reason="本地修改"))
            else:
                plan.overwritten_modified += 1
                _ensure_supported(member)
                plan.changed.append(member)
                plan.total_compressed += member.compressed_size
                plan.total_uncompressed += member.uncompressed_size
            continue
        # unverified：首次运行/没有元数据，按用户选择更新
        plan.unverified += 1
        _ensure_supported(member)
        plan.changed.append(member)
        plan.total_compressed += member.compressed_size
        plan.total_uncompressed += member.uncompressed_size

    # 3) 旧清单中有、但新包中已删除的文件
    if manifest is not None:
        for rel in sorted(manifest.paths):
            try:
                rel = _normalize_rel(rel)
            except PackageUnsafePath:
                continue
            if rel.lower() in new_rel_lower:
                continue
            if rel in LOCAL_CACHE_FILES or rel in LOCAL_METADATA_FILES:
                continue
            try:
                path = local_path(install_dir, rel)
            except PackageUnsafePath:
                continue
            if not path.is_file():
                continue
            if path in removal_paths or path in preserved_removal_paths:
                continue
            status = _classify_local(path, rel, manifest, site_db, cancel)
            if status in ("unmodified", "current_site") or not preserve_modified:
                plan.removals.append(path)
                removal_paths.add(path)
            elif status in ("modified", "unverified"):
                plan.preserved_removals.append(PreservedFile(
                    rel_path=rel, path=path, reason="完整包已移除但本地有修改"))
                preserved_removal_paths.add(path)

    # 4) 更新站已移除（db 中没有当前版本）的文件：与官方更新器一致地清理
    if site_db is not None:
        for raw_rel in sorted(site_db.obsolete_current):
            try:
                rel = _normalize_rel(raw_rel)
            except PackageUnsafePath:
                continue
            if rel.lower() in new_rel_lower:
                continue
            if rel in LOCAL_CACHE_FILES or rel in LOCAL_METADATA_FILES:
                continue
            try:
                path = local_path(install_dir, rel)
            except PackageUnsafePath:
                continue
            if not path.is_file():
                continue
            if path in removal_paths or path in preserved_removal_paths:
                continue
            status = _classify_local(path, rel, manifest, site_db, cancel)
            if status in ("unmodified", "current_site") or not preserve_modified:
                plan.removals.append(path)
                removal_paths.add(path)
            elif status in ("modified", "unverified"):
                plan.preserved_removals.append(PreservedFile(
                    rel_path=rel, path=path, reason="更新站已移除但本地有修改"))
                preserved_removal_paths.add(path)

    # 5) 旧版本文件（previous-version）如果其当前版本已安装，必须移走，
    #    否则 Fiji/Jaunch 会报 "Multiple obsolete versions ... exist"。
    if site_db is not None and site_db.replaced_by:
        will_install = {m.rel_path.lower() for m in plan.changed}
        skipped_conflict_rels = {m.rel_path.lower()
                                 for m, _ in plan.skipped_conflicts}
        installed_current: set[str] = set()
        for member in package.files:
            low = member.rel_path.lower()
            if low in skipped_conflict_rels:
                continue
            try:
                present = local_path(install_dir, member.rel_path).is_file()
            except PackageUnsafePath:
                present = False
            if present or low in will_install:
                installed_current.add(low)
        for old_raw, current_raw in sorted(site_db.replaced_by.items()):
            try:
                old_rel = _normalize_rel(old_raw)
                cur_rel = _normalize_rel(current_raw)
            except PackageUnsafePath:
                continue
            if old_rel.lower() in new_rel_lower:
                continue
            if old_rel in LOCAL_CACHE_FILES or old_rel in LOCAL_METADATA_FILES:
                continue
            if cur_rel.lower() not in installed_current:
                continue
            try:
                old_path = local_path(install_dir, old_rel)
            except PackageUnsafePath:
                continue
            if not old_path.is_file() or old_path in removal_paths:
                continue
            status = _classify_local(old_path, old_rel,
                                     manifest, site_db, cancel)
            # 之前若被“同族冲突/清单”逻辑判定为保留，改为移入备份
            if old_path in preserved_removal_paths:
                plan.preserved_removals = [
                    item for item in plan.preserved_removals
                    if item.path != old_path]
                preserved_removal_paths.discard(old_path)
            plan.removals.append(old_path)
            removal_paths.add(old_path)
            if status not in ("unmodified", "current_site"):
                plan.forced_removals.append(PreservedFile(
                    rel_path=old_rel, path=old_path,
                    reason="旧版本与已安装的当前版本冲突，已移入备份"))

    return plan


def manifest_records_from_zip(zip_path: Path) -> dict[str, dict]:
    """完整包更新后，从刚下载的 ZIP 生成清单记录（目标状态 CRC）。"""
    import zipfile

    with zipfile.ZipFile(zip_path) as archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        prefix = _detect_prefix_names([info.filename for info in infos])
        records: dict[str, dict] = {}
        for info in infos:
            name = info.filename
            if prefix:
                if not name.startswith(prefix + "/"):
                    continue
                name = name[len(prefix) + 1:]
            try:
                rel = _normalize_rel(name)
            except PackageUnsafePath:
                continue
            if rel in LOCAL_CACHE_FILES or rel in LOCAL_METADATA_FILES:
                continue
            records[rel] = {"size": info.file_size, "crc32": info.CRC & 0xFFFFFFFF}
        return records


# --------------------------------------------------------------------------
# 下载变化的成员
# --------------------------------------------------------------------------

class _Downloader:
    def __init__(self, members: list[ZipMember], urls: list[str], stage_root: Path,
                 connections: int, progress: Optional[ProgressCallback],
                 cancel: threading.Event, timeout: float, file_size: int):
        self.members = members
        self.urls = urls
        self.stage_root = stage_root
        self.connections = max(1, min(12, int(connections)))
        # 大量小文件时降低并发，避免官方源返回 403（超过约 16 个连接会限流）
        self.workers = max(1, min(self.connections,
                                  4 if len(members) >= LARGE_MEMBER_COUNT
                                  else self.connections))
        self.progress = progress
        self.cancel = cancel
        self.timeout = timeout
        self.file_size = max(0, int(file_size))
        self.client = HttpClient(timeout=timeout)
        self._lock = threading.Lock()
        self._done = 0
        self._last_report = 0.0
        self._samples: deque[tuple[float, int]] = deque()
        self._failed = threading.Event()
        self._first_error: Optional[BaseException] = None
        self._finished = threading.Event()
        # 请求节流 + 403/429 冷却
        self._gate = threading.Semaphore(self.workers)
        self._cooldown_until = 0.0
        self._next_request_at = 0.0
        # 镜像健康度：失败越多越靠后，避免一直撞上不稳定的镜像
        self._base_failures = {url: 0 for url in urls}
        self._url_order = {url: index for index, url in enumerate(urls)}
        self._resumed_members: set[str] = set()
        self._data_offsets: dict[str, int] = {}

    @property
    def total(self) -> int:
        return sum(m.compressed_size for m in self.members)

    def run(self) -> None:
        if not self.members:
            return
        queue = deque(range(len(self.members)))
        queue_lock = threading.Lock()

        def worker() -> None:
            while not self.cancel.is_set() and not self._failed.is_set():
                with queue_lock:
                    if not queue:
                        return
                    index = queue.popleft()
                try:
                    self._fetch_member(index)
                except DownloadCancelled:
                    self._failed.set()
                    return
                except PackageRangeUnsupported as exc:
                    self._record_error(exc)
                    self._failed.set()
                    return
                except Exception as exc:  # noqa: BLE001
                    self._record_error(exc)
                    self._failed.set()
                    return

        threads = [threading.Thread(target=worker, name=f"pkg-dl-{i}", daemon=True)
                   for i in range(min(self.workers, len(self.members)))]
        monitor = threading.Thread(target=self._monitor, name="pkg-dl-monitor", daemon=True)
        for thread in threads:
            thread.start()
        monitor.start()
        for thread in threads:
            while thread.is_alive():
                thread.join(0.2)
        self._finished.set()
        monitor.join(timeout=2)
        if self.cancel.is_set():
            raise DownloadCancelled("已取消")
        if self._first_error is not None:
            raise self._first_error
        self._report(force=True)

    def _record_error(self, exc: BaseException) -> None:
        with self._lock:
            if self._first_error is None:
                self._first_error = exc

    def _dest(self, member: ZipMember) -> Path:
        return self.stage_root.joinpath(*member.rel_path.split("/"))

    # ------------------------------------------------------------------
    # 请求节流 / 冷却 / 镜像健康
    # ------------------------------------------------------------------
    def _enter_request(self) -> None:
        self._gate.acquire()
        try:
            while True:
                if self.cancel.is_set():
                    raise DownloadCancelled("已取消")
                with self._lock:
                    now = time.monotonic()
                    wait = max(self._cooldown_until - now,
                               self._next_request_at - now, 0.0)
                    if wait <= 0:
                        self._next_request_at = now + REQUEST_INTERVAL
                        return
                if self.cancel.wait(min(wait, 5.0)):
                    raise DownloadCancelled("已取消")
        except Exception:
            self._gate.release()
            raise

    def _leave_request(self) -> None:
        self._gate.release()

    def _set_cooldown(self, seconds: float) -> None:
        with self._lock:
            self._cooldown_until = max(self._cooldown_until,
                                       time.monotonic() + seconds)

    def _ordered_urls(self) -> list[str]:
        with self._lock:
            return sorted(
                self.urls,
                key=lambda url: (self._base_failures.get(url, 0),
                                 self._url_order.get(url, 0)))

    def _note_failure(self, url: str) -> None:
        with self._lock:
            self._base_failures[url] = self._base_failures.get(url, 0) + 1

    def _note_success(self, url: str) -> None:
        with self._lock:
            self._base_failures[url] = max(0, self._base_failures.get(url, 0) - 1)

    def _fetch_member(self, index: int) -> None:
        member = self.members[index]
        dest = self._dest(member)
        if dest.is_file() and dest.stat().st_size == member.uncompressed_size:
            try:
                if _crc32_file(dest, self.cancel) == member.crc32:
                    with self._lock:
                        self._done += member.compressed_size
                    return
            except DownloadCancelled:
                raise
        dest.parent.mkdir(parents=True, exist_ok=True)
        resumable = member.compressed_size >= RESUME_THRESHOLD
        attempts = RESUME_ATTEMPTS if resumable else MEMBER_ATTEMPTS
        last_error: Optional[BaseException] = None
        for attempt in range(1, attempts + 1):
            if self.cancel.is_set():
                raise DownloadCancelled("已取消")
            urls = self._ordered_urls()
            url = urls[(attempt - 1) % len(urls)]
            attempt_bytes = [0]
            try:
                self._extract(member, url, dest, attempt_bytes)
                self._note_success(url)
                return
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                self._note_failure(url)
                # 大文件的压缩数据会保留在 .compressed.part 中，进度不复位；
                # 小文件的临时文件失败即删除，需要回退进度。
                if not resumable:
                    with self._lock:
                        self._done = max(0, self._done - attempt_bytes[0])
                last_error = exc
                message = str(exc)
                if "HTTP 403" in message or "HTTP 429" in message:
                    log.warning("镜像 %s 返回限流，暂停 %.0f 秒后重试",
                                url.split("/", 3)[-1], RATE_LIMIT_COOLDOWN)
                    self._set_cooldown(RATE_LIMIT_COOLDOWN)
                log.warning("下载 %s 失败（第 %d 次，%s）：%s",
                            member.rel_path, attempt,
                            url.split("/", 3)[-1] if "//" in url else url, exc)
                delay = MEMBER_RETRY_DELAYS[min(attempt - 1, len(MEMBER_RETRY_DELAYS) - 1)]
                self.cancel.wait(delay)
        raise MemberError(
            f"{member.rel_path} 下载失败：{last_error}"
            f"（已完成的文件会保留，重试可续传；也可改用完整包模式）")

    def _extract(self, member: ZipMember, url: str, dest: Path,
                 attempt_bytes: list[int]) -> None:
        if member.compressed_size >= RESUME_THRESHOLD:
            self._extract_resumable(member, url, dest, attempt_bytes)
        else:
            self._extract_combined(member, url, dest, attempt_bytes)

    def _extract_combined(self, member: ZipMember, url: str, dest: Path,
                          attempt_bytes: list[int]) -> None:
        start = member.local_header_offset
        csize = member.compressed_size
        # 一次 Range 请求同时取本地文件头和压缩数据，减少请求数（避免触发限流）
        first_end = min(start + 30 + HEADER_SLACK + csize, self.file_size) - 1
        if first_end < start + 29:
            raise MemberError(f"本地文件头超出 ZIP 范围：{member.rel_path}")

        conn = response = None
        gate_held = False
        tmp = dest.with_name(dest.name + ".part")
        written = 0
        crc = 0
        try:
            self._enter_request()
            gate_held = True
            conn, response, _ = _open_range(
                self.client, url, start, first_end, self.timeout)

            head = b""
            while len(head) < 30:
                block = response.read(30 - len(head))
                if not block:
                    raise MemberError(f"{member.rel_path} 本地文件头不完整")
                head += block
            if head[:4] != LOCAL_SIG:
                raise MemberError(f"本地文件头签名错误：{member.rel_path}")
            name_len, extra_len = struct.unpack_from("<HH", head, 26)
            header_len = 30 + name_len + extra_len
            remaining_header = header_len - 30
            while remaining_header > 0:
                block = response.read(min(READ_CHUNK, remaining_header))
                if not block:
                    # 头部超过预留空间：从当前位置继续请求剩余的头部+数据
                    cont_start = start + header_len - remaining_header
                    cont_end = min(start + header_len + csize, self.file_size) - 1
                    for item in (response, conn):
                        try:
                            if item is not None:
                                item.close()
                        except Exception:
                            pass
                    response = conn = None
                    self._leave_request()
                    gate_held = False
                    self._enter_request()
                    gate_held = True
                    conn, response, _ = _open_range(
                        self.client, url, cont_start, cont_end, self.timeout)
                    continue
                remaining_header -= len(block)

            remaining = csize
            with open(tmp, "wb") as out:
                def consume(block: bytes) -> None:
                    nonlocal written, crc
                    out.write(block)
                    written += len(block)
                    crc = zlib.crc32(block, crc)

                def read_block(rem: int) -> bytes:
                    if self.cancel.is_set():
                        raise DownloadCancelled("已取消")
                    block = response.read(min(READ_CHUNK, rem))
                    if not block:
                        raise MemberError(f"{member.rel_path} 连接提前结束")
                    attempt_bytes[0] += len(block)
                    with self._lock:
                        self._done += len(block)
                    self._report()
                    return block

                if member.method == 0:
                    while remaining > 0:
                        block = read_block(remaining)
                        remaining -= len(block)
                        consume(block)
                    if written != member.uncompressed_size:
                        raise MemberError(
                            f"{member.rel_path} 大小不符：{written}/{member.uncompressed_size}")
                elif member.method == 8:
                    dec = zlib.decompressobj(-15)
                    while remaining > 0:
                        block = read_block(remaining)
                        remaining -= len(block)
                        out_block = dec.decompress(block)
                        if out_block:
                            consume(out_block)
                    out_block = dec.flush()
                    if out_block:
                        consume(out_block)
                    if not dec.eof:
                        raise MemberError(f"{member.rel_path} 压缩数据不完整")
                elif member.method == 12:
                    dec = bz2.BZ2Decompressor()
                    while remaining > 0:
                        block = read_block(remaining)
                        remaining -= len(block)
                        out_block = dec.decompress(block)
                        if out_block:
                            consume(out_block)
                    if not dec.eof:
                        raise MemberError(f"{member.rel_path} 压缩数据不完整")
                elif member.method == 14:
                    dec = lzma.LZMADecompressor()
                    while remaining > 0:
                        block = read_block(remaining)
                        remaining -= len(block)
                        out_block = dec.decompress(block)
                        if out_block:
                            consume(out_block)
                    if not dec.eof:
                        raise MemberError(f"{member.rel_path} 压缩数据不完整")
                else:
                    raise MemberError(f"不支持的压缩方式 {member.method}：{member.rel_path}")
            if written != member.uncompressed_size:
                raise MemberError(
                    f"{member.rel_path} 解压后大小不符：{written}/{member.uncompressed_size}")
            if (crc & 0xFFFFFFFF) != member.crc32:
                raise MemberError(
                    f"{member.rel_path} CRC 校验失败：{crc & 0xFFFFFFFF:08x} != {member.crc32:08x}")
            os.replace(tmp, dest)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        finally:
            for item in (response, conn):
                try:
                    if item is not None:
                        item.close()
                except Exception:
                    pass
            if gate_held:
                self._leave_request()

    def _extract_resumable(self, member: ZipMember, url: str, dest: Path,
                           attempt_bytes: list[int]) -> None:
        """大文件：先把压缩数据下载到 .compressed.part，支持断点续传，再解压校验。"""
        start = member.local_header_offset
        csize = member.compressed_size

        data_offset = self._data_offsets.get(member.rel_path)
        if data_offset is None:
            header_end = min(start + 30 + HEADER_SLACK, self.file_size) - 1
            self._enter_request()
            try:
                raw = _read_range(self.client, url, start, header_end, self.timeout)
            finally:
                self._leave_request()
            if len(raw) < 30 or raw[:4] != LOCAL_SIG:
                raise MemberError(f"本地文件头签名错误：{member.rel_path}")
            name_len, extra_len = struct.unpack_from("<HH", raw, 26)
            header_len = 30 + name_len + extra_len
            if header_len > len(raw):
                self._enter_request()
                try:
                    more = _read_range(self.client, url, start + len(raw),
                                       start + header_len - 1, self.timeout)
                finally:
                    self._leave_request()
                raw += more
            if len(raw) < header_len:
                raise MemberError(f"本地文件头不完整：{member.rel_path}")
            data_offset = start + header_len
            self._data_offsets[member.rel_path] = data_offset

        data_end = data_offset + csize - 1
        raw_part = dest.with_name(dest.name + ".compressed.part")
        raw_part.parent.mkdir(parents=True, exist_ok=True)
        have = raw_part.stat().st_size if raw_part.is_file() else 0
        if have > csize:
            try:
                raw_part.unlink()
            except OSError:
                pass
            have = 0
        if member.rel_path not in self._resumed_members:
            if have:
                with self._lock:
                    self._done += have
            self._resumed_members.add(member.rel_path)

        while have < csize:
            request_end = min(data_end, data_offset + have + RESUME_CHUNK - 1)
            chunk_goal = request_end - (data_offset + have) + 1
            before = have
            self._enter_request()
            try:
                conn, response, _ = _open_range(
                    self.client, url, data_offset + have, request_end, self.timeout)
                try:
                    with open(raw_part, "ab" if have else "wb") as out:
                        while have - before < chunk_goal:
                            if self.cancel.is_set():
                                raise DownloadCancelled("已取消")
                            block = response.read(min(READ_CHUNK,
                                                      chunk_goal - (have - before)))
                            if not block:
                                break
                            out.write(block)
                            have += len(block)
                            attempt_bytes[0] += len(block)
                            with self._lock:
                                self._done += len(block)
                            self._report()
                finally:
                    for item in (response, conn):
                        try:
                            if item is not None:
                                item.close()
                        except Exception:
                            pass
            finally:
                self._leave_request()
            if have == before:
                raise MemberError(
                    f"{member.rel_path} 连接提前结束"
                    f"（已保留 {have}/{csize} 字节，可续传）")

        if have < csize:
            raise MemberError(
                f"{member.rel_path} 数据不完整"
                f"（已保留 {have}/{csize} 字节，可续传）")

        # 压缩数据完整，解压并校验
        if member.method == 0:
            if have != member.uncompressed_size:
                self._discard_resume(member, raw_part)
                raise MemberError(
                    f"{member.rel_path} 大小不符：{have}/{member.uncompressed_size}")
            crc = _crc32_file(raw_part, self.cancel)
            if (crc & 0xFFFFFFFF) != member.crc32:
                self._discard_resume(member, raw_part)
                raise MemberError(
                    f"{member.rel_path} CRC 校验失败：{crc & 0xFFFFFFFF:08x} != {member.crc32:08x}")
            os.replace(raw_part, dest)
            return

        tmp = dest.with_name(dest.name + ".part")
        written = 0
        crc = 0
        try:
            with open(raw_part, "rb") as src, open(tmp, "wb") as out:
                def consume(block: bytes) -> None:
                    nonlocal written, crc
                    out.write(block)
                    written += len(block)
                    crc = zlib.crc32(block, crc)

                remaining = csize
                if member.method == 8:
                    dec = zlib.decompressobj(-15)
                    while remaining > 0:
                        block = src.read(min(READ_CHUNK, remaining))
                        if not block:
                            raise MemberError(f"{member.rel_path} 压缩数据不完整")
                        remaining -= len(block)
                        out_block = dec.decompress(block)
                        if out_block:
                            consume(out_block)
                    out_block = dec.flush()
                    if out_block:
                        consume(out_block)
                    if not dec.eof:
                        raise MemberError(f"{member.rel_path} 压缩数据不完整")
                elif member.method == 12:
                    dec = bz2.BZ2Decompressor()
                    while remaining > 0:
                        block = src.read(min(READ_CHUNK, remaining))
                        if not block:
                            raise MemberError(f"{member.rel_path} 压缩数据不完整")
                        remaining -= len(block)
                        out_block = dec.decompress(block)
                        if out_block:
                            consume(out_block)
                    if not dec.eof:
                        raise MemberError(f"{member.rel_path} 压缩数据不完整")
                elif member.method == 14:
                    dec = lzma.LZMADecompressor()
                    while remaining > 0:
                        block = src.read(min(READ_CHUNK, remaining))
                        if not block:
                            raise MemberError(f"{member.rel_path} 压缩数据不完整")
                        remaining -= len(block)
                        out_block = dec.decompress(block)
                        if out_block:
                            consume(out_block)
                    if not dec.eof:
                        raise MemberError(f"{member.rel_path} 压缩数据不完整")
                else:
                    raise MemberError(f"不支持的压缩方式 {member.method}：{member.rel_path}")
            if written != member.uncompressed_size:
                raise MemberError(
                    f"{member.rel_path} 解压后大小不符：{written}/{member.uncompressed_size}")
            if (crc & 0xFFFFFFFF) != member.crc32:
                raise MemberError(
                    f"{member.rel_path} CRC 校验失败：{crc & 0xFFFFFFFF:08x} != {member.crc32:08x}")
            os.replace(tmp, dest)
            try:
                raw_part.unlink()
            except OSError:
                pass
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            self._discard_resume(member, raw_part)
            raise

    def _discard_resume(self, member: ZipMember, raw_part: Path) -> None:
        try:
            raw_part.unlink()
        except OSError:
            pass
        with self._lock:
            self._done = max(0, self._done - member.compressed_size)

    def _monitor(self) -> None:
        if not self.progress:
            return
        last = time.monotonic()
        while not self._finished.wait(0.25):
            self._report()
        # 最后一次报告由 run() 负责

    def _report(self, force: bool = False) -> None:
        if not self.progress:
            return
        now = time.monotonic()
        with self._lock:
            if not force and now - getattr(self, "_last_report", 0.0) < 0.25:
                return
            self._last_report = now
            done = min(self._done, self.total)
            self._samples.append((now, done))
            while len(self._samples) > 2 and now - self._samples[0][0] > 12:
                self._samples.popleft()
        if len(self._samples) >= 2:
            t0, d0 = self._samples[0]
            t1, d1 = self._samples[-1]
            speed = (d1 - d0) / max(t1 - t0, 0.001)
        else:
            speed = 0.0
        eta = (self.total - done) / speed if speed > 0 and done < self.total else None
        try:
            self.progress(done, self.total, speed, eta)
        except Exception:
            log.debug("进度回调异常", exc_info=True)


def download_changed(plan: UpdatePlan, urls: list[str], stage_root: Path,
                     connections: int, progress: Optional[ProgressCallback],
                     cancel: threading.Event, timeout: float = 65) -> None:
    _Downloader(plan.changed, urls, stage_root, connections, progress,
                cancel, timeout, plan.package.size).run()


# --------------------------------------------------------------------------
# 写入安装目录
# --------------------------------------------------------------------------

def _set_mtime(path: Path, date_time: tuple[int, int, int, int, int, int]) -> None:
    try:
        stamp = time.mktime(tuple(date_time) + (0, 0, -1))
        os.utime(path, (stamp, stamp))
    except (OverflowError, OSError, ValueError):
        pass


def _backup_preserved(item: PreservedFile, backup_dir: Optional[Path]) -> bool:
    """把保留下来的本地文件复制到备份目录；不修改安装目录。"""
    if not item.path.is_file():
        return False
    if backup_dir is None:
        log.info("保留本地文件（未创建备份）：%s", item.rel_path)
        return True
    try:
        dest = Path(backup_dir).joinpath(*item.rel_path.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        shutil.copy2(item.path, dest)
        log.info("已保留本地文件并加入备份：%s（%s）", item.rel_path, item.reason)
    except OSError as exc:
        log.warning("备份保留文件失败 %s：%s", item.rel_path, exc)
        return False
    return True


def apply_plan(plan: UpdatePlan, install_dir: Path, stage_root: Path,
               backup_dir: Optional[Path],
               rollback_root: Path, cancel: threading.Event) -> dict:
    """把已下载并校验的文件替换到安装目录；失败时回滚已替换的文件。"""
    install_dir = Path(install_dir)
    changed_count = 0
    added_count = 0
    removed_count = 0
    applied: list[tuple[Path, Optional[Path]]] = []  # (目标, 回滚副本)

    try:
        for member in plan.changed:
            if cancel.is_set():
                raise DownloadCancelled("已取消")
            staged = stage_root.joinpath(*member.rel_path.split("/"))
            if not staged.is_file():
                raise MemberError(f"缺少已下载文件：{member.rel_path}")
            target = local_path(install_dir, member.rel_path)
            existed = target.is_file()
            rollback_copy: Optional[Path] = None
            if existed:
                rollback_copy = rollback_root.joinpath(*member.rel_path.split("/"))
                rollback_copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, rollback_copy)
                if backup_dir is not None:
                    backup_copy = backup_dir.joinpath(*member.rel_path.split("/"))
                    backup_copy.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, backup_copy)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged, target)
            _set_mtime(target, member.date_time)
            applied.append((target, rollback_copy))
            if existed:
                changed_count += 1
            else:
                added_count += 1

        for path in plan.removals:
            if cancel.is_set():
                raise DownloadCancelled("已取消")
            if not path.is_file():
                continue
            rel = path.relative_to(install_dir).as_posix()
            if backup_dir is not None:
                dest = backup_dir.joinpath(*rel.split("/"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                shutil.move(str(path), str(dest))
            else:
                path.unlink()
            removed_count += 1

        preserved_count = 0
        for item in [*plan.preserved, *plan.preserved_removals]:
            if _backup_preserved(item, backup_dir):
                preserved_count += 1
        metadata_count = 0
        for item in plan.preserved_metadata:
            if _backup_preserved(item, backup_dir):
                metadata_count += 1
    except Exception:
        log.exception("写入安装目录失败，正在回滚已替换的文件…")
        for target, rollback_copy in reversed(applied):
            try:
                if rollback_copy is not None and rollback_copy.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(rollback_copy, target)
                elif target.exists():
                    target.unlink()
            except OSError as exc:
                log.error("回滚失败 %s：%s", target, exc)
        raise

    return {
        "updated": changed_count,
        "added": added_count,
        "removed": removed_count,
        "preserved": preserved_count,
        "preserved_metadata": metadata_count,
    }
