"""ImageJ updater 的校验和算法（与 net.imagej.updater 保持一致）。

官方更新站 db.xml.gz 里的 checksum 不是普通的“整文件 SHA-1”：

- 非 jar 文件：SHA-1(filename 的 ASCII 字节 + 文件内容)；
- jar 文件：按 entry 名排序后，依次更新 SHA-1 为 entry 名 + 条目内容；
  - .properties 条目会经过 SkipHashedLines（跳过以 '#' 开头的行）；
  - META-INF/MANIFEST.MF 在 updater 的默认过滤下贡献空内容。

历史版本可能使用旧版过滤方式，因此提供 digest_variants() 按优先级尝试。
本模块只用于“判断本地文件是否为官方版本”，下载文件仍用完整包中央目录的 CRC-32。
"""

from __future__ import annotations

import hashlib
import sys
import threading
import zipfile
from pathlib import Path
from typing import Iterator, Optional


class UpdaterChecksumError(Exception):
    """无法计算 updater 校验和（损坏的 jar、IO 错误等）。"""


# FilterManifest 在 stripManifest=false 时跳过的字段（大写，冒号前）
_MANIFEST_SKIP = {
    "ARCHIVER-VERSION", "BUILT-BY", "BUILD-JDK", "CLASS-PATH",
    "CREATED-BY", "IMPLEMENTATION-BUILD",
}


def _skip_hashed_lines(data: bytes) -> bytes:
    """忠实移植 net.imagej.updater.util.SkipHashedLines。

    Java 实现是逐字节递归读取：以 '#' 开头的行会被丢弃，但该行末尾的
    '\\n' 会保留；连续多个 '#' 开头的行会因为递归状态产生特殊行为。
    这里用同样的递归状态机复刻，确保与官方校验和一致。
    """
    iterator = iter(data)
    out = bytearray()
    state = {"at_start": True}

    def read() -> int:
        try:
            value = next(iterator)
        except StopIteration:
            value = -1
        if state["at_start"]:
            if value == 0x23:  # '#'
                while True:
                    value = read()
                    if value == 0x0A or value == -1:
                        break
                return value
            state["at_start"] = False
        elif value == 0x0A:
            state["at_start"] = True
        return value

    old_limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old_limit, 100000))
    try:
        while True:
            value = read()
            if value == -1:
                break
            out.append(value)
    finally:
        sys.setrecursionlimit(old_limit)
    return bytes(out)


def _java_lines(data: bytes) -> list[str]:
    """模拟 Java BufferedReader.readLine()（\\n、\\r、\\r\\n 均可换行）。"""
    text = data.decode("utf-8", "replace")
    lines: list[str] = []
    current: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\n":
            lines.append("".join(current))
            current = []
            index += 1
        elif char == "\r":
            lines.append("".join(current))
            current = []
            if index + 1 < length and text[index + 1] == "\n":
                index += 1
            index += 1
        else:
            current.append(char)
            index += 1
    if current:
        lines.append("".join(current))
    return lines


def _filter_manifest(data: bytes, keep_only_main_class: bool) -> bytes:
    if keep_only_main_class:
        # Java FilterManifest 用 upper-case 后的行与混合大小写的
        # "Main-Class:" 比较，实际永远不匹配，结果为空。
        return b""
    kept: list[str] = []
    for line in _java_lines(data):
        colon = line.find(":")
        if colon > 0 and line[:colon].upper() in _MANIFEST_SKIP:
            continue
        kept.append(line)
    return "".join(line + "\n" for line in kept).encode("utf-8")


def _jar_digest(path: Path, treat_properties: bool, treat_manifests: bool,
                keep_only_main_class: bool,
                cancel: Optional[threading.Event] = None) -> str:
    digest = hashlib.sha1()
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            # Java JarFile.getInputStream(entry) 按名字解析；同名重复条目时
            # 每个条目实际读到的都是最后一个同名条目的内容。
            last_by_name = {info.filename: info for info in infos}
            ordered = sorted(infos, key=lambda info: info.filename.encode(
                "utf-16-be", "surrogatepass"))
            for index, info in enumerate(ordered):
                if cancel is not None and index % 64 == 0 and cancel.is_set():
                    raise InterruptedError("cancelled")
                digest.update(info.filename.encode("ascii", "replace"))
                data = archive.read(last_by_name[info.filename])
                if treat_properties and info.filename.endswith(".properties"):
                    data = _skip_hashed_lines(data)
                elif (treat_manifests
                      and info.filename == "META-INF/MANIFEST.MF"):
                    data = _filter_manifest(data, keep_only_main_class)
                digest.update(data)
    except InterruptedError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError, EOFError) as exc:
        raise UpdaterChecksumError(f"无法读取 jar：{path}（{exc}）") from exc
    return digest.hexdigest()


def _file_digest(filename: str, path: Path,
                 cancel: Optional[threading.Event] = None) -> str:
    digest = hashlib.sha1()
    digest.update(filename.encode("ascii", "replace"))
    try:
        with open(path, "rb") as handle:
            while True:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("cancelled")
                block = handle.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
    except OSError as exc:
        raise UpdaterChecksumError(f"无法读取文件：{path}（{exc}）") from exc
    return digest.hexdigest()


def digest_variants(filename: str, path: Path,
                    cancel: Optional[threading.Event] = None) -> Iterator[str]:
    """按优先级生成可能匹配的官方校验和（绝大多数文件只有第一个）。"""
    if not filename.endswith(".jar"):
        yield _file_digest(filename, path, cancel)
        return
    if filename.replace("\\", "/").endswith("plugins/Fiji_Updater.jar"):
        variants = [(False, False, False), (True, True, True),
                    (True, True, False), (True, False, False)]
    else:
        variants = [(True, True, True), (True, True, False),
                    (True, False, False), (False, False, False)]
    seen: set[str] = set()
    for treat_properties, treat_manifests, keep_only_main_class in variants:
        value = _jar_digest(path, treat_properties, treat_manifests,
                            keep_only_main_class, cancel)
        if value not in seen:
            seen.add(value)
            yield value


def updater_digest(filename: str, path: Path,
                   cancel: Optional[threading.Event] = None) -> str:
    """默认校验和（与当前 ImageJ updater 的 getDigest 一致）。"""
    return next(digest_variants(filename, path, cancel))


def match_checksum(filename: str, path: Path, known: set[str],
                   current: Optional[str] = None,
                   cancel: Optional[threading.Event] = None) -> Optional[str]:
    """返回 "current_site" / "unmodified" / None（都不匹配）。"""
    current = (current or "").lower()
    known = {item.lower() for item in known}
    for digest in digest_variants(filename, path, cancel):
        if current and digest == current:
            return "current_site"
        if digest in known:
            return "unmodified"
    return None
