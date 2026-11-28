<div align="center">
  <img src="assets/icon.png" width="120" alt="FijiPack Updater icon">
  <h1>FijiPack Updater</h1>
  <p><strong>Unofficial third-party updater for Fiji / ImageJ complete packages</strong></p>
  <p>非官方 Fiji 完整包更新器 · 多镜像测速 · 并行断点续传 · SHA-512 校验</p>

  <p>
    <a href="https://github.com/xylllll/fiji-pack-updater/actions/workflows/tests.yml"><img src="https://github.com/xylllll/fiji-pack-updater/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="license: MIT"></a>
    <img src="https://img.shields.io/badge/platform-Windows%20x64-0078D4" alt="platform: Windows x64">
  </p>
</div>

> **Disclaimer / 免责声明**
>
> FijiPack Updater is an **unofficial third-party tool**. It is not affiliated with,
> endorsed by, or sponsored by the Fiji project, ImageJ, LOCI, or the University of
> Wisconsin–Madison. “Fiji” and “ImageJ” are trademarks of their respective owners.
> The application icon is original artwork and does not use official Fiji/ImageJ artwork.
>
> 本项目是非官方第三方工具，与 Fiji/ImageJ 官方项目无关。项目名称仅用于说明用途，
> 图标为原创，未使用官方图片。

![Screenshot](docs/screenshot.png)

## English overview

FijiPack Updater is a Windows utility that safely updates an **existing** Fiji installation.
Instead of calling `fiji --update`, it downloads the latest official complete package, verifies
its SHA-512, extracts it to a staging directory, backs up the old installation, and then swaps
the directories atomically.

It is designed for slow and unreliable networks:

- speed-tests multiple mirrors (France Pasteur + official) and picks the fastest;
- downloads with 10 parallel HTTP Range connections (configurable 2–14);
- resumes partial chunks across restarts and retries failed chunks independently;
- falls back to DNS-over-HTTPS (AliDNS / DNSPod) when system DNS fails;
- refuses to install anything without an official SHA-512 match;
- keeps a backup and rolls back automatically if the swap fails;
- restores user-added plugins/macros/scripts/jars from the old installation.

