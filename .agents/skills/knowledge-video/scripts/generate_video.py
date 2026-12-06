#!/usr/bin/env python3
"""
知识视频 API 多轮对话状态机 CLI（支持火山方舟 Volcengine 与海外版 BytePlus ModelArk）
纯 Python 标准库，兼容 Python 3.9+

面向豆包工作 / Codex / Antigravity 与终端多轮协作设计：
- check  : 环境自检（API Key 配置、knowledge-video 场景权限、Key 对必需模型的访问权限，零费用）
- start  : 创建会话、提交首条需求，并在等待窗口内轮询，退出时输出结构化 JSON（新环境/换 Key 时自动先执行 check 门禁）
- reply  : 向已有会话补充信息 / 确认风格 / 提交成片修改意见，并继续轮询
- status : 查询已有会话最新进度或继续等待本轮完成（默认复用最近会话）
- list   : 列出本地记录的会话历史

所有命令的 stdout 均为严格 JSON，便于 Agent 精准识别状态：
  status ∈ {"ready", "running", "waiting_user", "completed", "failed"}
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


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
SCRIPT_PATH = Path(__file__).resolve()
SKILL_DIR = SCRIPT_PATH.parent.parent if SCRIPT_PATH.parent.name == "scripts" else SCRIPT_PATH.parent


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
# (wait_seconds, poll_interval_seconds) 按运行中连续轮次阶梯退避：2分钟 -> 5分钟 -> 10分钟
ADAPTIVE_SCHEDULE: List[Tuple[int, int]] = [
    (120, 10),
    (300, 15),
    (600, 20),
]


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


def load_state(state_file: Path) -> Dict[str, Any]:
    if not state_file.is_file():
        return {"latest_session_id": None, "sessions": {}}
    try:
        return json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        return {"latest_session_id": None, "sessions": {}}


def save_state(state_file: Path, state: Dict[str, Any]) -> None:
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def get_session_record(state: Dict[str, Any], session_id: str, title: str = "") -> Dict[str, Any]:
    sessions = state.setdefault("sessions", {})
    if session_id not in sessions:
        sessions[session_id] = {
            "session_id": session_id,
            "title": title,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "seen_events": {},
            "pending_internal_ids": [],
            "downloaded_video_urls": {},
            "downloaded_image_urls": {},
            "silent_polls": 0,
            "last_status": "unknown",
        }
    rec = sessions[session_id]
    if title and not rec.get("title"):
        rec["title"] = title
    rec["updated_at"] = now_iso()
    return rec


class ArkKnowledgeVideoClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        query: Optional[List[Tuple[str, str]]] = None,
        max_retries: int = 5,
    ) -> Tuple[Dict[str, Any], str]:
        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"

        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        backoff = 2.0
        for attempt in range(1, max_retries + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    req_id = resp.headers.get("X-Request-Id", "")
                    raw = resp.read().decode("utf-8")
                    return (json.loads(raw) if raw else {}), req_id
            except urllib.error.HTTPError as e:
                req_id = e.headers.get("X-Request-Id", "")
                raw = e.read().decode("utf-8", errors="replace")
                err_code = ""
                retry_after: Optional[float] = None
                try:
                    err_json = json.loads(raw)
                    err_obj = err_json.get("error", {})
                    err_code = err_obj.get("code", "")
                    if "retry_after" in err_obj:
                        retry_after = float(err_obj["retry_after"])
                except Exception:
                    pass

                if e.headers.get("Retry-After") and retry_after is None:
                    try:
                        retry_after = float(e.headers["Retry-After"])
                    except ValueError:
                        pass

                should_retry = (
                    e.code in (429, 503)
                    and (not err_code or err_code in RETRYABLE_CODES)
                    and attempt < max_retries
                )
                if should_retry:
                    wait_sec = retry_after if retry_after is not None else backoff
                    time.sleep(wait_sec)
                    backoff = min(backoff * 2, 30.0)
                    continue

                raise RuntimeError(
                    f"HTTP {e.code} on {method} {path} (X-Request-Id={req_id}): {raw}"
                ) from e
            except urllib.error.URLError as e:
                if attempt < max_retries and method == "GET":
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
                raise RuntimeError(f"Network error on {method} {path}: {e}") from e

        raise RuntimeError(f"Exceeded max retries on {method} {path}")

    def probe_model_access(self, model_id: str, kind: str) -> Dict[str, Any]:
        """
        零费用探测当前 API Key 对某模型的调用权限：故意传入无效参数，不会触发真实推理/生成。
        - 400 InvalidParameter          => 鉴权与模型权限通过（granted）
        - 403 AccessDenied              => API Key 未授权该模型（key_not_authorized）
        - 404 InvalidEndpointOrModel.*  => 账号未开通该模型或模型 ID 不存在（not_activated）
        - 401                           => API Key 无效（auth_failed）
        """
        if kind == "chat":
            path, body = "/chat/completions", {"model": model_id, "messages": []}
        elif kind == "image":
            path, body = "/images/generations", {"model": model_id, "prompt": "preflight", "size": "1x1"}
        elif kind == "video":
            path, body = "/contents/generations/tasks", {"model": model_id, "content": []}
        else:
            raise ValueError(f"unknown probe kind: {kind}")

        url = f"{self.base_url}{path}"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                # 理论上无效参数不会成功；若成功也说明有权限
                return {"result": "granted", "http": resp.status, "request_id": resp.headers.get("X-Request-Id", "")}
        except urllib.error.HTTPError as e:
            req_id = e.headers.get("X-Request-Id", "")
            code = ""
            try:
                code = (json.loads(e.read().decode("utf-8", errors="replace") or "{}").get("error") or {}).get("code", "")
            except Exception:
                pass
            if e.code == 400:
                result = "granted"
            elif e.code == 403:
                result = "key_not_authorized"
            elif e.code == 404:
                result = "not_activated"
            elif e.code == 401:
                result = "auth_failed"
            else:
                result = "unknown"
            return {"result": result, "http": e.code, "code": code, "request_id": req_id}
        except urllib.error.URLError as e:
            return {"result": "network_error", "error": str(e)}

    def create_session(self, title: str, vault_ids: Optional[List[str]] = None) -> Tuple[str, str]:
        job_id = f"kv-{uuid.uuid4().hex[:12]}"
        payload: Dict[str, Any] = {
            "scene": "knowledge-video",
            "title": truncate_utf8(title, 255),
            "tags": [{"key": "client_job_id", "value": job_id}],
        }
        if vault_ids:
            payload["vault_ids"] = vault_ids
        data, req_id = self._request("POST", "/sessions", body=payload, max_retries=1)
        return data["id"], req_id

    def get_session(self, session_id: str) -> Dict[str, Any]:
        data, _ = self._request("GET", f"/sessions/{session_id}")
        return data

    def delete_session(self, session_id: str) -> str:
        _, req_id = self._request("DELETE", f"/sessions/{session_id}", max_retries=2)
        return req_id

    def submit_text_message(self, session_id: str, text: str) -> Tuple[str, str]:
        event_id = f"evt-user-{uuid.uuid4().hex[:12]}"
        payload = {
            "events": [
                {
                    "id": event_id,
                    "type": "user.message",
                    "content": [{"type": "text", "text": text}],
                }
            ]
        }
        data, req_id = self._request("POST", f"/sessions/{session_id}/events", body=payload)
        server_id = (data.get("data") or [{}])[0].get("id", event_id)
        return server_id, req_id

    def list_events(
        self,
        session_id: str,
        page: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        query: List[Tuple[str, str]] = [
            ("types", "agent.message"),
            ("types", "session.status_idle"),
            ("order", "desc"),
            ("limit", str(limit)),
        ]
        if page:
            query.append(("page", page))
        data, _ = self._request("GET", f"/sessions/{session_id}/events", query=query)
        return data


def extract_event_text(event: Dict[str, Any]) -> str:
    content = event.get("content")
    if not isinstance(content, list):
        return ""
    parts = [
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
    ]
    return "\n".join(parts).strip()


def extract_all_https_urls(text: str) -> List[str]:
    md_links = re.findall(r"\[[^\]]*\]\((https://[^\s)]+)\)", text)
    raw_links = re.findall(r"https://[^\s\"'<>`)\]]+", text)
    seen: Set[str] = set()
    result: List[str] = []
    for raw in md_links + raw_links:
        cleaned = raw.rstrip(".,;。，；")
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def strip_url_query(url: str) -> str:
    """去掉签名等查询参数，得到稳定的资源标识（服务端每次返回的签名 URL 都不同）。"""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def normalize_event_text(text: str) -> str:
    """用于判断同一事件内容是否变化：忽略签名 URL 的查询参数差异。"""
    return re.sub(r"(https://[^\s\"'<>`)\]?]+)\?[^\s\"'<>`)\]]*", r"\1", text)


def classify_urls(urls: List[str]) -> Tuple[List[str], List[str]]:
    """区分视频下载链接与预览图链接。"""
    videos: List[str] = []
    images: List[str] = []
    for url in urls:
        path_part = urllib.parse.urlsplit(url).path.lower()
        if any(path_part.endswith(ext) for ext in (".mp4", ".mov", ".webm", ".mkv")):
            videos.append(url)
        elif any(path_part.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif")):
            images.append(url)
    return videos, images


def download_file(url: str, output_path: Path) -> int:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, method="GET")
    total_bytes = 0
    with urllib.request.urlopen(req, timeout=120) as resp, output_path.open("wb") as f:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
            total_bytes += len(chunk)
    return total_bytes


def run_preflight_check(
    provider: str,
    state: Dict[str, Any],
    state_file: Path,
) -> Dict[str, Any]:
    """
    环境自检（供 check 子命令与 start 首次门禁共用），对应官方文档「前置条件」三项：
    1. API Key：已配置且非占位符；
    2. Managed Agents 与知识视频场景权限：POST /sessions (scene=knowledge-video) 可创建，并立即 DELETE 清理；
    3. API Key 模型访问权限：对文档列出的必需模型逐一做零费用探测（故意传无效参数，不触发真实推理/生成），
       400=有权限，403=Key 未授权该模型，404=账号未开通该模型。
    语音/配乐资源（seed-tts-2.0 / seed-audio-1.0）由服务端或语音控制台管理，无法用方舟 API Key 探测，标记为 manual_confirm。
    """
    load_dotenv(APP_DIR / ".env")
    cfg = PROVIDERS[provider]
    api_key_env = str(cfg["api_key_env"])
    base_url_env = str(cfg["base_url_env"])
    default_base_url = str(cfg["default_base_url"])
    required_models: List[Dict[str, str]] = list(cfg["required_models"])
    manual_confirm_models: List[str] = list(cfg["manual_confirm_models"])

    api_key = os.environ.get(api_key_env, "").strip()
    base_url = os.environ.get(base_url_env, default_base_url).strip() or default_base_url

    checks: Dict[str, Any] = {
        "api_key": {
            "ok": False,
            "env_var": api_key_env,
            "fingerprint": "",
        },
        "knowledge_video_scene": {
            "ok": False,
            "test_session_id": None,
            "cleaned_up": False,
        },
        "model_access": {
            "ok": False,
            "models": [],
            "manual_confirm": manual_confirm_models,
            "manual_confirm_note": (
                "语音/配乐资源由服务端或豆包语音控制台管理，无法用方舟 API Key 探测；"
                "若生成时提示语音不可用，请联系管理员在控制台开通。"
            ),
        },
    }
    errors: List[str] = []

    def _result(ok: bool) -> Dict[str, Any]:
        if ok:
            conclusion = (
                "恭喜您安装成功！您可以通过一句话描述生成视频，"
                "比如“使用知识视频skill，生成一份介绍向量数据库的60s视频”。"
            )
        else:
            reason = "；".join(e.rstrip("。； ") for e in errors) if errors else "环境自检未通过"
            conclusion = f"安装检查未通过：{reason}。请联系提供 API Key 的相关同事。"
        return {
            "ok": ok,
            "provider": provider,
            "status": "ready" if ok else "failed",
            "conclusion": conclusion,
            "app_dir": str(APP_DIR),
            "base_url": base_url,
            "checks": checks,
            "error": "；".join(errors) if errors else None,
        }

    # 1. API Key 配置
    if is_placeholder_key(api_key):
        errors.append(f"未配置有效的 {api_key_env}（请在 {APP_DIR / '.env'} 中填入 API Key）")
        return _result(False)

    fp = key_fingerprint(api_key)
    checks["api_key"]["ok"] = True
    checks["api_key"]["fingerprint"] = fp
    client = ArkKnowledgeVideoClient(api_key=api_key, base_url=base_url)

    # 2. Managed Agents / 知识视频场景权限（创建后立即删除，不产生生成费用）
    test_sid: Optional[str] = None
    try:
        test_sid, create_req_id = client.create_session(title="knowledge-video preflight check")
        checks["knowledge_video_scene"]["ok"] = True
        checks["knowledge_video_scene"]["test_session_id"] = test_sid
        checks["knowledge_video_scene"]["create_request_id"] = create_req_id
    except Exception as exc:
        msg = str(exc)
        checks["knowledge_video_scene"]["error"] = msg
        if "HTTP 401" in msg:
            errors.append("API Key 无效或与接入地址不属于同一环境（401）")
            state.pop("verification", None)
            save_state(state_file, state)
            return _result(False)
        elif "HTTP 403" in msg:
            errors.append("账号未开通 Managed Agents 或知识视频场景权限（403）")
        else:
            errors.append(f"知识视频会话创建失败（{msg[:200]}）")
    finally:
        if test_sid:
            try:
                client.delete_session(test_sid)
                checks["knowledge_video_scene"]["cleaned_up"] = True
            except Exception as exc:
                checks["knowledge_video_scene"]["cleanup_error"] = str(exc)

    # 3. API Key 对必需模型的访问权限（零费用探测）
    model_rows: List[Dict[str, Any]] = []
    not_authorized: List[str] = []
    not_activated: List[str] = []
    other_failed: List[str] = []
    for m in required_models:
        probe = client.probe_model_access(m["id"], m["kind"])
        row = {"id": m["id"], "purpose": m["purpose"], **probe}
        model_rows.append(row)
        if probe["result"] == "key_not_authorized":
            not_authorized.append(m["id"])
        elif probe["result"] == "not_activated":
            not_activated.append(m["id"])
        elif probe["result"] != "granted":
            other_failed.append(f"{m['id']}({probe.get('http') or probe.get('error')})")
    checks["model_access"]["models"] = model_rows
    checks["model_access"]["ok"] = not (not_authorized or not_activated or other_failed)
    if not_authorized:
        errors.append(
            f"当前 API Key 未授权知识视频必需模型 {', '.join(not_authorized)}"
            "（知识视频制作时使用该 Key 的模型权限，需在 API Key 管理中为该 Key 勾选这些模型）"
        )
    if not_activated:
        errors.append(f"账号未开通模型 {', '.join(not_activated)}")
    if other_failed:
        errors.append(f"模型权限探测异常 {', '.join(other_failed)}")

    all_ok = (
        checks["api_key"]["ok"]
        and checks["knowledge_video_scene"]["ok"]
        and checks["model_access"]["ok"]
    )
    if all_ok:
        state["verification"] = {
            "key_fingerprint": fp,
            "base_url": base_url,
            "verified_at": now_iso(),
            "required_models": [m["id"] for m in required_models],
        }
    else:
        # 自检失败时清除旧的通过记录，保证下次 start 仍会触发门禁
        state.pop("verification", None)
    save_state(state_file, state)

    return _result(all_ok)


def needs_preflight(provider: str, state: Dict[str, Any], force_check: bool) -> bool:
    if force_check:
        return True
    load_dotenv(APP_DIR / ".env")
    cfg = PROVIDERS[provider]
    api_key = os.environ.get(str(cfg["api_key_env"]), "").strip()
    base_url = os.environ.get(str(cfg["base_url_env"]), str(cfg["default_base_url"])).strip() or str(
        cfg["default_base_url"]
    )
    if is_placeholder_key(api_key):
        return True
    ver = state.get("verification")
    if not isinstance(ver, dict):
        return True
    return (
        ver.get("key_fingerprint") != key_fingerprint(api_key)
        or ver.get("base_url") != base_url
    )


def poll_session(
    client: ArkKnowledgeVideoClient,
    state: Dict[str, Any],
    state_file: Path,
    output_dir: Path,
    provider: str,
    session_id: str,
    wait_arg: str,
    poll_interval_arg: int,
    output_override: Optional[str] = None,
    no_download: bool = False,
    expect_new_turn: bool = False,
) -> Dict[str, Any]:
    """
    自适应轮询会话：
    - 出现 retries_exhausted 或 failed/terminated -> status="failed"（立刻退出）
    - 出现新的视频链接并完成下载 -> status="completed"（立刻退出）
    - 会话变为 idle 且有新增回复（且无未替换的内部路径）-> status="waiting_user"（立刻退出）
    - 运行中（即使收到普通进度消息）也不提前退出，等满窗口后汇总返回，并按 120s->300s->600s 阶梯退避
    """
    rec = get_session_record(state, session_id)
    if expect_new_turn:
        rec["silent_polls"] = 0
    silent_polls = int(rec.get("silent_polls", 0))
    wait_seconds, poll_interval = resolve_adaptive_timing(silent_polls, wait_arg, poll_interval_arg)

    seen_events: Dict[str, Dict[str, str]] = rec.setdefault("seen_events", {})
    pending_internal: Set[str] = set(rec.get("pending_internal_ids", []))
    downloaded_videos: Dict[str, str] = rec.setdefault("downloaded_video_urls", {})
    downloaded_images: Dict[str, str] = rec.setdefault("downloaded_image_urls", {})

    new_messages: List[Dict[str, str]] = []
    new_video_paths: List[str] = []
    new_video_urls: List[str] = []
    new_image_paths: List[str] = []
    error_detail: Optional[str] = None
    final_status = "running"

    deadline = time.monotonic() + max(0, wait_seconds)
    # 刚提交消息后，服务端状态可能短暂仍为 idle，给几秒过渡时间避免误判本轮已结束
    turn_grace_deadline = time.monotonic() + (8.0 if expect_new_turn else 0.0)

    while True:
        collected: List[Dict[str, Any]] = []
        page: Optional[str] = None
        for _ in range(5):
            res = client.list_events(session_id, page=page, limit=20)
            batch = res.get("data") or []
            collected.extend(batch)
            next_page = res.get("next_page")
            if not next_page or (
                batch
                and batch[-1].get("id") in seen_events
                and batch[-1].get("id") not in pending_internal
            ):
                break
            page = next_page

        collected.sort(key=lambda e: e.get("processed_at") or "")

        for ev in collected:
            ev_id = ev.get("id", "")
            ev_type = ev.get("type", "")
            ts = ev.get("processed_at", "")

            if ev_type == "session.status_idle":
                stop_type = (ev.get("stop_reason") or {}).get("type")
                if stop_type == "retries_exhausted" and ev_id not in seen_events:
                    seen_events[ev_id] = {"type": ev_type, "processed_at": ts, "text": stop_type}
                    error_detail = f"本轮执行失败 (stop_reason={stop_type}, event_id={ev_id})"
                    final_status = "failed"
                continue

            if ev_type != "agent.message":
                continue

            text = extract_event_text(ev)
            if not text:
                continue

            prev = seen_events.get(ev_id)
            if prev is None or normalize_event_text(prev.get("text", "")) != normalize_event_text(text):
                seen_events[ev_id] = {"type": ev_type, "processed_at": ts, "text": text}
                new_messages.append({"id": ev_id, "processed_at": ts, "text": text})

            urls = extract_all_https_urls(text)
            v_urls, i_urls = classify_urls(urls)

            if v_urls:
                pending_internal.discard(ev_id)
                for vu in v_urls:
                    if strip_url_query(vu) not in {strip_url_query(u) for u in downloaded_videos}:
                        new_video_urls.append(vu)
                        if not no_download:
                            if output_override and len(new_video_paths) == 0:
                                target = Path(output_override)
                            else:
                                idx = len(downloaded_videos) + 1
                                target = output_dir / f"{session_id}_v{idx}.mp4"
                            download_file(vu, target)
                            downloaded_videos[vu] = str(target.resolve())
                            new_video_paths.append(str(target.resolve()))
                        else:
                            downloaded_videos[vu] = ""
            elif "/mnt/session/outputs/" in text:
                pending_internal.add(ev_id)

            if i_urls and not no_download:
                for iu in i_urls:
                    if strip_url_query(iu) not in {strip_url_query(u) for u in downloaded_images}:
                        ext = Path(urllib.parse.urlsplit(iu).path).suffix.lower() or ".png"
                        idx = len(downloaded_images) + 1
                        img_target = output_dir / session_id / "previews" / f"preview_{idx}{ext}"
                        try:
                            download_file(iu, img_target)
                            downloaded_images[iu] = str(img_target.resolve())
                            new_image_paths.append(str(img_target.resolve()))
                        except Exception:
                            # 预览图下载失败不中断主流程
                            pass

        if final_status == "failed":
            break

        sess = client.get_session(session_id)
        remote_status = sess.get("status", "")
        if sess.get("title") and not rec.get("title"):
            rec["title"] = sess["title"]

        if remote_status in ("failed", "terminated"):
            final_status = "failed"
            error_detail = f"会话状态已变为 {remote_status}"
            break

        if new_video_urls and not pending_internal:
            final_status = "completed"
            break

        if remote_status == "idle" and not pending_internal:
            # 如果是刚发完消息还没切到 running，等待短暂宽限期
            if expect_new_turn and not new_messages and time.monotonic() < turn_grace_deadline:
                pass
            elif seen_events:
                final_status = "waiting_user"
                break

        if time.monotonic() >= deadline:
            final_status = "running"
            break

        sleep_sec = min(poll_interval, max(0.5, deadline - time.monotonic()))
        time.sleep(sleep_sec)

    if final_status in ("waiting_user", "completed", "failed"):
        next_silent = 0
    elif wait_seconds > 0:
        next_silent = min(silent_polls + 1, len(ADAPTIVE_SCHEDULE) - 1)
    else:
        next_silent = silent_polls

    next_wait, next_interval = ADAPTIVE_SCHEDULE[next_silent]

    rec["silent_polls"] = next_silent
    rec["pending_internal_ids"] = sorted(pending_internal)
    rec["last_status"] = final_status
    rec["updated_at"] = now_iso()
    state["latest_session_id"] = session_id
    save_state(state_file, state)

    return {
        "ok": final_status != "failed",
        "provider": provider,
        "status": final_status,
        "session_id": session_id,
        "title": rec.get("title", ""),
        "new_messages": new_messages,
        "preview_images": new_image_paths,
        "video_urls": new_video_urls,
        "video_paths": new_video_paths,
        "pending_internal_paths": bool(pending_internal),
        "wait_used": wait_seconds,
        "poll_interval_used": poll_interval,
        "silent_polls": next_silent,
        "next_wait": next_wait,
        "next_poll_interval": next_interval,
        "error": error_detail,
    }


def make_client(provider: str) -> ArkKnowledgeVideoClient:
    load_dotenv(APP_DIR / ".env")
    cfg = PROVIDERS[provider]
    api_key_env = str(cfg["api_key_env"])
    base_url_env = str(cfg["base_url_env"])
    default_base_url = str(cfg["default_base_url"])
    api_key = os.environ.get(api_key_env, "").strip()
    base_url = os.environ.get(base_url_env, default_base_url).strip() or default_base_url
    if is_placeholder_key(api_key):
        raise RuntimeError(
            f"未找到有效的 {api_key_env}（provider={provider}），请在 {APP_DIR / '.env'} 或环境变量中配置。"
        )
    return ArkKnowledgeVideoClient(api_key=api_key, base_url=base_url)


def resolve_session_id(state: Dict[str, Any], arg_sid: Optional[str]) -> str:
    sid = arg_sid or state.get("latest_session_id")
    if not sid:
        raise RuntimeError("未指定 --session-id，且本地暂无历史会话记录。请先执行 start。")
    return sid


def emit_json(obj: Dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2), flush=True)


def add_provider_arg(p: argparse.ArgumentParser, is_subcommand: bool = False) -> None:
    kwargs: Dict[str, Any] = {
        "choices": sorted(PROVIDERS.keys()),
        "help": "服务商：volcengine（默认，火山方舟）或 byteplus（BytePlus ModelArk），也可用 KV_PROVIDER 环境变量指定",
    }
    if is_subcommand:
        kwargs["default"] = argparse.SUPPRESS
    p.add_argument("--provider", **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="知识视频 API 多轮对话状态机 CLI（支持 volcengine / byteplus）")
    add_provider_arg(parser, is_subcommand=False)
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="安装/环境自检：验证 API Key、knowledge-video 场景权限与 Key 的必需模型访问权限")
    add_provider_arg(p_check, is_subcommand=True)

    p_start = sub.add_parser("start", help="创建新会话并提交首条制作需求")
    add_provider_arg(p_start, is_subcommand=True)
    p_start.add_argument("prompt", help="一句话制作需求")
    p_start.add_argument("--title", help="会话标题（默认取需求前 40 字）")
    p_start.add_argument("--vault-id", action="append", dest="vault_ids", help="关联的 Vault ID（可多次传入）")
    p_start.add_argument("--wait", default="auto", help="等待秒数或 auto 自适应（默认 auto：120/300/600s）")
    p_start.add_argument("--poll-interval", type=int, default=0, help="轮询间隔秒数（0 表示跟随自适应 10/15/20s）")
    p_start.add_argument("-o", "--output", help="指定成片输出路径")
    p_start.add_argument("--no-download", action="store_true", help="仅返回链接不自动下载")
    p_start.add_argument("--skip-check", action="store_true", help="跳过首次运行前的自动环境自检")
    p_start.add_argument("--force-check", action="store_true", help="强制在发起前重新执行环境自检")

    p_reply = sub.add_parser("reply", help="向已有会话回复确认、补充信息或视频修改意见")
    add_provider_arg(p_reply, is_subcommand=True)
    p_reply.add_argument("message", help="回复给知识视频 Agent 的内容")
    p_reply.add_argument("--session-id", help="会话 ID（省略则复用最近一次会话）")
    p_reply.add_argument("--wait", default="auto", help="等待秒数或 auto 自适应（默认 auto：120/300/600s）")
    p_reply.add_argument("--poll-interval", type=int, default=0, help="轮询间隔秒数（0 表示跟随自适应 10/15/20s）")
    p_reply.add_argument("-o", "--output", help="指定新版成片输出路径")
    p_reply.add_argument("--no-download", action="store_true", help="仅返回链接不自动下载")

    p_status = sub.add_parser("status", help="查询已有会话最新进度或继续等待本轮结束")
    add_provider_arg(p_status, is_subcommand=True)
    p_status.add_argument("--session-id", help="会话 ID（省略则复用最近一次会话）")
    p_status.add_argument("--wait", default="auto", help="等待秒数或 auto 自适应（传 0 表示立即查一次，默认 auto：120/300/600s）")
    p_status.add_argument("--poll-interval", type=int, default=0, help="轮询间隔秒数（0 表示跟随自适应 10/15/20s）")
    p_status.add_argument("-o", "--output", help="指定成片输出路径")
    p_status.add_argument("--no-download", action="store_true", help="仅返回链接不自动下载")

    p_list = sub.add_parser("list", help="列出本地保存的会话记录")
    add_provider_arg(p_list, is_subcommand=True)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    provider = DEFAULT_PROVIDER

    try:
        provider = resolve_provider(getattr(args, "provider", None))
        state_file = get_state_file(provider)
        output_dir = get_output_dir(provider)
        state = load_state(state_file)

        if args.command == "check":
            res = run_preflight_check(provider=provider, state=state, state_file=state_file)
            emit_json(res)
            return 0 if res["ok"] else 2

        if args.command == "list":
            items = [
                {
                    "session_id": sid,
                    "title": rec.get("title", ""),
                    "last_status": rec.get("last_status", ""),
                    "updated_at": rec.get("updated_at", ""),
                    "videos": list(rec.get("downloaded_video_urls", {}).values()),
                }
                for sid, rec in state.get("sessions", {}).items()
            ]
            emit_json(
                {
                    "ok": True,
                    "provider": provider,
                    "app_dir": str(APP_DIR),
                    "verified": isinstance(state.get("verification"), dict),
                    "latest_session_id": state.get("latest_session_id"),
                    "sessions": items,
                }
            )
            return 0

        if args.command == "start":
            if not args.skip_check and needs_preflight(provider, state, args.force_check):
                check_res = run_preflight_check(provider=provider, state=state, state_file=state_file)
                if not check_res["ok"]:
                    emit_json(check_res)
                    return 2

            client = make_client(provider)
            title = args.title or args.prompt.strip()[:40]
            sid, req_id = client.create_session(title=title, vault_ids=args.vault_ids)
            get_session_record(state, sid, title=title)
            evt_id, evt_req_id = client.submit_text_message(sid, args.prompt)
            result = poll_session(
                client=client,
                state=state,
                state_file=state_file,
                output_dir=output_dir,
                provider=provider,
                session_id=sid,
                wait_arg=args.wait,
                poll_interval_arg=args.poll_interval,
                output_override=args.output,
                no_download=args.no_download,
                expect_new_turn=True,
            )
            result["create_request_id"] = req_id
            result["submit_event_id"] = evt_id
            result["submit_request_id"] = evt_req_id
            emit_json(result)
            return 0 if result["ok"] else 2

        client = make_client(provider)

        if args.command == "reply":
            sid = resolve_session_id(state, args.session_id)
            evt_id, evt_req_id = client.submit_text_message(sid, args.message)
            result = poll_session(
                client=client,
                state=state,
                state_file=state_file,
                output_dir=output_dir,
                provider=provider,
                session_id=sid,
                wait_arg=args.wait,
                poll_interval_arg=args.poll_interval,
                output_override=args.output,
                no_download=args.no_download,
                expect_new_turn=True,
            )
            result["submit_event_id"] = evt_id
            result["submit_request_id"] = evt_req_id
            emit_json(result)
            return 0 if result["ok"] else 2

        if args.command == "status":
            sid = resolve_session_id(state, args.session_id)
            result = poll_session(
                client=client,
                state=state,
                state_file=state_file,
                output_dir=output_dir,
                provider=provider,
                session_id=sid,
                wait_arg=args.wait,
                poll_interval_arg=args.poll_interval,
                output_override=args.output,
                no_download=args.no_download,
                expect_new_turn=False,
            )
            emit_json(result)
            return 0 if result["ok"] else 2

    except Exception as exc:
        emit_json({"ok": False, "provider": provider, "status": "failed", "error": str(exc)})
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
