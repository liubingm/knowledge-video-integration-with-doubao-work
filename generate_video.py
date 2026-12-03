#!/usr/bin/env python3
"""仓库根目录兼容入口：转发至标准 Skill 内部脚本并保持根目录为运行目录。"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
TARGET_SCRIPT = ROOT_DIR / ".agents" / "skills" / "knowledge-video" / "scripts" / "generate_video.py"

os.environ.setdefault("KV_APP_DIR", str(ROOT_DIR))

_spec = importlib.util.spec_from_file_location("_kv_skill_generate_video", TARGET_SCRIPT)
if _spec is None or _spec.loader is None:
    raise RuntimeError(f"无法加载 Skill 脚本：{TARGET_SCRIPT}")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

for _k, _v in _mod.__dict__.items():
    if not _k.startswith("__"):
        globals()[_k] = _v

if __name__ == "__main__":
    sys.exit(_mod.main())
