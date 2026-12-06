"""Files API upload, active polling, local cache reuse, and content-block builder.

Supports both Volcengine Ark and BytePlus ModelArk Files API:
- POST /files (multipart/form-data, purpose=agent, file=@... or url=...)
- GET  /files/{file_id} (poll until status=active & download_url present)
- Builds user.message content blocks (text + document / image / video with source.type="url").
"""

from __future__ import annotations

import hashlib
import mimetypes
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from .client import ArkKnowledgeVideoClient
from .config import key_fingerprint, now_iso
from .state import save_state


DOCUMENT_EXTS = {".pdf"}
IMAGE_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".tiff",
    ".tif",
    ".ico",
    ".icns",
    ".sgi",
    ".jp2",
    ".heic",
    ".heif",
}
VIDEO_EXTS = {".mp4", ".avi", ".mov"}
UNSUPPORTED_OFFICE_EXTS = {".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".key", ".pages"}
PLAIN_TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".json"}

CUSTOM_MIME_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
    ".ico": "image/x-icon",
    ".icns": "image/icns",
    ".sgi": "image/sgi",
    ".jp2": "image/jp2",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".mp4": "video/mp4",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
}

MAX_CONTENT_BLOCKS = 20
MAX_TEXT_CHARS = 32000
MIN_VIDEO_FPS = 0.2
MAX_VIDEO_FPS = 5.0
MIN_EXPIRE_DAYS = 1
MAX_EXPIRE_DAYS = 30


def _extract_extension(path_or_url: str) -> str:
    if path_or_url.lower().startswith(("http://", "https://")):
        raw_path = urllib.parse.urlsplit(path_or_url).path
    else:
        raw_path = path_or_url
    return Path(raw_path).suffix.lower()


def detect_block_type(path_or_url: str, mime_type: Optional[str] = None) -> str:
    """按文件扩展名或 MIME 类型识别知识视频内容块类型：document / image / video。"""
    ext = _extract_extension(path_or_url)
    if ext in DOCUMENT_EXTS:
        return "document"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in UNSUPPORTED_OFFICE_EXTS:
        raise RuntimeError(
            f"不支持直接上传 {ext} 格式（{path_or_url}）：请先将 Word / PPT 导出为 PDF 后再提交。"
        )
    if ext in PLAIN_TEXT_EXTS:
        raise RuntimeError(
            f"纯文本文件（{ext}）无需通过文件块上传，请将正文内容直接写入制作需求文本中。"
        )

    if mime_type:
        m = mime_type.lower().split(";", 1)[0].strip()
        if m == "application/pdf":
            return "document"
        if m.startswith("image/"):
            return "image"
        if m.startswith("video/"):
            return "video"

    supported = "PDF；图片（JPG/PNG/GIF/WEBP/BMP/TIFF/ICO/ICNS/SGI/JP2/HEIC/HEIF）；视频（MP4/AVI/MOV）"
    raise RuntimeError(f"不支持的文件格式（{path_or_url}）。知识视频仅支持：{supported}。")


