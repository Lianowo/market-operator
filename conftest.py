"""pytest 路径锁: **本仓库的 ``src`` 优先于任何已安装副本**。

确保 ``import market_operator`` 始终解析到当前工作树的源码，避免环境中残留的
site-packages ``.pth`` 或旧版本 editable 安装掩盖真实回归。

规则: 仓库内可独立运行的脚本（如 ``scripts/*.py``）也应在导入 ``market_operator`` 前
将 ``ROOT / "src"`` 置入 ``sys.path``。
"""

from __future__ import annotations

from pathlib import Path
import sys

SRC = Path(__file__).resolve().parent / "src"
if str(SRC) in sys.path:
    sys.path.remove(str(SRC))
sys.path.insert(0, str(SRC))
