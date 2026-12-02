"""更新流程编排：检查 → 测速 → 下载 → 校验 → 解压 → 备份替换 → 恢复用户文件。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import __version__, config
from .downloader import (ChecksumMismatch, DownloadCancelled, DownloadError,
                         RangeDownloader, RangeUnsupported)
from .installer import (ExtractionError, InstallCancelled, backup_and_swap,
                        cleanup_old_backups, describe_processes, detect_app_root,
                        extract_archive, free_space, is_app_root, make_backup_dir,
                        make_staging_dir, remove_tree, restore_extras,
                        running_fiji_processes)
from .net import (HttpClient, MirrorMeta, NetworkError, ProbeResult,
                  fetch_mirror_meta, parse_sha512, probe_mirror)
from .partialzip import (ManifestData, PackageError, PackageUnsafePath, apply_plan,
                         build_plan, download_changed, fetch_package,
                         manifest_records, manifest_records_from_zip,
                         read_manifest, write_manifest)
from .sitedb import site_db_for_install
from .util import format_bytes, format_datetime, format_speed
from .version import (LocalVersion, ensure_parent_writable, local_version,
                      validate_install_dir, write_record)

log = logging.getLogger(__name__)


class InstallError(Exception):
    pass


ProgressCallback = Callable[[int, int, float, Optional[float]], None]
StageCallback = Callable[[str, int], None]


@dataclass
class UpdateCheck:
    local: LocalVersion
    filename: str
    sources: list[MirrorMeta] = field(default_factory=list)
    selected: Optional[MirrorMeta] = None
    remote_build: Optional[datetime] = None
    remote_size: Optional[int] = None
    remote_sha512: Optional[str] = None
    needs_update: Optional[bool] = None
    status: str = "unknown"  # latest / update / unknown
    message: str = ""
    warnings: list[str] = field(default_factory=list)
    cached: bool = False

    @property
    def remote_host(self) -> str:
        if not self.selected:
            return "—"
        return self.selected.base.split("//", 1)[-1].split("/", 1)[0]


@dataclass
class UpdateResult:
    updated: bool
    check: UpdateCheck
    backup: Optional[Path] = None
    restored: dict = field(default_factory=dict)
    preserved: int = 0
    preserved_metadata: int = 0
    skipped_runtime: int = 0
    forced_removals: int = 0
    message: str = ""


def _parallel_daemon(func, items, timeout: float, cancel: Optional[threading.Event] = None):
    """用守护线程并行执行，超时或取消即返回；避免退出时被非守护线程卡住。"""
    result_queue: queue.Queue = queue.Queue()
    threads = []
    for index, item in enumerate(items):
        def worker(i=index, value=item):
            try:
                result_queue.put((i, func(value), None))
            except Exception as exc:  # noqa: BLE001
                result_queue.put((i, None, exc))
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        threads.append(thread)
    results: dict[int, tuple] = {}
    deadline = time.monotonic() + timeout
    while len(results) < len(items):
        if cancel is not None and cancel.is_set():
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            index, value, error = result_queue.get(timeout=min(0.5, remaining))
            results[index] = (value, error)
        except queue.Empty:
            continue
    return results


class UpdaterService:
    def __init__(self, settings: config.Settings,
                 progress: Optional[ProgressCallback] = None,
                 stage: Optional[StageCallback] = None,
                 cancel: Optional[threading.Event] = None):
        self.settings = settings
        self.progress = progress
        self.stage = stage
        self.cancel = cancel or threading.Event()
        self.client = HttpClient(timeout=20)

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _stage(self, text: str, total: int = 0) -> None:
        log.info("【%s】", text)
        if self.stage:
            try:
                self.stage(text, total)
            except Exception:
                pass

    def _progress(self, done: int, total: int, speed: float = 0.0,
                  eta: Optional[float] = None) -> None:
        if self.progress:
            try:
                self.progress(done, total, speed, eta)
            except Exception:
                pass

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise DownloadCancelled("已取消")

    def _cache_path(self) -> Path:
        return config.cache_dir() / "latest.json"

    # ------------------------------------------------------------------
    # 检查更新
    # ------------------------------------------------------------------
    def check(self) -> UpdateCheck:
        install_dir = Path(self.settings.install_dir)
        local = local_version(install_dir)
        filename = config.zip_filename()
        bases = self.settings.mirror_bases()
        self._stage("检查更新", 0)
        log.info("检查镜像：%s", "，".join(bases))
        metas = self._fetch_all_meta(bases, filename)
        self._check_cancel()
        cached = False
        if not any(meta.ok for meta in metas):
            cached_metas = self._load_cache(filename)
            if cached_metas:
                metas = cached_metas
                cached = True
                self._stage("使用缓存的版本信息", 0)
                log.warning("所有镜像均失败，使用上次缓存的版本信息（可能已过期）")
            else:
                details = "；".join(f"{m.base}: {m.error}" for m in metas) or "无可用镜像"
                raise NetworkError(f"无法连接任何 Fiji 镜像。{details}")

        warnings: list[str] = []
        sha512, sha_note = self._resolve_checksum(metas)
        if sha_note:
            warnings.append(sha_note)
        if sha512:
            metas_matching = [m for m in metas if m.ok and (not m.sha512 or m.sha512 == sha512)]
            if metas_matching:
                metas = metas_matching
        ok_metas = [m for m in metas if m.ok]
        if not ok_metas:
            raise NetworkError("镜像返回的版本信息不完整（没有文件大小）")

        good = [m for m in ok_metas if m.sha512 == sha512] if sha512 else ok_metas
        pool = good or ok_metas
        selected = max(pool, key=lambda m: (m.last_modified or datetime(1970, 1, 1, tzinfo=timezone.utc)))
        remote_build = selected.last_modified
        if not remote_build:
            remote_build = max((m.last_modified for m in pool if m.last_modified), default=None)
        remote_size = selected.size
        if remote_size is None:
            remote_size = max((m.size for m in pool if m.size), default=None)

        check = UpdateCheck(
            local=local, filename=filename, sources=metas, selected=selected,
            remote_build=remote_build, remote_size=remote_size, remote_sha512=sha512,
            warnings=warnings, cached=cached,
        )

        if cached:
            warnings.append("当前显示的是缓存信息；联网后请重新检查。")

        self._compare(check)
        if cached:
            check.message += " 注意：当前显示的是离线缓存信息，联网后请重新检查。"
        self._save_cache(metas, filename)
        log.info("检查结果：%s", check.message)
        return check

    def _fetch_all_meta(self, bases: list[str], filename: str) -> list[MirrorMeta]:
        def fetch(base: str) -> MirrorMeta:
            return fetch_mirror_meta(base, filename, self.client, 18)

        raw = _parallel_daemon(fetch, bases, timeout=50, cancel=self.cancel)
        results: list[MirrorMeta] = []
        for index, base in enumerate(bases):
            result, error = raw.get(index, (None, "请求超时"))
            if error is not None or result is None:
                log.warning("镜像信息读取失败：%s（%s）", base, error)
                results.append(MirrorMeta(base=base, url=f"{base}/{filename}", error=str(error)))
            else:
                results.append(result)
        return results

    def _resolve_checksum(self, metas: list[MirrorMeta]) -> tuple[Optional[str], Optional[str]]:
        for meta in metas:
            if not meta.sha512:
                try:
                    status, _, body, _ = self.client.fetch_bytes(
                        meta.url + ".sha512", max_size=4096, timeout=18)
                    if status == 200:
                        value = parse_sha512(body.decode("utf-8", "replace"))
                        if value:
                            meta.sha512 = value
                            meta.checksum_error = None
                except Exception as exc:  # noqa: BLE001
                    meta.checksum_error = str(exc)
        values = [m.sha512 for m in metas if m.ok and m.sha512]
        if not values:
            return None, "无法获取 SHA-512 校验值；为安全起见将不会自动安装。"
        distinct = sorted(set(values))
        if len(distinct) == 1:
            return distinct[0], None
        counts: dict[str, int] = {}
        for value in values:
            counts[value] = counts.get(value, 0) + 1
        official = [m.sha512 for m in metas if m.ok and m.sha512 and "imagej.net" in m.base]
        chosen = official[0] if official else max(counts, key=counts.get)
        others = [v[:12] + "…" for v in distinct if v != chosen]
        return chosen, f"不同镜像的 SHA-512 不一致，已优先采用官方值；其他：{', '.join(others)}"

    def _compare(self, check: UpdateCheck) -> None:
        local = check.local
        remote_build = check.remote_build
        remote_sha = check.remote_sha512
        record_sha = local.sha512
        remote_date = remote_build.astimezone().date() if remote_build else None
        local_date = local.build_time.astimezone().date() if local.build_time else None

        if remote_sha and record_sha and remote_sha == record_sha:
            check.needs_update = False
            check.status = "latest"
            check.message = "已是最新版本（安装记录中的 SHA-512 与最新完整包一致）。"
            self._append_preserved_note(check)
            return

        if local.record and local.build_time and remote_build:
            if remote_date > local_date:
                check.needs_update = True
                check.status = "update"
            elif remote_date == local_date:
                # 同一天重建时用 SHA-512 区分
                check.needs_update = bool(remote_sha and record_sha and remote_sha != record_sha)
                check.status = "update" if check.needs_update else "latest"
            else:
                check.needs_update = False
                check.status = "latest"
        elif local.build_time and remote_build:
            check.needs_update = remote_date > local_date
            check.status = "update" if check.needs_update else "latest"
        else:
            check.needs_update = None
            check.status = "unknown"

        local_text = local.describe()
        remote_text = format_datetime(remote_build) if remote_build else "未知"
        if check.status == "update":
            check.message = f"发现新版本：本地 {local_text} → 最新 {remote_text}。"
        elif check.status == "latest":
            if local.record:
                check.message = f"已是最新版本（本地 {local_text}，远端 {remote_text}）。"
            else:
                check.message = (f"看起来已是最新（本地 {local_text}，远端 {remote_text}）。"
                                 f"如果本地版本显示为推断值，可选择“重新安装最新版”强制校验。")
        else:
            check.message = (f"无法确定本地构建时间（{local_text}），远端最新为 {remote_text}。"
                             f"建议直接下载并安装最新完整包。")
        self._append_preserved_note(check)

    def _append_preserved_note(self, check: UpdateCheck) -> None:
        if check.status != "latest" or not check.local.record:
            return
        try:
            count = int(check.local.record.get("preserved_modified") or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            check.message += f" 上次更新保留了 {count} 个本地修改文件（可在备份中查看）。"
        only_site = bool(check.local.record.get("only_update_site_files"))
        if only_site and not self.settings.only_update_site_files:
            check.warnings.append(
                "上次使用“只更新更新站文件”模式，Java 运行时/启动器等未跟踪文件可能未更新；"
                "如需完整同步请改用完整包模式，或关闭该选项后强制更新。")
        elif only_site:
            check.message += " 当前为“只更新更新站文件”模式，Java 运行时/启动器等未跟踪文件未更新。"

    def _save_cache(self, metas: list[MirrorMeta], filename: str) -> None:
        try:
            data = {
                "filename": filename,
                "saved_at": datetime.now(timezone.utc).isoformat(),
                "metas": [
                    {
                        "base": m.base, "url": m.url, "size": m.size,
                        "last_modified": m.last_modified.isoformat() if m.last_modified else None,
                        "etag": m.etag, "accept_ranges": m.accept_ranges,
                        "sha512": m.sha512, "checksum_error": m.checksum_error,
                        "error": m.error, "status": m.status,
                    }
                    for m in metas
                ],
            }
            config.cache_dir().mkdir(parents=True, exist_ok=True)
            path = self._cache_path()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def _load_cache(self, filename: str) -> list[MirrorMeta]:
        try:
            data = json.loads(self._cache_path().read_text(encoding="utf-8"))
            if data.get("filename") != filename:
                return []
            metas = []
            for item in data.get("metas", []):
                dt = None
                if item.get("last_modified"):
                    try:
                        dt = datetime.fromisoformat(item["last_modified"])
                    except ValueError:
                        dt = None
                metas.append(MirrorMeta(
                    base=item.get("base", ""), url=item.get("url", ""),
                    size=item.get("size"), last_modified=dt, etag=item.get("etag"),
                    accept_ranges=bool(item.get("accept_ranges")), sha512=item.get("sha512"),
                    checksum_error=item.get("checksum_error"), error=item.get("error"),
                    status=item.get("status"),
                ))
            return metas
        except Exception:
            return []

    # ------------------------------------------------------------------
    # 更新
    # ------------------------------------------------------------------
    def update(self, force: bool = False) -> UpdateResult:
        check = self.check()
        if check.needs_update is False and not force:
            return UpdateResult(updated=False, check=check, message=check.message)
        if check.needs_update is None and not force:
            log.info("无法确定本地版本，将安装最新完整包。")
        if check.cached and not force:
            raise InstallError("当前只有缓存的版本信息，无法确认最新包。请联网后重试，或选择强制安装。")

        target = self._preflight_target()
        if self.settings.update_mode == "full":
            return self._update_full(check, target, force)
        return self._update_incremental(check, target, force)

    def _preflight_target(self) -> Path:
        target = Path(self.settings.install_dir)
        ok, message = validate_install_dir(target)
        if not ok:
            raise InstallError(message)
        running = running_fiji_processes(target)
        if running:
            raise InstallError("Fiji 正在运行，请先完全退出后再更新。\n\n" + describe_processes(running))
        try:
            ensure_parent_writable(target)
        except OSError as exc:
            raise InstallError(f"没有权限写入安装目录的上级目录：{exc}") from exc
        return target

    # ------------------------------------------------------------------
    # 增量更新：只下载 ZIP 中发生变化的成员
    # ------------------------------------------------------------------
    def _update_incremental(self, check: UpdateCheck, target: Path,
                            force: bool) -> UpdateResult:
        if not check.remote_size:
            raise InstallError("无法获取最新完整包大小。")
        sources = self._rank_sources(check, probe_bytes=1 * 1024 * 1024,
                                     probe_seconds=4.0)
        if not sources:
            raise InstallError("没有可用的下载镜像。")
        self._check_cancel()

        url = sources[0].url
        self._stage(f"读取完整包目录（{format_bytes(check.remote_size)}）", 0)
        log.info("只读取 ZIP 中央目录，不下载完整包：%s", url)
        try:
            package = fetch_package(url, int(check.remote_size), self.client, timeout=35)
        except (PackageError, NetworkError) as first_error:
            package = None
            for meta in sources[1:]:
                self._check_cancel()
                log.warning("读取目录失败（%s），尝试镜像 %s：%s",
                            url, meta.base, first_error)
                try:
                    package = fetch_package(meta.url, int(check.remote_size), self.client,
                                            timeout=35)
                    url = meta.url
                    break
                except (PackageError, NetworkError) as exc:  # noqa: BLE001
                    log.warning("镜像 %s 读取目录失败：%s", meta.base, exc)
            if package is None:
                raise InstallError(
                    f"无法读取完整包目录：{first_error}\n"
                    f"可以改用“下载完整包”模式。") from first_error

        # 用另一个镜像的中央目录做一致性校验（只多下载约 200 KB）
        self._cross_check_directory(package, sources)
        used_source = next((meta for meta in sources if meta.url == url), sources[0])

        self._check_cancel()
        self._stage("读取更新站元数据", 0)
        site_db = None
        try:
            site_db = site_db_for_install(target, self.client, timeout=25,
                                           cancel=self.cancel)
        except DownloadCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("无法读取更新站元数据，退化为仅用本地清单判断：%s", exc)
        if site_db is None:
            log.warning("没有可用的更新站元数据：只能使用旧清单 CRC 判断本地修改。")
        else:
            log.info("更新站元数据：%d 个文件名，站点时间 %s",
                     len(site_db.known_checksums), site_db.site_timestamp or "未知")

        self._check_cancel()
        self._stage("比较本地文件", 0)
        manifest = read_manifest(target)
        if manifest is not None:
            current_sha = (check.local.sha512 or "").lower()
            if current_sha and manifest.sha512 and manifest.sha512 != current_sha:
                log.info("包清单与当前安装记录不一致，只使用路径集合")
                manifest = ManifestData(sha512="", schema=manifest.schema,
                                        files={}, paths=set(manifest.paths))
            else:
                log.info("读取上次安装的包清单：%d 个文件", len(manifest.paths))
        try:
            plan = build_plan(target, package, manifest, site_db,
                              preserve_modified=self.settings.preserve_modified_files,
                              only_site_files=self.settings.only_update_site_files,
                              cancel=self.cancel)
        except PackageUnsafePath as exc:
            raise InstallError(str(exc)) from exc
        except PackageError as exc:
            raise InstallError(f"无法比较完整包内容：{exc}") from exc
        self._check_cancel()

        changed = len(plan.changed)
        added = len(plan.missing)
        updated = changed - added
        log.info("目录：%d 个文件；一致 %d 个；需下载 %d 个（新增 %d、替换 %d），"
                 "压缩后约 %s；待移除 %d 个；保留本地修改 %d 个；"
                 "保留元数据 %d 个；无法核验 %d 个；同族冲突 %d 个；"
                 "跳过运行时 %d 个",
                 len(package.files), plan.unchanged, changed, added, updated,
                 format_bytes(plan.total_compressed), len(plan.removals),
                 len(plan.preserved) + len(plan.preserved_removals),
                 len(plan.preserved_metadata), plan.unverified,
                 len(plan.skipped_conflicts), len(plan.skipped_runtime))
        if plan.skipped_runtime:
            log.info("仅更新站模式：跳过 %d 个未跟踪文件（Java 运行时/启动器等）。",
                     len(plan.skipped_runtime))
            for rel in plan.skipped_runtime[:10]:
                log.info("  跳过：%s", rel)
        for item in plan.forced_removals[:20]:
            log.warning("旧版本与当前版本冲突，已移入备份：%s（%s）",
                        item.rel_path, item.reason)
        if plan.overwritten_modified:
            log.warning("按设置覆盖了 %d 个本地修改文件", plan.overwritten_modified)
        for item in plan.preserved[:20]:
            log.warning("保留本地修改：%s", item.rel_path)
        if len(plan.preserved) > 20:
            log.warning("……另有 %d 个保留的本地修改文件", len(plan.preserved) - 20)
        for member, old_path in plan.skipped_conflicts[:20]:
            log.warning("同族冲突：保留 %s，跳过新文件 %s", old_path.name, member.rel_path)
        for item in plan.preserved_metadata:
            log.info("保留本地元数据：%s", item.rel_path)
        for item in plan.preserved_removals[:20]:
            log.warning("保留本地文件：%s（%s）", item.rel_path, item.reason)

        if plan.changed and plan.total_compressed >= int(check.remote_size * 0.70):
            log.warning("需要下载的成员已超过完整包大小的 70%%，改为完整包模式更稳妥。")
            return self._update_full(check, target, force)

        manifest_skip = ({member.rel_path for member, _ in plan.skipped_conflicts}
                         | set(plan.skipped_runtime))

        if not plan.has_work:
            record = self._record_for(check, used_source, "incremental")
            record.update({
                "files_updated": 0, "files_added": 0, "files_removed": 0,
                "preserved_modified": 0, "preserved_metadata": 0,
                "forced_removals": 0,
                "unverified": 0, "downloaded_bytes": 0,
                "only_update_site_files": bool(self.settings.only_update_site_files),
                "skipped_runtime": len(plan.skipped_runtime),
                "site_db_timestamp": site_db.site_timestamp if site_db else None,
                "site_db_source": site_db.source_url if site_db else None,
            })
            try:
                write_manifest(target, check.remote_sha512 or "",
                               manifest_records(package, manifest_skip))
                write_record(target, record)
            except OSError as exc:
                log.warning("写入安装记录失败：%s", exc)
            if plan.skipped_runtime:
                message = (f"更新站文件已是最新；仅更新站模式跳过了 "
                           f"{len(plan.skipped_runtime)} 个未跟踪文件"
                           f"（Java 运行时/启动器等）。")
            else:
                message = "本地文件已经与最新完整包一致，无需下载。"
            return UpdateResult(
                updated=False, check=check,
                skipped_runtime=len(plan.skipped_runtime),
                message=message)

        preserved_bytes = sum(
            item.path.stat().st_size for item in plan.all_preserved
            if item.path.is_file())
        removal_bytes = sum(p.stat().st_size for p in plan.removals if p.is_file())
        need_space = (plan.total_uncompressed * (2 if self.settings.backup_before_update else 1)
                      + removal_bytes + preserved_bytes + plan.total_compressed
                      + 100 * 1024 * 1024)
        free = free_space(target.parent)
        if free and free < need_space:
            raise InstallError(
                f"磁盘空间不足：需要约 {format_bytes(need_space)}，"
                f"当前可用 {format_bytes(free)}。")

        # 增量下载缓存：与安装目录同盘、按完整包 SHA 固定命名；
        # 失败后保留，重试时已完成的文件可直接复用。
        cache_source = check.remote_sha512 or f"{check.remote_size}:{check.remote_build}"
        cache_key = hashlib.sha1(cache_source.encode("utf-8")).hexdigest()[:16]
        cache_root = target.parent / f".fiji-pack-updater-cache-{cache_key}"
        try:
            for old in target.parent.glob(".fiji-pack-updater-cache-*"):
                if old != cache_root:
                    remove_tree(old)
        except OSError:
            pass
        staging = make_staging_dir(target)
        backup: Optional[Path] = None
        try:
            stage_files = cache_root / "files"
            rollback = staging / "rollback"
            stage_files.mkdir(parents=True, exist_ok=True)
            rollback.mkdir(parents=True, exist_ok=True)
            cached_files = 0
            for member in plan.changed:
                staged = stage_files.joinpath(*member.rel_path.split("/"))
                if staged.is_file() and staged.stat().st_size == member.uncompressed_size:
                    cached_files += 1
            if cached_files:
                log.info("发现 %d 个上次已下载的文件，将跳过并继续续传。", cached_files)
            self._stage(f"下载增量文件（{changed} 个）", plan.total_compressed)
            log.info("开始下载 %d 个变化的文件，压缩后共 %s",
                     changed, format_bytes(plan.total_compressed))
            urls = []
            for meta in sources:
                if meta.url not in urls:
                    urls.append(meta.url)
            try:
                download_changed(plan, urls, stage_files,
                                 self.settings.connections, self._progress,
                                 self.cancel, timeout=35)
            except PackageUnsafePath as exc:
                raise InstallError(str(exc)) from exc
            except PackageError as exc:
                raise DownloadError(str(exc)) from exc
            self._check_cancel()

            running = running_fiji_processes(target)
            if running:
                raise InstallError("Fiji 正在运行，请先完全退出后再更新。\n\n"
                                   + describe_processes(running))

            self._stage("安装（备份并替换）", 0)
            if self.settings.backup_before_update or plan.removals:
                backup = make_backup_dir(target, self.settings.backup_before_update)
            try:
                counts = apply_plan(plan, target, stage_files, backup, rollback,
                                    self.cancel)
            except PackageUnsafePath as exc:
                raise InstallError(str(exc)) from exc
            except PackageError as exc:
                raise InstallError(f"写入安装目录失败：{exc}") from exc

            record = self._record_for(check, used_source, "incremental")
            record.update({
                "files_updated": counts["updated"],
                "files_added": counts["added"],
                "files_removed": counts["removed"],
                "preserved_modified": counts["preserved"],
                "preserved_metadata": counts["preserved_metadata"],
                "forced_removals": len(plan.forced_removals),
                "unverified": plan.unverified,
                "skipped_conflicts": len(plan.skipped_conflicts),
                "overwritten_modified": plan.overwritten_modified,
                "only_update_site_files": bool(self.settings.only_update_site_files),
                "skipped_runtime": len(plan.skipped_runtime),
                "downloaded_bytes": plan.total_compressed,
                "site_db_timestamp": site_db.site_timestamp if site_db else None,
                "site_db_source": site_db.source_url if site_db else None,
            })
            try:
                write_manifest(target, check.remote_sha512 or "",
                               manifest_records(package, manifest_skip),
                               [item.rel_path for item in plan.all_preserved])
            except OSError as exc:
                log.warning("写入包清单失败：%s", exc)
            try:
                write_record(target, record)
            except OSError as exc:
                log.warning("写入安装记录失败：%s", exc)

            if not self.settings.keep_downloaded_zip:
                remove_tree(cache_root)
                log.info("已删除增量下载缓存。")
            else:
                log.info("已保留增量下载缓存：%s", cache_root)

            self._copilotj_note(target, backup, {})
            if backup is not None:
                try:
                    cleanup_old_backups(target, max(1, self.settings.keep_backups))
                except Exception as exc:  # noqa: BLE001
                    log.warning("清理旧备份失败：%s", exc)
            self._stage("完成", 0)
            parts: list[str] = []
            if counts["updated"] or counts["added"] or counts["removed"]:
                parts.append(f"替换 {counts['updated']} 个、新增 {counts['added']} 个、"
                             f"移除 {counts['removed']} 个")
            if counts["preserved"]:
                parts.append(f"保留本地修改 {counts['preserved']} 个")
            if counts["preserved_metadata"]:
                parts.append(f"保留本地元数据 {counts['preserved_metadata']} 个")
            if plan.unverified:
                parts.append(f"无法核验 {plan.unverified} 个")
            if plan.skipped_conflicts:
                parts.append(f"跳过同族冲突 {len(plan.skipped_conflicts)} 个")
            if plan.skipped_runtime:
                parts.append(f"跳过运行时/未跟踪文件 {len(plan.skipped_runtime)} 个")
            if plan.forced_removals:
                parts.append(f"冲突旧版本移入备份 {len(plan.forced_removals)} 个")
            if parts:
                message = ("增量更新完成：" + "，".join(parts)
                           + f"（下载 {format_bytes(plan.total_compressed)}）。")
            else:
                message = "本地文件已经与最新完整包一致，无需替换。"
            if counts["preserved"] or counts["preserved_metadata"]:
                message += (" 保留的文件已复制到备份。" if backup is not None
                            else " 未创建备份。")
            log.info(message)
            return UpdateResult(
                updated=bool(counts["updated"] or counts["added"] or counts["removed"]),
                check=check, backup=backup,
                preserved=counts["preserved"],
                preserved_metadata=counts["preserved_metadata"],
                skipped_runtime=len(plan.skipped_runtime),
                forced_removals=len(plan.forced_removals),
                message=message)
        finally:
            remove_tree(staging)

    def _cross_check_directory(self, package, sources: list[MirrorMeta]) -> None:
        """从第二个镜像读取中央目录；内容不一致说明镜像/传输有问题。"""
        others = [m for m in sources[1:] if m.url != package.url]
        if not others:
            return
        other = others[0]
        try:
            second = fetch_package(other.url, package.size, self.client, timeout=25)
        except Exception as exc:  # noqa: BLE001
            log.warning("无法用镜像 %s 交叉校验目录（忽略）：%s", other.base, exc)
            return
        if second.cd_sha256() != package.cd_sha256():
            raise InstallError(
                "不同镜像返回的 ZIP 目录不一致，可能下载到了损坏或被篡改的文件。"
                "请稍后重试；如仍失败，请改用“下载完整包”模式并核对 SHA-512。")
        log.info("两个镜像的 ZIP 目录一致。")

    def _record_for(self, check: UpdateCheck, source: Optional[MirrorMeta],
                    mode: str) -> dict:
        return {
            "schema": 2,
            "installed_build": check.remote_build.isoformat() if check.remote_build else None,
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "sha512": check.remote_sha512,
            "size": check.remote_size,
            "source": source.base if source else "",
            "update_mode": mode,
            "tool_version": __version__,
        }

    # ------------------------------------------------------------------
    # 完整包更新：下载完整 ZIP 后整体替换
    # ------------------------------------------------------------------
    def _update_full(self, check: UpdateCheck, target: Path,
                     force: bool) -> UpdateResult:
        if not check.remote_sha512:
            raise InstallError("无法获取官方 SHA-512 校验值，已拒绝安装未校验的文件。")
        if not check.remote_size:
            raise InstallError("无法获取最新完整包大小。")

        need_space = check.remote_size * 3 + 1024 ** 3
        free = free_space(target.parent)
        if free and free < need_space:
            raise InstallError(
                f"磁盘空间不足：需要约 {format_bytes(need_space)}，"
                f"当前可用 {format_bytes(free)}。")
        free_dl = free_space(config.download_dir().parent)
        if free_dl and free_dl < check.remote_size * 2:
            raise InstallError(
                f"下载目录所在磁盘空间不足：需要约 {format_bytes(check.remote_size * 2)}，"
                f"当前可用 {format_bytes(free_dl)}。")

        sources = self._rank_sources(check)
        if not sources:
            raise InstallError("没有可用的下载镜像。")

        self._check_cancel()
        work_dir = config.download_dir() / f"fiji-{check.remote_sha512[:16]}"
        zip_path: Optional[Path] = None
        used_base: Optional[str] = None
        last_error: Optional[Exception] = None
        for meta in sources:
            self._check_cancel()
            if meta.size and meta.size != check.remote_size:
                log.warning("跳过镜像 %s：文件大小 %s 与最新包 %s 不一致",
                            meta.base, format_bytes(meta.size), format_bytes(check.remote_size))
                continue
            if meta.sha512 and meta.sha512 != check.remote_sha512:
                log.warning("跳过镜像 %s：SHA-512 与选定值不一致", meta.base)
                continue
            host = meta.base.split("//", 1)[-1].split("/", 1)[0]
            self._stage(f"下载（{host}）", check.remote_size)
            log.info("下载源：%s（%s）", meta.url, host)
            downloader = RangeDownloader(
                url=meta.url,
                size=check.remote_size,
                work_dir=work_dir,
                filename=check.filename,
                expected_sha512=check.remote_sha512,
                connections=self.settings.connections,
                chunk_size=self.settings.chunk_mb * 1024 * 1024,
                progress=self._progress,
                cancel=self.cancel,
                timeout=65,
                stage_callback=lambda text: self._stage(text, check.remote_size),
            )
            try:
                zip_path = downloader.download()
                used_base = meta.base
                break
            except RangeUnsupported:
                log.warning("镜像 %s 不支持 Range，尝试单连接下载…", host)
                try:
                    zip_path = downloader.download_sequential()
                    used_base = meta.base
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    log.warning("单连接下载失败：%s", exc)
            except DownloadCancelled:
                raise
            except ChecksumMismatch as exc:
                last_error = exc
                log.error("下载文件校验失败：%s", exc)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                log.warning("从 %s 下载失败：%s；尝试下一个镜像…", host, exc)

        if not zip_path or not zip_path.is_file():
            raise DownloadError(f"所有镜像均下载失败。{last_error or ''}")
        self._check_cancel()

        backup_path: Optional[Path] = None
        restored: dict = {}
        staging = make_staging_dir(target)
        try:
            self._stage("解压", 0)
            log.info("解压到临时目录：%s", staging)
            extract_archive(zip_path, staging, progress=self._extract_progress,
                            cancel=self.cancel)

            app_root = detect_app_root(staging)
            if not is_app_root(app_root):
                raise ExtractionError("解压结果不是有效的 Fiji 目录")
            self._check_cancel()

            running = running_fiji_processes(target)
            if running:
                raise InstallError("Fiji 正在运行，请先完全退出后再安装。\n\n" + describe_processes(running))

            self._stage("安装（备份并替换）", 0)
            backup_path = backup_and_swap(target, app_root,
                                          keep_backup=self.settings.backup_before_update)
            log.info("新版本已就位。")

            if self.settings.preserve_user_files:
                self._stage("恢复用户文件", 0)
                try:
                    restored = restore_extras(backup_path, target, cancel=None)
                except Exception as exc:  # noqa: BLE001
                    log.exception("恢复用户文件失败（新版本已经安装成功）：%s", exc)
                    restored = {"copied": [], "skipped": [], "failed": [str(exc)]}

            record = self._record_for(check, sources[0], "full")
            record["source"] = used_base or (sources[0].base if sources else "")
            record["previous_install"] = (backup_path.name
                                          if self.settings.backup_before_update else None)
            try:
                write_record(target, record)
            except OSError as exc:
                log.warning("写入安装记录失败：%s", exc)

            # 为下一次增量更新记录完整包每文件 CRC 基线
            if zip_path is not None:
                try:
                    write_manifest(target, check.remote_sha512 or "",
                                   manifest_records_from_zip(zip_path))
                except Exception as exc:  # noqa: BLE001
                    log.warning("写入包清单失败：%s", exc)

            self._copilotj_note(target, backup_path, restored)

            if not self.settings.backup_before_update:
                remove_tree(backup_path)
                log.info("已删除临时旧版本目录（未保留备份）。")
                backup_path = None
            else:
                try:
                    cleanup_old_backups(target, max(1, self.settings.keep_backups))
                except Exception as exc:  # noqa: BLE001
                    log.warning("清理旧备份失败：%s", exc)

            self._cleanup_downloads(work_dir)
            self._stage("完成", 0)
            return UpdateResult(
                updated=True, check=check, backup=backup_path, restored=restored,
                message=f"已更新到 {format_datetime(check.remote_build)} 的完整包。",
            )
        except InstallCancelled:
            raise DownloadCancelled("已取消")
        finally:
            remove_tree(staging)

    def _extract_progress(self, done: int, total: int) -> None:
        self._progress(done, total, 0.0, None)

    def _cleanup_downloads(self, work_dir: Path) -> None:
        if self.settings.keep_downloaded_zip:
            log.info("已保留下载的完整包：%s", work_dir)
            return
        try:
            if work_dir.is_dir():
                for child in work_dir.iterdir():
                    if child.is_file():
                        child.unlink()
                    elif child.is_dir():
                        remove_tree(child)
                work_dir.rmdir()
                log.info("已删除下载缓存以节省空间。")
        except OSError as exc:
            log.warning("清理下载缓存失败：%s", exc)

    def _rank_sources(self, check: UpdateCheck, probe_bytes: int = 4 * 1024 * 1024,
                      probe_seconds: float = 6.0) -> list[MirrorMeta]:
        if check.remote_sha512:
            candidates = [m for m in check.sources
                          if m.ok and (not m.sha512 or m.sha512 == check.remote_sha512)]
        else:
            candidates = [m for m in check.sources if m.ok]
        if not candidates:
            return []
        if self.settings.mirror_mode != "auto" or len(candidates) == 1:
            return candidates
        self._check_cancel()
        self._stage("测速选择镜像", 0)
        log.info("正在测速选择最快镜像…")

        def probe(base: str) -> ProbeResult:
            return probe_mirror(base, check.filename, probe_seconds, self.client,
                                max_bytes=probe_bytes)

        raw = _parallel_daemon(probe, [m.base for m in candidates], timeout=25, cancel=self.cancel)
        probes: dict[str, ProbeResult] = {}
        for index, meta in enumerate(candidates):
            result, error = raw.get(index, (None, "测速超时"))
            if error is not None or result is None:
                result = ProbeResult(base=meta.base, error=str(error))
            probes[meta.base] = result
            if result.ok:
                log.info("镜像速度：%s  %.0f KB/s", meta.base.split("//", 1)[-1].split("/", 1)[0],
                         result.bps / 1024)
            else:
                log.warning("镜像测速失败：%s  %s", meta.base, result.error)

        def score(meta: MirrorMeta) -> float:
            result = probes.get(meta.base)
            if result and result.ok:
                return result.bps
            return -1.0

        candidates.sort(key=score, reverse=True)
        if not any(score(m) > 0 for m in candidates):
            log.warning("所有镜像测速失败，按默认顺序尝试。")
        return candidates

    def _copilotj_note(self, target: Path, backup: Optional[Path], restored: dict) -> None:
        try:
            jars = list((target / "plugins").glob("CopilotJBridge-*.jar"))
            if not jars:
                return
            log.info("检测到 CopilotJ 插件：%s", jars[0].name)
            log.info("CopilotJ 的 Python 端补丁通常保存在 %%LOCALAPPDATA%%\\CopilotJ，"
                     "不在 Fiji 目录内，一般不受本次替换影响；如升级后启动异常，请重新运行 CopilotJ 补丁工具。")
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 网络诊断
    # ------------------------------------------------------------------
    def diagnose(self) -> str:
        from .net import resolve

        lines: list[str] = []
        lines.append(f"FijiPack 更新器 {__version__}（非官方）网络诊断")
        lines.append(f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append(f"安装目录：{self.settings.install_dir}")
        local = local_version(Path(self.settings.install_dir))
        lines.append(f"本地版本：{local.describe()}")
        filename = config.zip_filename()
        lines.append(f"目标文件：{filename}")
        lines.append("")
        bases = self.settings.mirror_bases()
        for base in bases:
            self._check_cancel()
            host = base.split("//", 1)[-1].split("/", 1)[0]
            lines.append(f"== {base}")
            try:
                ips = resolve(host, timeout=6)
                lines.append(f"  DNS：{', '.join(ips)}")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"  DNS 失败：{exc}")
            try:
                meta = fetch_mirror_meta(base, filename, self.client, 18)
                if meta.ok:
                    lines.append(f"  大小：{format_bytes(meta.size)}")
                    lines.append(f"  构建时间：{format_datetime(meta.last_modified)}")
                    lines.append(f"  SHA-512：{meta.sha512[:16] + '…' if meta.sha512 else '获取失败'}")
                else:
                    lines.append(f"  读取失败：{meta.error}")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"  读取失败：{exc}")
            probe = probe_mirror(base, filename, 5.0, self.client)
            if probe.ok:
                lines.append(f"  单连接测速：{format_speed(probe.bps)}")
            else:
                lines.append(f"  测速失败：{probe.error}")
            lines.append("")
        lines.append(f"下载磁盘可用空间：{format_bytes(free_space(config.download_dir().parent))}")
        lines.append(f"安装磁盘可用空间：{format_bytes(free_space(Path(self.settings.install_dir).parent))}")
        text = "\n".join(lines)
        for line in lines:
            log.info(line)
        return text