**Requirements:** 64-bit Windows 10/11 and an existing Fiji installation. No Python is required
when using the release executable. Download it from the
[Releases](https://github.com/xylllll/fiji-pack-updater/releases) page.

---

## 中文说明

### 这个工具解决什么问题

- `imagej.net` 单连接很慢、经常断线 → 多镜像测速 + 多线程 Range 下载。
- 网络抖动导致 DNS 整体失效 → 系统 DNS 失败时自动使用阿里/腾讯 DoH，并缓存可用 IP。
- Fiji 自带更新器断线会写坏文件 → 先下载到临时目录，SHA-512 校验通过后才替换安装目录。
- 更新后自定义插件/脚本容易丢 → 旧目录改名备份，更新后恢复新完整包中没有的额外文件。
- 更新过程中断 → 已完成分块保留，下次从断点续传。

### 功能

- **官方完整包**：只使用 `fiji-latest-win64-jdk.zip` 及官方 `.sha512`，不调用 `fiji --update`。
- **自动选镜像**：法国巴斯德镜像 + 官方源，启动前测速并选择更快的一个。
- **并行下载**：默认 10 个连接、8 MB 分块；官方源超过 16 连接会触发限流，因此上限 14。
- **断点续传**：每个分块独立重试、独立续传，进程退出后仍可继续。
- **DoH 兜底**：系统 DNS 失败时自动尝试 `dns.alidns.com`、`doh.pub` 等，并保留过期 IP 作为最后手段。
- **SHA-512 校验**：拿不到校验值就拒绝安装；校验失败会删除坏文件。
- **安全替换**：解压到安装目录旁的临时目录 → 旧目录改名备份 → 新目录就位；失败自动回滚。
- **恢复额外文件**：从旧安装恢复 `plugins / macros / scripts / luts / jars / lib` 中
  新完整包没有的文件；同一个库的旧版本会自动跳过，避免 classpath 冲突。
- **进程检测**：更新前检查 Fiji/Java 是否仍在运行。
- **网络诊断**：显示 DNS、DoH、镜像响应、构建时间、SHA-512、测速和磁盘空间。

### 下载与运行

1. 从 [Releases](https://github.com/xylllll/fiji-pack-updater/releases) 下载
   `FijiPackUpdater.exe`。
2. 放到一个**有写权限**的普通目录（不要放 `C:\Program Files`）。
3. 双击运行；目标电脑不需要安装 Python 或 7-Zip。
4. 点“浏览…”选择已有的 Fiji 目录，点“检查更新”。
5. 更新前请完全退出 Fiji。

> exe 是 PyInstaller 单文件程序，已经内置 Python 3.12、Tk 和 VC 运行库；
> 目标系统需要 64 位 Windows 10/11。
>
> 程序没有代码签名，Windows SmartScreen 可能提示“Windows 已保护你的电脑”，
> 点“更多信息 → 仍要运行”即可。

### 安全机制

- 安装前必须取得官方 `.sha512`，下载完成后逐字节校验，不匹配不会安装。
- 解压到安装目录旁的临时目录，确认结构后才替换。
- 替换前把旧目录改名为 `Fiji.backup-YYYYMMDD-HHMMSS`；替换失败会自动回滚。
- 更新前检测 `fiji-windows-x64.exe`、`java.exe` 等进程。
- 下载缓存默认在成功后删除；失败时保留分块以便续传。
- 不修改系统环境变量，不需要管理员权限（除非 Fiji 装在受保护目录）。
- 无遥测、无账号、无后台服务；只访问 Fiji 镜像和官方校验文件。

### 命令行

```bat
fiji-pack-updater-cli.exe --cli check
fiji-pack-updater-cli.exe --cli update --yes
fiji-pack-updater-cli.exe --cli diagnose
```

图形界面版是窗口程序，不输出控制台；命令行请使用发布包中的
`fiji-pack-updater-cli.exe`，或源码方式 `python fiji_pack_updater.py --cli ...`。
两者参数相同：

```text
--install-dir PATH     指定 Fiji 目录
--mirror URL           使用自定义镜像目录（写到包含 zip 和 .sha512 的那一级）
--connections N        并发连接数 2-14，默认 10
--chunk-mb N           分块大小，默认 8
--keep-backups N       保留几个备份，默认 2
--force                已是最新也重新安装
--no-backup            不保留旧版本（不推荐）
--no-preserve          不恢复额外插件/脚本/jar
--keep-zip             成功后保留完整包（约 673 MB）
--yes                  不询问直接更新
```

`diagnose` 会输出系统 DNS、DoH、镜像响应、单连接测速、磁盘空间等信息，同时保存到
`logs/diagnose.txt`，适合排查“到底卡在哪一步”。

### 设置

设置保存在 exe 旁边的 `settings.json`，首次运行后生成：

```json
{
  "install_dir": "C:\\Fiji",
  "mirror_mode": "auto",
  "custom_mirror": "",
  "connections": 10,
  "chunk_mb": 8,
  "backup_before_update": true,
  "preserve_user_files": true,
  "keep_backups": 2,
  "keep_downloaded_zip": false
}
```

- `mirror_mode`: `auto` / `pasteur` / `official` / `custom`。
- `custom_mirror`: 当 `mirror_mode=custom` 时使用。
- 支持 `HTTPS_PROXY` / `ALL_PROXY`（HTTP 代理，如 Clash）；代理不可用时请临时清除这些环境变量。

### 工作原理

1. 请求各镜像的 `fiji-latest-win64-jdk.zip` 元信息（大小、Last-Modified）和 `.sha512`。
2. 自动测速，选择最快的镜像。
3. 按 8 MB 分块、多线程 Range 下载到 `downloads/fiji-<sha前16位>/`。
4. 每个分块独立重试、独立续传。
5. 合并后校验 SHA-512。
6. 用 7-Zip（找不到则用 Python zipfile）解压到安装目录旁的临时目录。
7. 检查 Fiji/Java 进程 → 旧目录改名备份 → 新目录就位。
8. 恢复旧安装中的额外文件，写入 `.fiji-pack-updater.json` 安装记录。
9. 清理下载缓存，按设置保留 1–2 个旧版本备份。

版本判断优先使用 `.fiji-pack-updater.json` 里的构建时间和 SHA-512；没有记录时用
`java/` 目录时间近似推断（zip 内的目录时间戳）。

> 这里的“最新版本”指**官方完整包的最新构建**（通常若干天更新一次），
> 不是 Fiji-Latest 更新站每天变化的增量。为了稳定性，本工具刻意不调用
> `fiji --update`，因此不会把单个插件更新到比完整包更新的版本。

### 从源码构建

需要 Python 3.10+（推荐 3.12）和 PyInstaller：

```bat
python -m pip install pyinstaller
python -m unittest discover -s tests -v
build_exe.bat
```

输出：

- `dist\FijiPackUpdater.exe` —— 图形界面
- `dist\fiji-pack-updater-cli.exe` —— 命令行
- 根目录的 `FijiPackUpdater.exe` 是 GUI 副本

也可以直接运行源码：

```bat
python fiji_pack_updater.py
python fiji_pack_updater.py --cli check
```

### 常见问题

**所有镜像都失败？**
点“网络诊断”。如果 DNS 正常但连接失败，通常是网络封锁或代理问题；如果 DNS 失败，
工具会自动尝试 DoH。也可以手动指定可用镜像。

**下载很慢？**
把连接数调到 10–12；不要超过 14。单连接速度不代表多连接速度。

**更新后某些插件不见了？**
检查保留的 `Fiji.backup-*` 目录；也可以手动复制。官方完整包会移除旧版官方 jar，
因此不会恢复“旧版本的官方库”。

**会覆盖我的 ImageJ 配置吗？**
本工具只替换 Fiji 安装目录。`ImageJ.cfg`、`plugins` 等用户文件按上述规则处理；
如果配置写在安装目录内，会随旧目录进入备份，可手动取回。

**能直接拷贝到其他电脑吗？**
可以。exe 自带运行库，但目标电脑必须是 64 位 Windows 10/11，并且已经安装 Fiji；
第一次运行时用“浏览…”选择目标电脑上的 Fiji 目录。

**支持 macOS / Linux / 32 位 Windows 吗？**
不支持。本工具是 Windows x64 图形程序，下载的也是 Windows x64 版 Fiji。

### 目录结构

```text
fiji-pack-updater\
  fiji_pack_updater.py     源码入口
  fijipackupdater\         核心模块
  assets\                  原创图标
  docs\                    截图
  tests\                   单元测试（本地 HTTP 服务，不访问外网）
  tools\make_icon.py       图标生成脚本
  build_exe.bat            PyInstaller 打包脚本
  settings.json            用户设置（首次运行后生成，已 gitignore）
  downloads\               下载分块（失败时保留）
  cache\                   版本信息缓存、DNS 缓存
  logs\                    运行日志、网络诊断结果
```

## License

[MIT](LICENSE) © 2026 xylllll

Fiji, ImageJ and related names are trademarks of their respective owners. This project is an
independent, unofficial utility.
