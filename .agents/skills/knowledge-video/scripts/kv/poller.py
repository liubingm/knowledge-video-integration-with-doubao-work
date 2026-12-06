"""Adaptive session poller, signed-URL deduplication, and atomic media downloader."""

from __future__ import annotations

import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from . import VERSION
from .client import ArkKnowledgeVideoClient
from .config import ADAPTIVE_SCHEDULE, now_iso, resolve_adaptive_timing
from .state import get_session_record, save_state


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


def download_file(url: str, output_path: Path, max_retries: int = 3) -> int:
    """带重试与原子落盘的文件下载，避免中途断网留下损坏的半截媒体文件。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    backoff = 2.0

    for attempt in range(1, max(1, max_retries) + 1):
        tmp_path = output_path.parent / f".{output_path.name}.{uuid.uuid4().hex[:6]}.part"
        total_bytes = 0
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=120) as resp, tmp_path.open("wb") as f:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    f.write(chunk)
                    total_bytes += len(chunk)
            os.replace(str(tmp_path), str(output_path))
            return total_bytes
        except urllib.error.HTTPError as e:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            if e.code in (429, 500, 502, 503, 504) and attempt < max_retries:
                time.sleep(backoff)
                backoff = min(backoff * 2, 16.0)
                continue
            raise
        except (urllib.error.URLError, OSError):
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            if attempt < max_retries:
                time.sleep(backoff)
                backoff = min(backoff * 2, 16.0)
                continue
            raise

    raise RuntimeError(f"下载文件超过最大重试次数：{output_path.name}")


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
    - 会话变为 idle 且已有 Agent 回复（且无未替换的内部路径）-> status="waiting_user"（立刻退出）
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

    # 兼容历史版本中带签名参数的 key，统一归一化到无查询参数的稳定 key 集合
    downloaded_video_keys: Set[str] = {strip_url_query(u) for u in downloaded_videos}
    downloaded_image_keys: Set[str] = {strip_url_query(u) for u in downloaded_images}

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
                stop_type = str((ev.get("stop_reason") or {}).get("type") or "")
                if ev_id and ev_id not in seen_events:
                    seen_events[ev_id] = {"type": ev_type, "processed_at": ts, "text": stop_type}
                    if stop_type == "retries_exhausted":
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
                    v_key = strip_url_query(vu)
                    if v_key not in downloaded_video_keys:
                        new_video_urls.append(vu)
                        if not no_download:
                            if output_override and len(new_video_paths) == 0:
                                target = Path(output_override)
                            else:
                                v_ext = Path(urllib.parse.urlsplit(vu).path).suffix.lower() or ".mp4"
                                idx = len(downloaded_video_keys) + 1
                                target = output_dir / f"{session_id}_v{idx}{v_ext}"
                            download_file(vu, target)
                            downloaded_videos[v_key] = str(target.resolve())
                            new_video_paths.append(str(target.resolve()))
                        else:
                            downloaded_videos[v_key] = ""
                        downloaded_video_keys.add(v_key)
            elif "/mnt/session/outputs/" in text:
                pending_internal.add(ev_id)

            if i_urls and not no_download:
                for iu in i_urls:
                    i_key = strip_url_query(iu)
                    if i_key not in downloaded_image_keys:
                        ext = Path(urllib.parse.urlsplit(iu).path).suffix.lower() or ".png"
                        idx = len(downloaded_image_keys) + 1
                        img_target = output_dir / session_id / "previews" / f"preview_{idx}{ext}"
                        try:
                            download_file(iu, img_target)
                            downloaded_images[i_key] = str(img_target.resolve())
                            downloaded_image_keys.add(i_key)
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

        has_agent_message = any(v.get("type") == "agent.message" for v in seen_events.values())
        if remote_status == "idle" and not pending_internal:
            if expect_new_turn and not new_messages and time.monotonic() < turn_grace_deadline:
                pass
            elif has_agent_message:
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
        "version": VERSION,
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
