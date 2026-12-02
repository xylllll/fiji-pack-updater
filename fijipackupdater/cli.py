"""命令行接口：适合脚本、远程协助或排查网络问题。"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Optional

from . import __version__, config
from .downloader import DownloadCancelled
from .service import UpdaterService, UpdateCheck
from .util import format_bytes, format_datetime, format_duration, format_speed
from .version import validate_install_dir

log = logging.getLogger("fijipackupdater")


class ConsoleProgress:
    def __init__(self) -> None:
        self.tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
        self.last_pct = -1
        self.last_stage = ""
        self.total = 0

    def stage(self, text: str, total: int) -> None:
        self.last_stage = text
        self.total = total
        self.last_pct = -1
        if self.tty and total > 0:
            sys.stdout.write("\n")
        sys.stdout.flush()

    def progress(self, done: int, total: int, speed: float, eta: Optional[float]) -> None:
        if total <= 0:
            return
        pct = int(done * 100 / total)
        if self.tty:
            sys.stdout.write(
                f"\r{self.last_stage}  {pct:3d}%  {format_bytes(done)}/{format_bytes(total)}  "
                f"{format_speed(speed)}  ETA {format_duration(eta)}   ")
            sys.stdout.flush()
        elif pct >= self.last_pct + 10 or (done == total and self.last_pct < 100):
            self.last_pct = pct
            print(f"{self.last_stage} {pct}% {format_bytes(done)}/{format_bytes(total)}")


def _print_check(check: UpdateCheck, update_mode: str = "incremental") -> None:
    print(f"本地版本：{check.local.describe()}")
    if check.remote_build:
        print(f"最新完整包：{format_datetime(check.remote_build)}"
              + (f"（{format_bytes(check.remote_size)}）" if check.remote_size else ""))
    else:
        print("最新完整包：构建时间未知")
    print(f"更新方式：{'增量（只下载变化的文件）' if update_mode == 'incremental' else '完整包'}")
    print(f"下载源：{check.remote_host}")
    if check.remote_sha512:
        print(f"SHA-512：{check.remote_sha512}")
    print(f"状态：{check.message}")
    for warning in check.warnings:
        print(f"警告：{warning}")
    if check.cached:
        print("警告：以上信息来自缓存，可能已过期。")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fiji-pack-updater",
        description="FijiPack Updater — 非官方 Fiji 更新器（默认只下载变化的文件 / 多线程续传 / DoH / 完整性校验）")
    parser.add_argument("command", choices=["check", "update", "diagnose"],
                        help="check=只检查；update=下载并更新；diagnose=网络诊断")
    parser.add_argument("--install-dir", help="Fiji 安装目录")
    parser.add_argument("--mirror", help="自定义镜像目录（例如 https://mirrors.pasteur.fr/fiji/downloads/latest）")
    parser.add_argument("--connections", type=int, help="并发连接数（2-14，默认 10）")
    parser.add_argument("--chunk-mb", type=int, help="分块大小 MB（默认 8，完整包模式使用）")
    parser.add_argument("--keep-backups", type=int, help="保留几个旧版本备份（默认 2）")
    parser.add_argument("--force", action="store_true", help="即使显示已是最新也检查并修复文件")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--full", action="store_true",
                            help="下载完整包并整体替换（默认只下载变化的文件）")
    mode_group.add_argument("--incremental", action="store_true",
                            help="只下载并替换变化的文件（默认）")
    parser.add_argument("--no-backup", action="store_true", help="不保留旧版本备份（不推荐）")
    parser.add_argument("--overwrite-modified", action="store_true",
                        help="覆盖本地修改过的包内文件（默认保留并备份）")
    parser.add_argument("--only-site-files", action="store_true",
                        help="只更新更新站跟踪的文件，跳过 Java 运行时/启动器等未跟踪文件")
    parser.add_argument("--no-preserve", action="store_true", help="完整包模式下不恢复额外插件/脚本/jar")
    parser.add_argument("--keep-zip", action="store_true", help="完整包模式下保留下载的 ZIP（约 673 MB）")
    parser.add_argument("--yes", "-y", action="store_true", help="不询问，直接开始更新")
    parser.add_argument("--version", action="version", version=f"FijiPack Updater {__version__} (unofficial)")
    return parser


def main(argv: list[str]) -> int:
    # 重定向到文件/管道时统一用 UTF-8，避免 Git Bash 等终端显示乱码
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)

    logger = logging.getLogger("fijipackupdater")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)

    settings = config.load_settings()
    if args.full:
        settings.update_mode = "full"
    if args.incremental:
        settings.update_mode = "incremental"
    if args.install_dir:
        settings.install_dir = str(Path(args.install_dir).expanduser().resolve())
    if args.mirror:
        settings.mirror_mode = "custom"
        settings.custom_mirror = args.mirror.rstrip("/")
    if args.connections:
        settings.connections = max(config.MIN_CONNECTIONS,
                                   min(config.MAX_CONNECTIONS, args.connections))
    if args.chunk_mb:
        settings.chunk_mb = max(1, min(64, args.chunk_mb))
    if args.keep_backups is not None:
        settings.keep_backups = max(0, args.keep_backups)
    if args.no_backup:
        settings.backup_before_update = False
    if args.overwrite_modified:
        settings.preserve_modified_files = False
    if args.only_site_files:
        settings.only_update_site_files = True
    if args.no_preserve:
        settings.preserve_user_files = False
    if args.keep_zip:
        settings.keep_downloaded_zip = True

    progress = ConsoleProgress()
    service = UpdaterService(settings, progress=progress.progress, stage=progress.stage)

    try:
        if args.command == "check":
            check = service.check()
            print()
            _print_check(check, settings.update_mode)
            return 0

        if args.command == "diagnose":
            text = service.diagnose()
            print()
            print(text)
            try:
                config.logs_dir().mkdir(parents=True, exist_ok=True)
                path = config.logs_dir() / "diagnose.txt"
                path.write_text(text + "\n", encoding="utf-8")
                print(f"\n诊断结果已保存：{path}")
            except OSError:
                pass
            return 0

        # update
        ok, message = validate_install_dir(Path(settings.install_dir))
        if not ok:
            print(f"错误：{message}", file=sys.stderr)
            return 1
        if not args.yes:
            if not sys.stdin.isatty():
                print("非交互环境请加 --yes 以确认更新。", file=sys.stderr)
                return 1
            if settings.update_mode == "incremental":
                if settings.preserve_modified_files:
                    prompt = ("将检查官方完整包，只替换变化且本地未修改的文件；"
                              "本地修改会保留并备份。")
                else:
                    prompt = "将检查官方完整包并替换变化的文件（会覆盖本地修改）。"
                if settings.only_update_site_files:
                    prompt += " 仅更新更新站文件，跳过 Java 运行时/启动器等未跟踪文件。"
                prompt += " 继续？[y/N] "
            else:
                prompt = "将下载官方完整包并替换当前 Fiji 安装，继续？[y/N] "
            answer = input(prompt).strip().lower()
            if answer not in ("y", "yes", "是"):
                print("已取消。")
                return 0
        result = service.update(force=args.force)
        print()
        if not result.updated:
            print(result.message)
            return 0
        print(result.message)
        if result.restored:
            print(f"已恢复额外文件：{len(result.restored.get('copied', []))} 个")
        if result.preserved:
            print(f"已保留本地修改文件：{result.preserved} 个")
        if result.preserved_metadata:
            print(f"已保留本地元数据文件：{result.preserved_metadata} 个")
        if result.skipped_runtime:
            print(f"仅更新站模式跳过未跟踪文件：{result.skipped_runtime} 个")
        if result.forced_removals:
            print(f"冲突旧版本已移入备份：{result.forced_removals} 个")
        if result.backup:
            print(f"备份：{result.backup}")
        print("更新完成。")
        return 0
    except DownloadCancelled as exc:
        print(f"\n已取消：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已中断，已下载分块保留，下次运行会续传。", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        log.debug("命令行任务失败", exc_info=True)
        print(f"\n错误：{exc}", file=sys.stderr)
        return 1
