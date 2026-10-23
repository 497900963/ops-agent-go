"""让 `pytest` 从仓库根目录跑时能 import ops_agent（无需先安装包）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
