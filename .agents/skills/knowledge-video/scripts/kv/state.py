"""Local session state persistence (.kv_state*.json)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

from .config import now_iso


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


def resolve_session_id(state: Dict[str, Any], arg_sid: Optional[str]) -> str:
    sid = arg_sid or state.get("latest_session_id")
    if not sid:
        raise RuntimeError("未指定 --session-id，且本地暂无历史会话记录。请先执行 start。")
    return sid
