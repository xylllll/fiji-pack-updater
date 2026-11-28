#!/usr/bin/env python3
"""FijiPack 更新器入口。

双击运行时打开图形界面；加 --cli 使用命令行：
    python fiji_pack_updater.py --cli check
    python fiji_pack_updater.py --cli update --yes
    python fiji_pack_updater.py --cli diagnose
"""

from __future__ import annotations

import sys


def main() -> int:
    if "--cli" in sys.argv:
        from fijipackupdater.cli import main as cli_main
        return cli_main([arg for arg in sys.argv[1:] if arg != "--cli"])
    from fijipackupdater.gui import run
    return run()


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    sys.exit(main())
