<div align="center">
  <img src="assets/icon.png" width="120" alt="FijiPack Updater icon">
  <h1>FijiPack Updater</h1>
  <p><strong>Unofficial third-party updater for Fiji / ImageJ complete packages</strong></p>
  <p>非官方 Fiji 更新器 · 增量替换变化的文件 · 多镜像测速 · 并行断点续传 · 完整性校验</p>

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
It still uses the latest official complete package as the source of truth, but by default it
does **not** download the whole ~673 MB ZIP. Instead it reads the package's ZIP central directory
(a few hundred KB), compares every member's size and CRC-32 with the local file, and downloads
only the members that changed — usually a few MB. Java-runtime, launcher and configuration
changes are included automatically because the complete package is still the reference.

The complete-package mode (download the whole ZIP, verify SHA-512, extract and swap directories)
remains available for clean reinstalls or fallback.

It is designed for slow and unreliable networks:

- incremental updates download only changed members (typically a few MB);
- uses the official update-site `db.xml.gz` (checksums + version history) to distinguish an
  unmodified official old file from a **locally modified** one;
- only replaces files that changed in the complete package *and* are unmodified locally;
- locally modified files are kept in place, copied to the backup, and reported;
- speed-tests multiple mirrors (France Pasteur + official) and picks the fastest;
- downloads with multiple HTTP Range connections (configurable 2–14);
- retries failed members independently and verifies each against the package CRC-32;
- cross-checks the ZIP central directory between mirrors;
- falls back to DNS-over-HTTPS (AliDNS / DNSPod) when system DNS fails;
- keeps a backup of replaced files and rolls back automatically if writing fails;
- cleans up files the update site marked obsolete (verified unmodified) and superseded jars;
- optional **update-site files only** mode skips the bundled Java runtime/launcher for the
  smallest download (matching the built-in updater's file scope);
- never touches user-added plugins/macros/scripts/jars.

**Requirements:** 64-bit Windows 10/11 and an existing Fiji installation. No Python is required
when using the release executable. Download it from the
[Releases](https://github.com/xylllll/fiji-pack-updater/releases) page.

---

## 中文说明

### 这个工具解决什么问题

- 每次更新都下载 673 MB 完整包太慢 → **默认只读取包内目录，下载并替换真正变化的文件**，通常只有几 MB。
- `imagej.net` 单连接很慢、经常断线 → 多镜像测速 + 多线程 Range 下载。
- 网络抖动导致 DNS 整体失效 → 系统 DNS 失败时自动使用阿里/腾讯 DoH，并缓存可用 IP。
- Fiji 自带更新器断线会写坏文件 → 每个文件先下载到临时目录并校验，全部就绪后才替换。
- 更新后自定义插件/脚本容易丢 → 只替换完整包内的同路径文件，用户额外文件不动；
  被替换的文件保留备份，失败自动回滚。
- 更新过程中断 → 已完成的文件保留在临时目录，失败的文件独立重试。

### 功能

- **官方完整包为准**：只使用 `fiji-latest-win64-jdk.zip`，不调用 `fiji --update`。
- **增量更新（默认）**：读取 ZIP 中央目录（约 200 KB），按大小和 CRC-32 比较本地文件，
  只下载变化的成员；Java 运行时、启动器和配置变化也会包含。
- **修改感知（默认开启）**：解析官方更新站 `db.xml.gz` 的校验和与版本历史，判断本地文件
  是“官方旧版本”还是“被用户修改过”。只替换**完整包中变化且本地未修改**的文件；本地修改过的
  文件保留在原处、复制到备份并报告。首次运行没有旧清单时，未被更新站跟踪的文件无法核验，
  会按“与完整包不同则更新”处理并记录日志。
- **旧版本 jar 处理**：官方旧版同族 jar 会被新包版本替换；本地修改/无法确认的旧 jar 会保留，
  并跳过同族新文件以避免重复库冲突。
- **obsolete 清理**：更新站 db 中已没有当前版本的文件，如果本地校验和命中官方历史，
  会移入备份并从安装中清理；本地修改/无法确认的则保留并备份，不静默删除。
- **只更新更新站文件（可选）**：跳过完整包中未被官方更新站跟踪的文件（主要是 Java 运行时、
  启动器等），下载量接近自带更新器（例如测试安装从 793 降到 221 个文件）；
  默认关闭以保持与完整包一致。
- **完整包模式**：可切换为下载整个 ZIP、校验 SHA-512 后整体替换，适合干净重装或增量失败时兜底。
- **自动选镜像**：法国巴斯德镜像 + 官方源，更新前测速并选择更快的一个。
- **并行下载**：默认 10 个连接；官方源超过 16 连接会触发限流，因此上限 14。
- **完整性校验**：增量模式用包内 CRC-32 校验每个下载的成员，并在两个镜像之间交叉核对 ZIP 目录；
  修改判断用更新站校验和（与 Fiji 自带更新器一致的算法）；完整包模式仍校验官方 SHA-512。
- **断点续传/重试**：完整包模式分块续传；增量模式每个文件独立重试、可切换镜像。
- **DoH 兜底**：系统 DNS 失败时自动尝试 `dns.alidns.com`、`doh.pub` 等，并保留过期 IP 作为最后手段。
- **安全替换**：全部文件下载并校验后才写入安装目录；被替换/移除的文件先备份，失败自动回滚。
- **清理旧版本**：新完整包用新文件名替代旧 jar 时，旧 jar 会移到备份，避免 classpath 冲突。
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

- **完整包模式**：必须取得官方 `.sha512`，下载完成后逐字节校验，不匹配不会安装。
- **增量模式**：每个成员按完整包中央目录里的 CRC-32 与大小校验；中央目录会从两个镜像
  分别读取并比对。增量更新无法对整包做 SHA-512 校验，因此如果对完整性要求极高，
  请使用完整包模式。
- **修改检测**：读取官方更新站 `db.xml.gz` 的校验和与版本历史（算法与 Fiji 自带更新器一致），
  区分“官方旧版本”和“用户修改”。只有完整包中变化且本地未修改的文件会被替换；
  本地修改过的文件保留并复制到备份。更新站元数据读取失败时退化为旧清单 CRC 判断。
- 所有下载先进入安装目录旁的临时目录；全部成功后才写入安装目录。
- 被替换/移除的文件先复制到 `Fiji.backup-YYYYMMDD-HHMMSS`；写入失败会自动回滚。
- 更新前检测 `fiji-windows-x64.exe`、`java.exe` 等进程。
- 下载缓存默认在成功后删除；失败时保留以便重试。
- 不修改系统环境变量，不需要管理员权限（除非 Fiji 装在受保护目录）。
- 无遥测、无账号、无后台服务；只访问 Fiji 镜像。

### 命令行

```bat
fiji-pack-updater-cli.exe --cli check
fiji-pack-updater-cli.exe --cli update --yes
fiji-pack-updater-cli.exe --cli update --full --yes
fiji-pack-updater-cli.exe --cli diagnose
```

图形界面版是窗口程序，不输出控制台；命令行请使用发布包中的
`fiji-pack-updater-cli.exe`，或源码方式 `python fiji_pack_updater.py --cli ...`。
两者参数相同：

```text
--install-dir PATH     指定 Fiji 目录
--mirror URL           使用自定义镜像目录（写到包含 zip 和 .sha512 的那一级）
--connections N        并发连接数 2-14，默认 10
--chunk-mb N           完整包模式的分块大小，默认 8
--keep-backups N       保留几个备份，默认 2
--force                已是最新也检查并修复文件
--full                 下载完整包并整体替换（默认只下载变化的文件）
--incremental          只下载并替换变化的文件（默认）
--overwrite-modified   覆盖本地修改过的包内文件（默认保留并备份）
--only-site-files      只更新更新站跟踪的文件（跳过 Java 运行时/启动器等未跟踪文件）
--no-backup            不保留被替换文件的备份（不推荐）
--no-preserve          完整包模式下不恢复额外插件/脚本/jar
--keep-zip             完整包模式下保留下载的 ZIP（约 673 MB）
--yes                  不询问直接更新
```

`diagnose` 会输出系统 DNS、DoH、镜像响应、单连接测速、磁盘空间等信息，同时保存到
`logs/diagnose.txt`，适合排查“到底卡在哪一步”。

### 设置

设置保存在 exe 旁边的 `settings.json`，首次运行后生成：

```json
{
  "install_dir": "C:\\Fiji",
  "update_mode": "incremental",
  "preserve_modified_files": true,
  "only_update_site_files": false,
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

- `update_mode`: `incremental`（默认，只下载变化的文件）/ `full`（下载完整包）。
- `preserve_modified_files`: `true`（默认，保留本地修改并备份）/ `false`（覆盖本地修改）。
- `only_update_site_files`: `false`（默认，完整包一致性）/ `true`（只更新更新站跟踪的文件，
  跳过 Java 运行时/启动器等未跟踪文件）。
- `mirror_mode`: `auto` / `pasteur` / `official` / `custom`。
- `custom_mirror`: 当 `mirror_mode=custom` 时使用。
- 支持 `HTTPS_PROXY` / `ALL_PROXY`（HTTP 代理，如 Clash）；代理不可用时请临时清除这些环境变量。

### 工作原理

**增量模式（默认）**

1. 请求各镜像的 `fiji-latest-win64-jdk.zip` 元信息（大小、Last-Modified）和 `.sha512`。
2. 自动测速，读取最快镜像 ZIP 末尾的中央目录（通常约 200 KB），并用另一个镜像的目录做一致性比对。
3. 读取官方更新站的 `db.xml.gz`（启用站点；默认 `sites.imagej.net/Fiji`，失败时用欧洲镜像或上次缓存），
   得到每个文件的当前校验和与版本历史。
4. 逐项比较本地文件的大小与 CRC-32：
   - 相同 → 跳过；
   - 不同 → 用更新站校验和判断本地是“官方旧版本”还是“用户修改”；
     本地 CRC 等于上次安装清单记录 → 未修改；更新站校验和命中当前/历史版本 → 官方版本；
     否则视为本地修改。
5. 只下载“完整包中变化且本地未修改”的成员；本地修改过的文件保留、复制到备份并报告。
   被新包用新文件名替代的官方旧 jar、以及更新站已移除（obsolete）且未修改的文件移入备份；
   本地修改/无法确认的同族旧 jar 保留，新同族 jar 跳过。开启“只更新更新站文件”时，
   未被更新站跟踪的 Java 运行时/启动器等直接跳过。
6. 对每个待下载成员发起 HTTP Range 请求，只取该成员的压缩数据，解压后按 CRC-32 校验。
7. 检查 Fiji/Java 进程 → 备份被替换/移除的文件 → 原子替换；失败自动回滚。
8. 写入 `.fiji-pack-updater-package.json`（schema 2，记录每个文件的包内 CRC 基线）
   和 `.fiji-pack-updater.json` 安装记录。

**完整包模式**

1. 请求元信息并测速。
2. 按 8 MB 分块、多线程 Range 下载到 `downloads/fiji-<sha前16位>/`。
3. 每个分块独立重试、独立续传；合并后校验 SHA-512。
4. 用 7-Zip（找不到则用 Python zipfile）解压到安装目录旁的临时目录。
5. 检查进程 → 旧目录改名备份 → 新目录就位 → 恢复额外文件。

版本判断优先使用 `.fiji-pack-updater.json` 里的构建时间和 SHA-512；没有记录时用
`java/` 目录时间近似推断（zip 内的目录时间戳）。

> 这里的“最新版本”指**官方完整包的最新构建**。增量模式虽然只下载变化的文件，
> 但文件集合仍严格来自该完整包，不调用 `fiji --update`，因此不会把单个插件更新到
> 比完整包更新的版本。

### 修改检测的限制

- 首次运行（没有旧清单）时，更新站 `db.xml` 未覆盖的文件（Java 运行时、启动器、config 等）
  无法核验是否被修改，会按“与完整包不同则更新”处理并记录日志。成功更新后会写入每文件 CRC
  清单，后续判断更准确。
- 完整包构建时重新打包过的官方 jar 可能不匹配更新站校验和；首次可能被误判为本地修改并保留。
  后续有清单 CRC 基线后即可正确判断；也可以临时用 `--overwrite-modified` 建立基线。
- 更新站 `db.xml` 可能比完整包新或旧；本工具始终以完整包为下载目标，`db.xml` 只用于判断
  本地文件是否被修改，不会把单个插件升级到比完整包更新的版本。
- 同族本地自定义 jar 与新包同名库冲突时，保留本地 jar、跳过新包成员并警告。
- 增量模式中 `.checksums` 是本地缓存，永不替换；`db.xml.gz` 本地有修改时保留并备份，
  以保留自定义更新站（如 CopilotJ）。完整包模式会按完整包重置这两个文件（干净重装语义）。
  内置更新器下次检查时会自行刷新元数据。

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
检查保留的 `Fiji.backup-*` 目录（增量模式下其中只有被替换/移除的文件）；
也可以手动复制。新完整包用新文件名替代旧 jar 时，旧 jar 会被移到备份而不是留在
`jars/` 中，避免同一个库出现两个版本。

**增量更新会动我的自装插件吗？**
不会。工具只替换完整包中央目录里列出的同路径文件；`plugins/`、`scripts/`、
`macros/` 中完整包没有的文件保持原样。被替换的原文件都可在备份目录找回。

**为什么显示的变化文件数比 Fiji 自带更新器多？**
Fiji 自带更新器只管理**更新站里的文件**（jars/plugins/luts/scripts 等），不管理完整包中的
Java 运行时、启动器、`config/`、`licenses/`。FijiPackUpdater 以官方完整包为基准，所以这些
文件也会计入。例如某个旧安装的 JDK 是 `zulu21.42.19`，最新完整包是 `zulu21.54.201`，
整个 `java/win64/zulu21.54...` 目录的 572 个文件都会被视为新增（约 198 MB 压缩数据）；
自带更新器不会更新这 572 个文件。其余变化通常是新版 jar、插件和 config，与自带更新器
显示的更新站文件数接近。旧版本 jar 会被计为“移除/obsolete”，自带更新器则把它们单独标记为
obsolete，不计入“变化”。因此 793 通常是“572 个 Java 文件 + 214 个 jar + 少量插件/config”，
并不是 793 个插件需要更新。旧 Java 目录在增量模式下不会自动删除（没有旧清单时无法确认
它是否属于包内文件）；完整包模式会清理。

如果只想更新自带更新器管理的那些文件，勾选“只更新更新站文件”（或命令行
`--only-site-files`），下载集会变成约 221 个更新站文件；Java 运行时/启动器会保持不动。
更新站标记为 obsolete 且本地未修改的文件会被移入备份并清理，与自带更新器的行为一致。

**增量下载失败了怎么办？**
失败时已完成的分块会保留在安装目录旁的 `.fiji-pack-updater-cache-<sha>` 缓存中；
重新点击“增量更新”会从已完成的文件继续，不会从头下载。大于 256 KB 的文件还会把压缩数据
保存在 `.compressed.part` 中，连接断开后从已有字节续传（而不是从 0 重来），下载完整后再解压、
校验 CRC。若镜像持续超时/限流，也可以在“更新方式”中改用完整包模式。程序对大量文件会
降低并发、按 0.15 秒间隔发请求，遇到 HTTP 403/429 会暂停 10 秒，并自动把不稳定的镜像排在后面。

**启动时报 “Multiple obsolete versions … exist”？**
说明同一个库的旧版本 jar 和新版本同时留在 `jars/`（例如 `json-20240303.jar` 和
`json-20250517.jar`）。v1.3.1 起会根据更新站 `previous-version` 元数据把旧版本移入备份，
不再只依赖 jar 文件名规则。完全退出 Fiji 后运行一次“检查并修复文件”（强制更新）即可；
也可以手动把旧 jar 移到备份目录。如果旧 jar 被修改过，工具会把修改后的内容连同旧文件一起
放进备份，并从 classpath 移走，避免启动失败。

**会覆盖我修改过的 jar/配置吗？**
默认不会。工具用官方更新站的校验和与版本历史判断本地是否被修改；修改过的包内文件会
保留在原处并复制到备份，不会被官方版本替换。若新包用新文件名替代了同族旧 jar，而本地
旧 jar 被修改/无法确认，工具会保留旧 jar 并跳过新 jar（避免重复库冲突），同时在日志中提示。
首次运行没有旧清单、且文件未被更新站跟踪时无法核验修改状态，会按“与完整包不同则更新”
处理并记录；之后会写入每文件 CRC 清单（schema 2），后续判断更准确。
需要强制覆盖时，在设置里关闭“保留本地修改过的文件”，或命令行加 `--overwrite-modified`。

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
