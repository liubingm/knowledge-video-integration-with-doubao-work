"""HTTP client for Volcengine Ark / BytePlus ModelArk Knowledge Video API."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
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
