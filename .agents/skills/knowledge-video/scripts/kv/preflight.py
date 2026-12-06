"""Preflight environment check and start auto-gate."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import VERSION
from .client import ArkKnowledgeVideoClient
from .config import (
    APP_DIR,
    PROVIDERS,
    is_placeholder_key,
    key_fingerprint,
    load_dotenv,
    now_iso,
)
from .state import save_state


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
            "version": VERSION,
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
        if "HTTP 403" in msg:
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
