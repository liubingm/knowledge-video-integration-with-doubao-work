"""Provider registry, runtime directory resolution, and .env loading."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_PROVIDER = "volcengine"
PROVIDERS: Dict[str, Dict[str, Any]] = {
    "volcengine": {
        "label": "火山方舟",
        "api_key_env": "ARK_API_KEY",
        "base_url_env": "ARK_BASE_URL",
        "default_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "state_file": ".kv_state.json",
        "output_subdir": "",
        # 官方文档「前置条件 - 开通服务与模型」列出的模型；API Key 必须具有这些模型的访问权限
        "required_models": [
            {"id": "deepseek-v4-1-flash-261017", "kind": "chat", "purpose": "理解材料、生成剧本与调度工具"},
            {"id": "doubao-seedream-5-0-pro-260628", "kind": "image", "purpose": "生成图片素材"},
            {"id": "doubao-seedance-2-5-260628", "kind": "video", "purpose": "生成视频素材"},
        ],
        "manual_confirm_models": [
            "seed-tts-2.0",
            "seed-audio-1.0",
        ],
    },
    "byteplus": {
        "label": "BytePlus ModelArk",
        "api_key_env": "BYTEPLUS_ARK_API_KEY",
        "base_url_env": "BYTEPLUS_ARK_BASE_URL",
        "default_base_url": "https://ark.ap-southeast.bytepluses.com/api/v3",
        "state_file": ".kv_state.byteplus.json",
        "output_subdir": "byteplus",
        "required_models": [
            {"id": "dola-seedream-5-0-pro-260628", "kind": "image", "purpose": "生成图片素材"},
            {"id": "dreamina-seedance-2-5-260628", "kind": "video", "purpose": "生成视频素材"},
        ],
        "manual_confirm_models": [
            "seed-tts-2.0",
            "seed-audio-1.0",
        ],
    },
}
DEFAULT_BASE_URL = str(PROVIDERS[DEFAULT_PROVIDER]["default_base_url"])
RETRYABLE_CODES = {"RateLimitExceeded", "QueueFull", "QueuePaused"}

# scripts/kv/config.py -> scripts/ -> <skill_dir>/
SCRIPTS_DIR = Path(__file__).resolve().parent.parent
SKILL_DIR = SCRIPTS_DIR.parent

# (wait_seconds, poll_interval_seconds) 按运行中连续轮次阶梯退避：2分钟 -> 5分钟 -> 10分钟
ADAPTIVE_SCHEDULE: List[Tuple[int, int]] = [
    (120, 10),
    (300, 15),
    (600, 20),
]


def resolve_app_dir() -> Path:
    """
    自动解析运行目录（用于定位 .env、.kv_state*.json 与 outputs/）：
    1. 若显式设置 KV_APP_DIR（如仓库根目录入口脚本注入），优先使用；
    2. 若 Skill 目录内已有 .env（独立/全局 Skill 安装模式），使用 Skill 目录；
    3. 若当前位于整仓 .agents/skills/<name>/ 下且仓库根存在入口或 .env，使用仓库根目录；
    4. 否则默认使用 Skill 目录（便携自包含模式）。
    """
    env_dir = os.environ.get("KV_APP_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    if (SKILL_DIR / ".env").is_file():
        return SKILL_DIR
    if (
        SKILL_DIR.parent.name == "skills"
        and SKILL_DIR.parent.parent.name == ".agents"
        and len(SKILL_DIR.parents) >= 3
    ):
        repo_root = SKILL_DIR.parents[2]
        if (repo_root / ".env").is_file() or (repo_root / "generate_video.py").is_file():
            return repo_root
    return SKILL_DIR


APP_DIR = resolve_app_dir()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:8]


def is_placeholder_key(api_key: str) -> bool:
    if not api_key:
        return True
    lowered = api_key.lower()
    return (
        api_key.startswith("<")
        or api_key.endswith(">")
        or "your_" in lowered
        or "你的" in api_key
        or "placeholder" in lowered
    )


def load_dotenv(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def truncate_utf8(text: str, max_bytes: int = 255) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore").strip()


def resolve_provider(arg_provider: Optional[str]) -> str:
    load_dotenv(APP_DIR / ".env")
    raw = (arg_provider or os.environ.get("KV_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    if raw not in PROVIDERS:
        valid = ", ".join(sorted(PROVIDERS.keys()))
        raise RuntimeError(f"不支持的 provider: {raw!r}，可选值：{valid}")
    return raw


def get_state_file(provider: str) -> Path:
    return APP_DIR / str(PROVIDERS[provider]["state_file"])


def get_output_dir(provider: str) -> Path:
    subdir = str(PROVIDERS[provider]["output_subdir"])
    return APP_DIR / "outputs" / subdir if subdir else APP_DIR / "outputs"


def resolve_adaptive_timing(
    silent_polls: int,
    wait_arg: str,
    poll_interval_arg: int,
) -> Tuple[int, int]:
    idx = max(0, min(silent_polls, len(ADAPTIVE_SCHEDULE) - 1))
    auto_wait, auto_interval = ADAPTIVE_SCHEDULE[idx]
    if str(wait_arg).strip().lower() == "auto":
        wait_seconds = auto_wait
    else:
        wait_seconds = max(0, int(wait_arg))
    poll_interval = poll_interval_arg if poll_interval_arg > 0 else auto_interval
    return wait_seconds, poll_interval
