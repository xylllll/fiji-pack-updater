"""多连接 Range 下载器：断点续传、失败重试、SHA-512 校验。

每个分块单独写成一个 .part 文件，失败只重试该分块；进程退出后再次运行时，
已完成的分块会直接复用，未完成的分块从已有字节处续传。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .net import HttpClient, NetworkError
from .util import format_bytes, format_speed, sha512_file

log = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int, float, Optional[float]], None]


class DownloadCancelled(Exception):
    pass


class DownloadError(Exception):
    pass


class ChecksumMismatch(DownloadError):
    pass


class RangeUnsupported(DownloadError):
    pass


@dataclass
class PartInfo:
    index: int
    start: int
    end: int  # 含
    expected: int
    path: Path


class RangeDownloader:
    def __init__(self, url: str, size: int, work_dir: Path, filename: str,
                 expected_sha512: Optional[str], connections: int = 10,
                 chunk_size: int = 8 * 1024 * 1024,
                 progress: Optional[ProgressCallback] = None,
                 cancel: Optional[threading.Event] = None,
                 timeout: float = 60.0,
                 stage_callback: Optional[Callable[[str], None]] = None):
        self.url = url
        self.size = int(size)
        self.work_dir = Path(work_dir)
        self.filename = filename
        self.expected_sha512 = (expected_sha512 or "").lower() or None
        self.connections = max(1, min(16, int(connections)))
        self.chunk_size = max(1 * 1024 * 1024, int(chunk_size))
        self.progress = progress
        self.stage_callback = stage_callback
        self.cancel = cancel or threading.Event()
        self.timeout = timeout
        self.client = HttpClient(timeout=timeout)

        self._lock = threading.Lock()
        self._done = 0
        self._samples: deque[tuple[float, int]] = deque()
        self._last_report = 0.0
        self._failed = threading.Event()
        self._first_error: Optional[BaseException] = None
        self._cooldown_until = 0.0
        self._parts: list[PartInfo] = []

    # ------------------------------------------------------------------
    # 公共入口
    # ------------------------------------------------------------------
    def download(self) -> Path:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        final = self.work_dir / self.filename
        if final.exists() and final.stat().st_size == self.size:
            log.info("发现已下载的完整文件，直接校验：%s", final)
            self._verify(final)
            return final

        self._stage("下载")
        self._prepare_parts()
        pending = self._incomplete_parts()
        self._done = sum(min(p.path.stat().st_size, p.expected) for p in self._parts if p.path.exists())
        self._samples.append((time.monotonic(), self._done))
        self._report(force=True)

        if pending:
            log.info("开始下载：%s，共 %s，分块 %s，%d 连接，待下载 %d 块",
                     format_bytes(self.size), self.url, format_bytes(self.chunk_size),
                     self.connections, len(pending))
            self._run_workers(pending)
            if self.cancel.is_set():
                raise DownloadCancelled("已取消")
            if self._first_error is not None:
                raise self._first_error

        # 组装
        for part in self._parts:
            if not part.path.exists() or part.path.stat().st_size != part.expected:
                raise DownloadError(f"分块 {part.index + 1} 不完整")
        self._stage("合并文件")
        self._assemble(final)
        self._stage("校验 SHA-512")
        self._verify(final)
        return final

    def download_sequential(self) -> Path:
        """镜像不支持 Range 时的兜底：单连接完整下载（可整体重试）。"""
        self.work_dir.mkdir(parents=True, exist_ok=True)
        final = self.work_dir / self.filename
        tmp = final.with_name(final.name + ".part")
        for attempt in range(1, 6):
            if self.cancel.is_set():
                raise DownloadCancelled("已取消")
            if tmp.exists():
                tmp.unlink()
            self._stage("下载（单连接）")
            log.info("镜像不支持 Range，改为单连接下载（第 %d 次尝试）…", attempt)
            conn = None
            try:
                conn, resp, _ = self.client.open(self.url, timeout=self.timeout)
                if resp.status != 200:
                    raise DownloadError(f"HTTP {resp.status}")
                done = 0
                with open(tmp, "wb") as fh:
                    while True:
                        if self.cancel.is_set():
                            raise DownloadCancelled("已取消")
                        block = resp.read(256 * 1024)
                        if not block:
                            break
                        fh.write(block)
                        done += len(block)
                        self._done = done
                        self._report()
                if done != self.size:
                    raise DownloadError(f"下载不完整：{done}/{self.size}")
                os.replace(tmp, final)
                self._stage("校验 SHA-512")
                self._verify(final)
                return final
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("单连接下载失败（第 %d 次）：%s", attempt, exc)
                if attempt == 5:
                    raise DownloadError(f"单连接下载失败：{exc}") from exc
                time.sleep(min(3 * attempt, 15))
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        raise DownloadError("单连接下载失败")

    def _stage(self, text: str) -> None:
        if self.stage_callback:
            try:
                self.stage_callback(text)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 分块准备
    # ------------------------------------------------------------------
    def _prepare_parts(self) -> None:
        meta_path = self.work_dir / "meta.json"
        signature = {"size": self.size, "sha512": self.expected_sha512,
                     "chunk_size": self.chunk_size}
        old_signature = None
        if meta_path.is_file():
            try:
                old_signature = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                old_signature = None
        if old_signature and (old_signature.get("size") != self.size or
                              (old_signature.get("sha512") or "") != (self.expected_sha512 or "") or
                              old_signature.get("chunk_size") not in (None, self.chunk_size)):
            log.info("下载目标已变化，清理旧分块…")
            for child in self.work_dir.iterdir():
                try:
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                except OSError:
                    pass
        meta_path.write_text(json.dumps(signature, ensure_ascii=False), encoding="utf-8")

        chunks = (self.size + self.chunk_size - 1) // self.chunk_size
        parts: list[PartInfo] = []
        for index in range(chunks):
            start = index * self.chunk_size
            end = min(self.size, start + self.chunk_size) - 1
            parts.append(PartInfo(index, start, end, end - start + 1,
                                  self.work_dir / f"chunk-{index:05d}.part"))
        self._parts = parts

    def _incomplete_parts(self) -> list[int]:
        pending: list[int] = []
        for part in self._parts:
            if not part.path.exists():
                pending.append(part.index)
                continue
            size = part.path.stat().st_size
            if size == part.expected:
                continue
            if size > part.expected:
                part.path.unlink()
            pending.append(part.index)
        return pending

    # ------------------------------------------------------------------
    # 工作线程
    # ------------------------------------------------------------------
    def _run_workers(self, pending: list[int]) -> None:
        queue = deque(pending)
        queue_lock = threading.Lock()

        def worker() -> None:
            while not self.cancel.is_set() and not self._failed.is_set():
                with queue_lock:
                    if not queue:
                        return
                    index = queue.popleft()
                try:
                    self._download_part(self._parts[index])
                except DownloadCancelled:
                    self._failed.set()
                    return
                except RangeUnsupported as exc:
                    self._record_error(exc)
                    self._failed.set()
                    return
                except Exception as exc:  # noqa: BLE001
                    self._record_error(exc)
                    self._failed.set()
                    return

        threads = [threading.Thread(target=worker, name=f"dl-{i}", daemon=True)
                   for i in range(min(self.connections, max(1, len(pending))))]
        for thread in threads:
            thread.start()
        for thread in threads:
            while thread.is_alive():
                thread.join(0.2)

    def _record_error(self, exc: BaseException) -> None:
        with self._lock:
            if self._first_error is None:
                self._first_error = exc

    def _cooldown(self) -> None:
        with self._lock:
            wait = self._cooldown_until - time.monotonic()
        if wait > 0:
            self.cancel.wait(min(wait, 30))

    def _set_cooldown(self, seconds: float) -> None:
        with self._lock:
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + seconds)

    def _download_part(self, part: PartInfo) -> None:
        attempts = 0
        no_progress = 0
        last_size = part.path.stat().st_size if part.path.exists() else 0
        while True:
            if self.cancel.is_set():
                raise DownloadCancelled("已取消")
            if self._failed.is_set():
                raise DownloadCancelled("其他分块失败")
            size_now = part.path.stat().st_size if part.path.exists() else 0
            if size_now == part.expected:
                return
            if size_now > part.expected:
                part.path.unlink()
                size_now = 0
            attempts += 1
            if attempts > 20 or no_progress > 7:
                raise DownloadError(f"分块 {part.index + 1} 多次重试仍失败")

            start = part.start + size_now
            end = part.end
            try:
                self._cooldown()
                self._fetch(part, start, end, size_now)
                if part.path.stat().st_size == part.expected:
                    return
                raise DownloadError("连接提前结束")
            except DownloadCancelled:
                raise
            except RangeUnsupported:
                raise
            except Exception as exc:  # noqa: BLE001
                now_size = part.path.stat().st_size if part.path.exists() else 0
                if now_size > last_size:
                    no_progress = 0
                else:
                    no_progress += 1
                last_size = now_size
                delay = min(1.5 * (2 ** max(0, no_progress - 1)), 20)
                delay += (part.index % 3) * 0.3
                log.debug("分块 %d 失败（已有 %s/%s）：%s；%.1fs 后重试",
                          part.index + 1, format_bytes(now_size), format_bytes(part.expected),
                          exc, delay)
                if isinstance(exc, NetworkError) and ("403" in str(exc) or "429" in str(exc)):
                    self._set_cooldown(15)
                self.cancel.wait(delay)

    def _fetch(self, part: PartInfo, start: int, end: int, have: int) -> None:
        headers = {"Range": f"bytes={start}-{end}"}
        conn = None
        response = None
        try:
            conn, response, _ = self.client.open(self.url, headers=headers, timeout=self.timeout)
            status = response.status
            if status == 200:
                raise RangeUnsupported("镜像忽略了 Range 请求")
            if status == 416:
                if have >= part.expected:
                    return
                raise DownloadError("HTTP 416（范围无效）")
            if status != 206:
                raise DownloadError(f"HTTP {status}")
            content_range = response.getheader("Content-Range")
            if content_range:
                match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range)
                if match:
                    server_start = int(match.group(1))
                    if server_start != start:
                        raise DownloadError(f"Content-Range 起点不符：{content_range}")
                else:
                    raise DownloadError(f"无法解析 Content-Range：{content_range}")

            mode = "ab" if have else "wb"
            remaining = part.expected - have
            written = 0
            with open(part.path, mode) as fh:
                while written < remaining:
                    if self.cancel.is_set():
                        raise DownloadCancelled("已取消")
                    block = response.read(min(65536, remaining - written))
                    if not block:
                        break
                    fh.write(block)
                    written += len(block)
                    with self._lock:
                        self._done += len(block)
                    self._report()
            if written < remaining:
                raise DownloadError(f"只收到 {written}/{remaining} 字节")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # 组装与校验
    # ------------------------------------------------------------------
    def _assemble(self, final: Path) -> None:
        if self.cancel.is_set():
            raise DownloadCancelled("已取消")
        tmp = final.with_name(final.name + ".assembling")
        log.info("正在合并 %d 个分块…", len(self._parts))
        try:
            with open(tmp, "wb") as out:
                for part in self._parts:
                    if self.cancel.is_set():
                        raise DownloadCancelled("已取消")
                    with open(part.path, "rb") as fh:
                        shutil.copyfileobj(fh, out, 4 * 1024 * 1024)
            os.replace(tmp, final)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        for part in self._parts:
            try:
                part.path.unlink()
            except OSError:
                pass

    def _verify(self, path: Path) -> None:
        if not self.expected_sha512:
            log.warning("没有提供 SHA-512，跳过校验")
            return
        log.info("正在校验 SHA-512…")
        last = [0.0]

        def cb(done: int, total: int) -> None:
            now = time.monotonic()
            if now - last[0] > 0.25 or done == total:
                last[0] = now
                speed = total / max(now - self._verify_start, 0.001) if done else 0.0
                eta = (total - done) / speed if speed else None
                if self.progress:
                    self.progress(done, total, speed, eta)

        self._verify_start = time.monotonic()
        try:
            actual = sha512_file(path, cb, cancel_check=self.cancel.is_set)
        except InterruptedError as exc:
            raise DownloadCancelled("已取消") from exc
        if actual != self.expected_sha512:
            log.error("SHA-512 不匹配！期望 %s… 实际 %s…", self.expected_sha512[:16], actual[:16])
            self._cleanup_after_bad_file(path)
            raise ChecksumMismatch(
                f"SHA-512 校验失败：期望 {self.expected_sha512[:16]}…，实际 {actual[:16]}…")
        log.info("SHA-512 校验通过：%s…", actual[:16])

    def _cleanup_after_bad_file(self, final: Path) -> None:
        try:
            final.unlink()
        except OSError:
            pass
        for part in self._parts:
            try:
                part.path.unlink()
            except OSError:
                pass
        try:
            (self.work_dir / "meta.json").unlink()
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 进度
    # ------------------------------------------------------------------
    def _report(self, force: bool = False) -> None:
        if not self.progress:
            return
        now = time.monotonic()
        with self._lock:
            if not force and now - self._last_report < 0.25:
                return
            self._last_report = now
            done = self._done
            self._samples.append((now, done))
            while len(self._samples) > 2 and now - self._samples[0][0] > 12:
                self._samples.popleft()
        if len(self._samples) >= 2:
            t0, d0 = self._samples[0]
            t1, d1 = self._samples[-1]
            speed = (d1 - d0) / max(t1 - t0, 0.001)
        else:
            speed = 0.0
        eta = (self.size - done) / speed if speed > 0 and done < self.size else None
        try:
            self.progress(done, self.size, speed, eta)
        except Exception:  # GUI 回调异常不应中断下载
            log.debug("进度回调异常", exc_info=True)