def guess_mime_type(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext in CUSTOM_MIME_TYPES:
        return CUSTOM_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or "application/octet-stream"


def validate_https_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise RuntimeError(f"source.url 必须是可直接读取的 HTTPS 地址：{cleaned}")
    if not parsed.hostname:
        raise RuntimeError(f"source.url 缺少合法主机名：{cleaned}")
    if parsed.username is not None or parsed.password is not None:
        raise RuntimeError(f"source.url 不能包含用户名或密码：{cleaned}")
    return cleaned


def validate_video_fps(fps: Optional[float]) -> Optional[float]:
    if fps is None:
        return None
    if fps < MIN_VIDEO_FPS or fps > MAX_VIDEO_FPS:
        raise RuntimeError(f"--video-fps 必须在 {MIN_VIDEO_FPS}–{MAX_VIDEO_FPS} 范围内，当前值：{fps}")
    return float(fps)


def compute_expire_at(expire_days: Optional[int]) -> Optional[int]:
    if expire_days is None:
        return None
    if expire_days < MIN_EXPIRE_DAYS or expire_days > MAX_EXPIRE_DAYS:
        raise RuntimeError(
            f"--file-expire-days 必须在 {MIN_EXPIRE_DAYS}–{MAX_EXPIRE_DAYS} 天范围内，当前值：{expire_days}"
        )
    # 留出 60 秒时钟与网络传输缓冲，避免 1 天下限 / 30 天上限边界触发服务端校验误差
    ttl = expire_days * 86400
    if expire_days == MIN_EXPIRE_DAYS:
        ttl += 60
    elif expire_days == MAX_EXPIRE_DAYS:
        ttl -= 60
    return int(time.time()) + ttl


def compute_file_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fp:
        while True:
            chunk = fp.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def wait_file_active(
    client: ArkKnowledgeVideoClient,
    file_id: str,
    poll_interval: float = 2.0,
    timeout: float = 600.0,
) -> Tuple[Dict[str, Any], str]:
    """轮询 GET /files/{file_id} 直到 status=active 且返回有效 download_url。"""
    deadline = time.monotonic() + max(0.0, timeout)
    last_status = "unknown"
    last_req_id = ""
    interval = max(0.5, float(poll_interval))

    while True:
        data, req_id = client.get_file(file_id)
        last_req_id = req_id
        status = str(data.get("status") or "")
        last_status = status
        download_url = str(data.get("download_url") or "").strip()

        if status == "active" and download_url:
            return data, req_id
        if status == "failed":
            err = data.get("error")
            raise RuntimeError(
                f"文件处理失败（file_id={file_id}, X-Request-Id={req_id}）：{err or data}"
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"等待文件就绪超时（file_id={file_id}, last_status={last_status}, "
                f"has_download_url={bool(download_url)}, X-Request-Id={last_req_id}）"
            )
        sleep_sec = min(interval, max(0.2, deadline - time.monotonic()))
        time.sleep(sleep_sec)


def upload_local_file(
    client: ArkKnowledgeVideoClient,
    state: Dict[str, Any],
    state_file: Path,
    file_path: Path,
    expire_days: Optional[int] = None,
    poll_interval: float = 2.0,
    timeout: float = 600.0,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """校验、上传（或复用仍为 active 的缓存文件）并轮询获取 download_url。"""
    resolved = file_path.expanduser().resolve()
    if not resolved.is_file():
        raise RuntimeError(f"未找到本地文件：{resolved}")
    size = resolved.stat().st_size
    if size <= 0:
        raise RuntimeError(f"本地文件为空，无法上传：{resolved}")

    mime_type = guess_mime_type(resolved)
    block_type = detect_block_type(str(resolved), mime_type=mime_type)
    expire_at = compute_expire_at(expire_days)
    sha256 = compute_file_sha256(resolved)

    cache: Dict[str, Dict[str, Any]] = state.setdefault("uploaded_files", {})
    # 顺手清理已过期的历史上传缓存，防止 .kv_state*.json 长期膨胀
    now_ts = int(time.time())
    expired_keys = [
        k
        for k, v in list(cache.items())
        if isinstance(v, dict) and isinstance(v.get("expire_at"), (int, float)) and v["expire_at"] < now_ts - 60
    ]
    for k in expired_keys:
        cache.pop(k, None)

    api_key = getattr(client, "api_key", "")
    base_url = getattr(client, "base_url", "")
    key_fp = key_fingerprint(api_key) if api_key else ""

    if use_cache and sha256 in cache:
        cached_rec = cache[sha256]
        cached_id = str(cached_rec.get("file_id") or "")
        cached_fp = str(cached_rec.get("key_fingerprint") or "")
        cached_base = str(cached_rec.get("base_url") or "")
        same_scope = (not cached_fp or not key_fp or cached_fp == key_fp) and (
            not cached_base or not base_url or cached_base == base_url
        )
        if cached_id and same_scope:
            try:
                detail, req_id = client.get_file(cached_id)
                download_url = str(detail.get("download_url") or "").strip()
                if detail.get("status") == "active" and download_url:
                    if key_fp and not cached_fp:
                        cached_rec["key_fingerprint"] = key_fp
                        cached_rec["base_url"] = base_url
                        save_state(state_file, state)
                    return {
                        "file_id": cached_id,
                        "filename": detail.get("filename") or resolved.name,
                        "local_path": str(resolved),
                        "block_type": block_type,
                        "mime_type": detail.get("mime_type") or mime_type,
                        "bytes": detail.get("bytes", size),
                        "status": "active",
                        "download_url": download_url,
                        "expire_at": detail.get("expire_at"),
                        "cached": True,
                        "request_id": req_id,
                    }
            except Exception:
                # 缓存文件已过期或不属于当前账号，移除失效项并重新上传
                cache.pop(sha256, None)

    upload_resp, upload_req_id = client.upload_file(
        file_path=resolved,
        purpose="agent",
        expire_at=expire_at,
        mime_type=mime_type,
    )
    file_id = str(upload_resp.get("id") or "")
    if not file_id:
        raise RuntimeError(
            f"Files API 上传响应缺少 id（X-Request-Id={upload_req_id}）：{upload_resp}"
        )

    # 官方说明：上传响应不保证返回 download_url，统一通过 GET /files/{id} 确认 active 并取 download_url
    detail, detail_req_id = wait_file_active(
        client=client,
        file_id=file_id,
        poll_interval=poll_interval,
        timeout=timeout,
    )
    download_url = str(detail.get("download_url") or "").strip()

    cache[sha256] = {
        "file_id": file_id,
        "filename": resolved.name,
        "block_type": block_type,
        "bytes": detail.get("bytes", size),
        "expire_at": detail.get("expire_at"),
        "key_fingerprint": key_fp,
        "base_url": base_url,
        "uploaded_at": now_iso(),
    }
    save_state(state_file, state)

    return {
        "file_id": file_id,
        "filename": detail.get("filename") or resolved.name,
        "local_path": str(resolved),
        "block_type": block_type,
        "mime_type": detail.get("mime_type") or mime_type,
        "bytes": detail.get("bytes", size),
        "status": "active",
        "download_url": download_url,
        "expire_at": detail.get("expire_at"),
        "cached": False,
        "upload_request_id": upload_req_id,
        "request_id": detail_req_id,
    }


def import_remote_url(
    client: ArkKnowledgeVideoClient,
    source_url: str,
    expire_days: Optional[int] = None,
    poll_interval: float = 2.0,
    timeout: float = 600.0,
) -> Dict[str, Any]:
    """将已有 HTTPS 直链以 url 字段导入 Files API，并轮询至 active 获取 download_url。"""
    cleaned = validate_https_url(source_url)
    expire_at = compute_expire_at(expire_days)
    upload_resp, upload_req_id = client.import_file_url(
        source_url=cleaned,
        purpose="agent",
        expire_at=expire_at,
    )
    file_id = str(upload_resp.get("id") or "")
    if not file_id:
        raise RuntimeError(
            f"Files API URL 导入响应缺少 id（X-Request-Id={upload_req_id}）：{upload_resp}"
        )
    detail, detail_req_id = wait_file_active(
        client=client,
        file_id=file_id,
        poll_interval=poll_interval,
        timeout=timeout,
    )
    filename = str(detail.get("filename") or Path(urllib.parse.urlsplit(cleaned).path).name or file_id)
    mime_type = str(detail.get("mime_type") or "")
    block_type = detect_block_type(filename, mime_type=mime_type)
    return {
        "file_id": file_id,
        "filename": filename,
        "source_url": cleaned,
        "block_type": block_type,
        "mime_type": mime_type,
        "bytes": detail.get("bytes"),
        "status": "active",
        "download_url": str(detail.get("download_url") or "").strip(),
        "expire_at": detail.get("expire_at"),
        "cached": False,
        "upload_request_id": upload_req_id,
        "request_id": detail_req_id,
    }


def inspect_file(
    client: ArkKnowledgeVideoClient,
    file_id: str,
) -> Dict[str, Any]:
    detail, req_id = client.get_file(file_id)
    filename = str(detail.get("filename") or "")
    mime_type = str(detail.get("mime_type") or "")
    block_type: Optional[str] = None
    try:
        block_type = detect_block_type(filename or file_id, mime_type=mime_type)
    except Exception:
        pass
    return {
        "file_id": detail.get("id") or file_id,
        "filename": filename,
        "purpose": detail.get("purpose"),
        "block_type": block_type,
        "mime_type": mime_type,
        "bytes": detail.get("bytes"),
        "status": detail.get("status"),
        "download_url": detail.get("download_url"),
        "created_at": detail.get("created_at"),
        "expire_at": detail.get("expire_at"),
        "error": detail.get("error"),
        "request_id": req_id,
    }


def validate_message_inputs(
    text: str,
    files: Optional[List[str]] = None,
    urls: Optional[List[str]] = None,
    import_urls: bool = False,
    expire_days: Optional[int] = None,
    video_fps: Optional[float] = None,
    doc_title: Optional[Union[str, List[str]]] = None,
) -> None:
    """在发起任何网络上传或创建会话前，先完成全部本地参数与文件合法性校验。"""
    cleaned_text = text.strip()
    if not cleaned_text:
        raise RuntimeError("消息文本不能为空，必须至少包含 1 个非空 text 内容块。")
    if len(cleaned_text) > MAX_TEXT_CHARS:
        raise RuntimeError(
            f"文本长度超出限制：最多 {MAX_TEXT_CHARS} 个字符，当前为 {len(cleaned_text)} 个字符。"
        )
    validate_video_fps(video_fps)
    compute_expire_at(expire_days)

    file_list = list(files or [])
    url_list = list(urls or [])
    total = len(file_list) + len(url_list)
    if 1 + total > MAX_CONTENT_BLOCKS:
        raise RuntimeError(
            f"单条消息最多包含 {MAX_CONTENT_BLOCKS} 个内容块（含 1 个 text 块，最多 {MAX_CONTENT_BLOCKS - 1} 个附件），"
            f"当前传入了 {total} 个附件。"
        )

    doc_count = 0
    for raw_path in file_list:
        p = Path(raw_path).expanduser().resolve()
        if not p.is_file():
            raise RuntimeError(f"未找到本地文件：{p}")
        if p.stat().st_size <= 0:
            raise RuntimeError(f"本地文件为空，无法上传：{p}")
        if detect_block_type(str(p), mime_type=guess_mime_type(p)) == "document":
            doc_count += 1

    for raw_url in url_list:
        cleaned = validate_https_url(raw_url)
        if not import_urls:
            if detect_block_type(cleaned) == "document":
                doc_count += 1

    if not import_urls:
        doc_titles = [doc_title] if isinstance(doc_title, str) and doc_title else [t for t in (doc_title or []) if t] if not isinstance(doc_title, str) else []
        if doc_titles and doc_count > 0 and len(doc_titles) != doc_count:
            raise RuntimeError(
                f"--doc-title 数量（{len(doc_titles)}）与 PDF 文档附件数量（{doc_count}）不一致；"
                "传入多个 PDF 时请按顺序为每个 PDF 各传一次 --doc-title，或省略该参数。"
            )


def prepare_attachments(
    client: ArkKnowledgeVideoClient,
    state: Dict[str, Any],
    state_file: Path,
    files: Optional[List[str]] = None,
    urls: Optional[List[str]] = None,
    import_urls: bool = False,
    expire_days: Optional[int] = None,
    poll_interval: float = 2.0,
    timeout: float = 600.0,
    use_cache: bool = True,
) -> List[Dict[str, Any]]:
    """统一准备所有本地文件与外部 URL 附件，返回可供内容块构建器使用的列表。"""
    file_list = list(files or [])
    url_list = list(urls or [])
    total = len(file_list) + len(url_list)
    if 1 + total > MAX_CONTENT_BLOCKS:
        raise RuntimeError(
            f"单条消息最多包含 {MAX_CONTENT_BLOCKS} 个内容块（含 1 个 text 块，最多 {MAX_CONTENT_BLOCKS - 1} 个附件），"
            f"当前传入了 {total} 个附件。"
        )

    prepared: List[Dict[str, Any]] = []
    for raw_path in file_list:
        info = upload_local_file(
            client=client,
            state=state,
            state_file=state_file,
            file_path=Path(raw_path),
            expire_days=expire_days,
            poll_interval=poll_interval,
            timeout=timeout,
            use_cache=use_cache,
        )
        prepared.append(
            {
                "block_type": info["block_type"],
                "url": info["download_url"],
                "filename": info["filename"],
                "file_id": info["file_id"],
                "bytes": info.get("bytes"),
                "cached": info.get("cached", False),
                "via": "files_api_upload",
            }
        )

    for raw_url in url_list:
        cleaned = validate_https_url(raw_url)
        if import_urls:
            info = import_remote_url(
                client=client,
                source_url=cleaned,
                expire_days=expire_days,
                poll_interval=poll_interval,
                timeout=timeout,
            )
            prepared.append(
                {
                    "block_type": info["block_type"],
                    "url": info["download_url"],
                    "filename": info["filename"],
                    "file_id": info["file_id"],
                    "bytes": info.get("bytes"),
                    "cached": False,
                    "via": "files_api_import",
                }
            )
        else:
            block_type = detect_block_type(cleaned)
            filename = Path(urllib.parse.urlsplit(cleaned).path).name or cleaned
            prepared.append(
                {
                    "block_type": block_type,
                    "url": cleaned,
                    "filename": filename,
                    "file_id": None,
                    "bytes": None,
                    "cached": False,
                    "via": "direct_url",
                }
            )

    return prepared


def build_user_content_blocks(
    text: str,
    attachments: Optional[List[Dict[str, Any]]] = None,
    doc_title: Optional[Union[str, List[str]]] = None,
    doc_context: Optional[str] = None,
    video_fps: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    构建符合知识视频 API 规范的 user.message.content 内容块数组：
    - 至少 1 个非空 text 块（≤ 32,000 Unicode 字符）
    - 总块数 1–20
    - 文件块使用 source.type="url"（支持 document / image / video）
    """
    cleaned_text = text.strip()
    if not cleaned_text:
        raise RuntimeError("消息文本不能为空，必须至少包含 1 个非空 text 内容块。")
    if len(cleaned_text) > MAX_TEXT_CHARS:
        raise RuntimeError(
            f"文本长度超出限制：最多 {MAX_TEXT_CHARS} 个字符，当前为 {len(cleaned_text)} 个字符。"
        )

    fps = validate_video_fps(video_fps)
    atts = list(attachments or [])
    if 1 + len(atts) > MAX_CONTENT_BLOCKS:
        raise RuntimeError(
            f"单条消息内容块总数不能超过 {MAX_CONTENT_BLOCKS}（当前 {1 + len(atts)} 个）。"
        )

    if isinstance(doc_title, str):
        doc_titles: List[str] = [doc_title] if doc_title else []
    else:
        doc_titles = [t for t in (doc_title or []) if t]

    doc_count = sum(1 for a in atts if a["block_type"] == "document")
    if doc_titles and doc_count > 0 and len(doc_titles) != doc_count:
        raise RuntimeError(
            f"--doc-title 数量（{len(doc_titles)}）与 PDF 文档附件数量（{doc_count}）不一致；"
            "传入多个 PDF 时请按顺序为每个 PDF 各传一次 --doc-title，或省略该参数。"
        )

    blocks: List[Dict[str, Any]] = [{"type": "text", "text": cleaned_text}]
    doc_idx = 0

    for att in atts:
        btype = att["block_type"]
        url = validate_https_url(att["url"])
        source: Dict[str, Any] = {"type": "url", "url": url}
        if btype == "video" and fps is not None:
            source["fps"] = fps

        block: Dict[str, Any] = {"type": btype, "source": source}
        if btype == "document":
            title = att.get("title") or (doc_titles[doc_idx] if doc_idx < len(doc_titles) else None)
            doc_idx += 1
            context = att.get("context") or doc_context
            if title:
                block["title"] = title
            if context:
                block["context"] = context
        blocks.append(block)

    return blocks
