"""HTTP client for Volcengine Ark / BytePlus ModelArk Knowledge Video & Files API."""

from __future__ import annotations

import base64
import http.client
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import (
    APP_DIR,
    DEFAULT_BASE_URL,
    PROVIDERS,
    RETRYABLE_CODES,
    is_placeholder_key,
    load_dotenv,
    truncate_utf8,
)


STREAM_CHUNK_SIZE = 256 * 1024  # 256 KiB


def _sanitize_disposition_filename(filename: str) -> str:
    return filename.replace("\\", "_").replace('"', "'").replace("\r", "").replace("\n", "")


def _open_http_connection(
    parsed: urllib.parse.SplitResult,
    timeout: float,
) -> http.client.HTTPConnection:
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if not host:
        raise RuntimeError(f"无效的接入地址：{parsed.geturl()}")
    port = parsed.port or (443 if scheme == "https" else 80)

    proxies = urllib.request.getproxies()
    proxy_url = proxies.get(scheme) or proxies.get("all")
    if proxy_url and not urllib.request.proxy_bypass(host):
        p = urllib.parse.urlsplit(proxy_url)
        p_scheme = p.scheme.lower()
        if p_scheme.startswith("socks"):
            raise RuntimeError(
                f"当前文件上传客户端使用纯标准库 http.client，暂不支持 SOCKS 代理（{proxy_url}）；"
                "请改用 HTTP/HTTPS 代理或设置 NO_PROXY 绕过。"
            )
        p_host = p.hostname
        p_port = p.port or (443 if p_scheme == "https" else 80)
        if p_host:
            tunnel_headers: Optional[Dict[str, str]] = None
            if p.username is not None or p.password is not None:
                raw_cred = f"{urllib.parse.unquote(p.username or '')}:{urllib.parse.unquote(p.password or '')}"
                b64_cred = base64.b64encode(raw_cred.encode("utf-8")).decode("ascii")
                tunnel_headers = {"Proxy-Authorization": f"Basic {b64_cred}"}
            if scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    p_host,
                    p_port,
                    timeout=timeout,
                    context=ssl.create_default_context(),
                )
                conn.set_tunnel(host, port, headers=tunnel_headers)
                return conn
            return http.client.HTTPConnection(p_host, p_port, timeout=timeout)

    if scheme == "https":
        return http.client.HTTPSConnection(
            host,
            port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
    return http.client.HTTPConnection(host, port, timeout=timeout)


def build_multipart_segments(
    boundary: str,
    fields: List[Tuple[str, str]],
    file_field: Optional[Tuple[str, str, str]] = None,
) -> Tuple[bytes, bytes]:
    """
    构建 multipart/form-data 的头部字节串与尾部字节串（文件正文在发送时分块流式写入，避免大文件占满内存）。
    file_field = (field_name, filename, content_type)
    """
    prefix_parts: List[bytes] = []
    b_bytes = boundary.encode("ascii")

    for name, value in fields:
        prefix_parts.append(
            b"--" + b_bytes + b"\r\n"
            + f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            + value.encode("utf-8")
            + b"\r\n"
        )

    if file_field is not None:
        field_name, filename, content_type = file_field
        safe_name = _sanitize_disposition_filename(filename)
        prefix_parts.append(
            b"--" + b_bytes + b"\r\n"
            + f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'.encode("utf-8")
            + f"Content-Type: {content_type}\r\n\r\n".encode("ascii")
        )
        suffix = b"\r\n--" + b_bytes + b"--\r\n"
    else:
        suffix = b"--" + b_bytes + b"--\r\n"

    return b"".join(prefix_parts), suffix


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
                content_type = (e.headers.get("Content-Type") or "").lower()
                raw = e.read().decode("utf-8", errors="replace")

                if e.code == 413:
                    snippet = raw.strip()[:240]
                    raise RuntimeError(
                        f"HTTP 413 请求体过大（{method} {path}, X-Request-Id={req_id}）："
                        f"请缩小单次请求体或先将大文件上传至对象存储后改用 --url 导入。原始响应：{snippet}"
                    ) from e

                err_code = ""
                retry_after: Optional[float] = None
                if "json" in content_type or raw.lstrip().startswith("{"):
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

    def _multipart_post(
        self,
        path: str,
        fields: List[Tuple[str, str]],
        file_path: Optional[Path] = None,
        file_field_name: str = "file",
        file_mime_type: str = "application/octet-stream",
        timeout: float = 300.0,
        max_retries: int = 3,
    ) -> Tuple[Dict[str, Any], str]:
        """纯标准库流式 multipart/form-data POST，不将大文件整份读入内存。"""
        full_url = f"{self.base_url}{path}"
        parsed = urllib.parse.urlsplit(full_url)
        target_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")

        file_size = file_path.stat().st_size if file_path is not None else 0
        boundary = f"----kvFormBoundary{uuid.uuid4().hex}"
        file_meta = (file_field_name, file_path.name, file_mime_type) if file_path is not None else None
        prefix, suffix = build_multipart_segments(boundary, fields, file_field=file_meta)
        content_length = len(prefix) + file_size + len(suffix)

        backoff = 2.0
        for attempt in range(1, max_retries + 1):
            conn = _open_http_connection(parsed, timeout=timeout)
            try:
                conn.putrequest("POST", target_path)
                conn.putheader("Authorization", f"Bearer {self.api_key}")
                conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
                conn.putheader("Content-Length", str(content_length))
                conn.endheaders()

                conn.send(prefix)
                if file_path is not None:
                    with file_path.open("rb") as fp:
                        while True:
                            chunk = fp.read(STREAM_CHUNK_SIZE)
                            if not chunk:
                                break
                            conn.send(chunk)
                conn.send(suffix)

                resp = conn.getresponse()
                status = resp.status
                req_id = resp.getheader("X-Request-Id", "") or ""
                content_type = (resp.getheader("Content-Type") or "").lower()
                raw = resp.read().decode("utf-8", errors="replace")

                if 200 <= status < 300:
                    return (json.loads(raw) if raw.strip() else {}), req_id

                if status == 413:
                    snippet = raw.strip()[:240]
                    raise RuntimeError(
                        f"HTTP 413 文件上传超出网关或服务大小限制（POST {path}, X-Request-Id={req_id}）："
                        f"建议压缩素材或将大文件上传至对象存储后改用 --url 导入。原始响应：{snippet}"
                    )

                err_code = ""
                retry_after: Optional[float] = None
                if "json" in content_type or raw.lstrip().startswith("{"):
                    try:
                        err_obj = json.loads(raw).get("error", {})
                        err_code = err_obj.get("code", "")
                        if "retry_after" in err_obj:
                            retry_after = float(err_obj["retry_after"])
                    except Exception:
                        pass

                retry_hdr = resp.getheader("Retry-After")
                if retry_hdr and retry_after is None:
                    try:
                        retry_after = float(retry_hdr)
                    except ValueError:
                        pass

                if (
                    status in (429, 503)
                    and (not err_code or err_code in RETRYABLE_CODES)
                    and attempt < max_retries
                ):
                    wait_sec = retry_after if retry_after is not None else backoff
                    time.sleep(wait_sec)
                    backoff = min(backoff * 2, 30.0)
                    continue

                raise RuntimeError(
                    f"HTTP {status} on POST {path} (X-Request-Id={req_id}): {raw}"
                )
            except (http.client.HTTPException, OSError) as exc:
                if attempt < max_retries:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
                raise RuntimeError(f"文件上传网络错误（POST {path}）：{exc}") from exc
            finally:
                conn.close()

        raise RuntimeError(f"Exceeded max retries on POST {path}")

    def upload_file(
        self,
        file_path: Path,
        purpose: str = "agent",
        expire_at: Optional[int] = None,
        mime_type: str = "application/octet-stream",
    ) -> Tuple[Dict[str, Any], str]:
        fields: List[Tuple[str, str]] = [("purpose", purpose)]
        if expire_at is not None:
            fields.append(("expire_at", str(expire_at)))
        return self._multipart_post(
            "/files",
            fields=fields,
            file_path=file_path,
            file_field_name="file",
            file_mime_type=mime_type,
        )

    def import_file_url(
        self,
        source_url: str,
        purpose: str = "agent",
        expire_at: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], str]:
        fields: List[Tuple[str, str]] = [
            ("purpose", purpose),
            ("url", source_url),
        ]
        if expire_at is not None:
            fields.append(("expire_at", str(expire_at)))
        return self._multipart_post("/files", fields=fields, file_path=None)

    def get_file(self, file_id: str) -> Tuple[Dict[str, Any], str]:
        return self._request("GET", f"/files/{file_id}")

    def delete_file(self, file_id: str) -> Tuple[Dict[str, Any], str]:
        return self._request("DELETE", f"/files/{file_id}", max_retries=2)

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
        backoff = 1.5
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                method="POST",
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return {"result": "granted", "http": resp.status, "request_id": resp.headers.get("X-Request-Id", "")}
            except urllib.error.HTTPError as e:
                req_id = e.headers.get("X-Request-Id", "")
                code = ""
                try:
                    code = (json.loads(e.read().decode("utf-8", errors="replace") or "{}").get("error") or {}).get(
                        "code", ""
                    )
                except Exception:
                    pass
                if e.code in (429, 503) and attempt < max_attempts:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 8.0)
                    continue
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
                if attempt < max_attempts:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 8.0)
                    continue
                return {"result": "network_error", "error": str(e)}
        return {"result": "unknown", "http": 0, "code": "", "request_id": ""}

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

    def submit_user_message(
        self,
        session_id: str,
        content_blocks: List[Dict[str, Any]],
    ) -> Tuple[str, str]:
        event_id = f"evt-user-{uuid.uuid4().hex[:12]}"
        payload = {
            "events": [
                {
                    "id": event_id,
                    "type": "user.message",
                    "content": content_blocks,
                }
            ]
        }
        data, req_id = self._request("POST", f"/sessions/{session_id}/events", body=payload)
        server_id = (data.get("data") or [{}])[0].get("id", event_id)
        return server_id, req_id

    def submit_text_message(self, session_id: str, text: str) -> Tuple[str, str]:
        return self.submit_user_message(session_id, [{"type": "text", "text": text}])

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
