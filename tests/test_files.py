"""Unit tests for Files API upload, polling, validation, caching, and content blocks."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / ".agents" / "skills" / "knowledge-video" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from kv.client import ArkKnowledgeVideoClient, _open_http_connection, build_multipart_segments  # noqa: E402
from kv.files import (  # noqa: E402
    build_user_content_blocks,
    compute_expire_at,
    detect_block_type,
    guess_mime_type,
    import_remote_url,
    prepare_attachments,
    upload_local_file,
    validate_https_url,
    validate_message_inputs,
    validate_video_fps,
    wait_file_active,
)


class FakeFilesClient:
    """In-memory mock for ArkKnowledgeVideoClient Files API methods."""

    def __init__(self, statuses: Optional[List[Tuple[str, str]]] = None) -> None:
        self.statuses = list(statuses or [("processing", ""), ("active", "https://tos.example.com/f.pdf?sig=1")])
        self.upload_calls: List[Dict[str, Any]] = []
        self.import_calls: List[Dict[str, Any]] = []
        self.get_calls: List[str] = []
        self.poll_idx = 0

    def upload_file(
        self,
        file_path: Path,
        purpose: str = "agent",
        expire_at: Optional[int] = None,
        mime_type: str = "application/octet-stream",
    ) -> Tuple[Dict[str, Any], str]:
        self.upload_calls.append({"path": file_path, "purpose": purpose, "expire_at": expire_at, "mime": mime_type})
        return {"id": "file-mock-1", "status": "processing", "filename": file_path.name}, "req-up-1"

    def import_file_url(
        self,
        source_url: str,
        purpose: str = "agent",
        expire_at: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], str]:
        self.import_calls.append({"url": source_url, "purpose": purpose, "expire_at": expire_at})
        return {"id": "file-url-1", "status": "processing"}, "req-imp-1"

    def get_file(self, file_id: str) -> Tuple[Dict[str, Any], str]:
        self.get_calls.append(file_id)
        idx = min(self.poll_idx, len(self.statuses) - 1)
        status, url = self.statuses[idx]
        self.poll_idx += 1
        resp: Dict[str, Any] = {
            "id": file_id,
            "filename": "facts.pdf",
            "mime_type": "application/pdf",
            "bytes": 123,
            "status": status,
            "download_url": url,
            "expire_at": 1800000000,
        }
        if status == "failed":
            resp["error"] = {"code": "ParseFailed", "message": "corrupted pdf"}
        return resp, f"req-get-{self.poll_idx}"


class TestFilesValidationAndBlocks(unittest.TestCase):
    def test_detect_block_type_supported_and_rejected(self) -> None:
        self.assertEqual(detect_block_type("/tmp/a.pdf"), "document")
        for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".ico", ".icns", ".sgi", ".jp2", ".heic", ".heif"):
            self.assertEqual(detect_block_type(f"img{ext}"), "image")
        for ext in (".mp4", ".avi", ".mov"):
            self.assertEqual(detect_block_type(f"https://cdn.example.com/clip{ext}?sig=1"), "video")

        with self.assertRaisesRegex(RuntimeError, "导出为 PDF"):
            detect_block_type("slides.pptx")
        with self.assertRaisesRegex(RuntimeError, "导出为 PDF"):
            detect_block_type("brief.docx")
        with self.assertRaisesRegex(RuntimeError, "纯文本文件"):
            detect_block_type("notes.txt")
        with self.assertRaises(RuntimeError):
            detect_block_type("archive.zip")

    def test_validate_https_url(self) -> None:
        self.assertEqual(validate_https_url("https://example.com/a.pdf?sig=1"), "https://example.com/a.pdf?sig=1")
        with self.assertRaises(RuntimeError):
            validate_https_url("http://example.com/a.pdf")
        with self.assertRaises(RuntimeError):
            validate_https_url("https://user:pass@example.com/a.pdf")
        with self.assertRaises(RuntimeError):
            validate_https_url("https:///no-host.pdf")

    def test_validate_video_fps_and_expire_days(self) -> None:
        self.assertEqual(validate_video_fps(0.2), 0.2)
        self.assertEqual(validate_video_fps(5.0), 5.0)
        with self.assertRaises(RuntimeError):
            validate_video_fps(0.1)
        with self.assertRaises(RuntimeError):
            validate_video_fps(5.5)

        self.assertIsNotNone(compute_expire_at(7))
        with self.assertRaises(RuntimeError):
            compute_expire_at(0)
        with self.assertRaises(RuntimeError):
            compute_expire_at(31)

    def test_build_user_content_blocks(self) -> None:
        blocks = build_user_content_blocks(
            text="根据材料生成 60 秒视频",
            attachments=[
                {"block_type": "document", "url": "https://example.com/a.pdf?s=1"},
                {"block_type": "image", "url": "https://example.com/b.png?s=2"},
                {"block_type": "video", "url": "https://example.com/c.mp4?s=3"},
            ],
            doc_title="缓存指南",
            doc_context="作为讲解依据",
            video_fps=2.0,
        )
        self.assertEqual(len(blocks), 4)
        self.assertEqual(blocks[0], {"type": "text", "text": "根据材料生成 60 秒视频"})
        self.assertEqual(blocks[1]["title"], "缓存指南")
        self.assertEqual(blocks[1]["context"], "作为讲解依据")
        self.assertEqual(blocks[1]["source"], {"type": "url", "url": "https://example.com/a.pdf?s=1"})
        self.assertEqual(blocks[2], {"type": "image", "source": {"type": "url", "url": "https://example.com/b.png?s=2"}})
        self.assertEqual(blocks[3], {"type": "video", "source": {"type": "url", "url": "https://example.com/c.mp4?s=3", "fps": 2.0}})

    def test_enforce_20_block_limit_and_text_limit(self) -> None:
        too_many = [{"block_type": "image", "url": f"https://example.com/{i}.png"} for i in range(20)]
        with self.assertRaisesRegex(RuntimeError, "20"):
            build_user_content_blocks("hello", attachments=too_many)
        with self.assertRaisesRegex(RuntimeError, "32000"):
            build_user_content_blocks("x" * 32001)
        with self.assertRaises(RuntimeError):
            build_user_content_blocks("   ")


class TestFilesUploadFlowAndStreaming(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kv_test_files_"))
        self.sample_pdf = self.tmp / "差旅指南.pdf"
        self.sample_pdf.write_bytes(b"%PDF-1.4\nhello\n%%EOF\n")
        self.state_file = self.tmp / ".kv_state.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_upload_polls_processing_to_active_and_caches(self) -> None:
        client = FakeFilesClient(
            statuses=[
                ("processing", ""),
                ("active", "https://tos.example.com/facts.pdf?sig=v1"),
                ("active", "https://tos.example.com/facts.pdf?sig=v2"),
            ]
        )
        state: Dict[str, Any] = {"sessions": {}}
        info1 = upload_local_file(
            client=client,  # type: ignore[arg-type]
            state=state,
            state_file=self.state_file,
            file_path=self.sample_pdf,
            expire_days=7,
            poll_interval=0.01,
            timeout=5.0,
        )
        self.assertFalse(info1["cached"])
        self.assertEqual(info1["file_id"], "file-mock-1")
        self.assertEqual(info1["download_url"], "https://tos.example.com/facts.pdf?sig=v1")
        self.assertEqual(len(client.upload_calls), 1)
        self.assertEqual(len(client.get_calls), 2)

        # Second call reuses cached file_id after verifying GET /files/{id} is still active
        info2 = upload_local_file(
            client=client,  # type: ignore[arg-type]
            state=state,
            state_file=self.state_file,
            file_path=self.sample_pdf,
            poll_interval=0.01,
            timeout=5.0,
        )
        self.assertTrue(info2["cached"])
        self.assertEqual(info2["download_url"], "https://tos.example.com/facts.pdf?sig=v2")
        self.assertEqual(len(client.upload_calls), 1)

    def test_wait_file_active_raises_on_failed(self) -> None:
        client = FakeFilesClient(statuses=[("failed", "")])
        with self.assertRaisesRegex(RuntimeError, "ParseFailed"):
            wait_file_active(client=client, file_id="file-bad", poll_interval=0.01, timeout=2.0)  # type: ignore[arg-type]

    def test_import_remote_url_and_prepare_attachments(self) -> None:
        client = FakeFilesClient(statuses=[("active", "https://tos.example.com/imported.pdf?sig=1")])
        state: Dict[str, Any] = {"sessions": {}}
        imp = import_remote_url(client=client, source_url="https://cdn.example.com/a.pdf", poll_interval=0.01)  # type: ignore[arg-type]
        self.assertEqual(imp["file_id"], "file-url-1")
        self.assertEqual(imp["block_type"], "document")

        atts = prepare_attachments(
            client=client,  # type: ignore[arg-type]
            state=state,
            state_file=self.state_file,
            files=[str(self.sample_pdf)],
            urls=["https://cdn.example.com/ref.png"],
            import_urls=False,
            poll_interval=0.01,
        )
        self.assertEqual([a["via"] for a in atts], ["files_api_upload", "direct_url"])
        self.assertEqual([a["block_type"] for a in atts], ["document", "image"])

    def test_validate_message_inputs_catches_errors_before_upload(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "未找到本地文件"):
            validate_message_inputs("ok", files=[str(self.tmp / "missing.pdf")])
        empty = self.tmp / "empty.pdf"
        empty.write_bytes(b"")
        with self.assertRaisesRegex(RuntimeError, "为空"):
            validate_message_inputs("ok", files=[str(empty)])

    def test_streaming_multipart_and_http_413_non_json(self) -> None:
        recorded: List[Dict[str, Any]] = []

        class FakeResponse:
            def __init__(self, status: int, headers: Dict[str, str], body: bytes) -> None:
                self.status = status
                self._headers = {k.lower(): v for k, v in headers.items()}
                self._body = body

            def getheader(self, name: str, default: Optional[str] = None) -> Optional[str]:
                return self._headers.get(name.lower(), default)

            def read(self) -> bytes:
                return self._body

        class FakeConn:
            def __init__(self) -> None:
                self.method = ""
                self.path = ""
                self.headers: Dict[str, str] = {}
                self.chunks: List[bytes] = []
                self.closed = False

            def putrequest(self, method: str, path: str) -> None:
                self.method = method
                self.path = path

            def putheader(self, key: str, value: str) -> None:
                self.headers[key] = value

            def endheaders(self) -> None:
                pass

            def send(self, data: bytes) -> None:
                self.chunks.append(data)

            def getresponse(self) -> FakeResponse:
                body = b"".join(self.chunks)
                recorded.append(
                    {
                        "method": self.method,
                        "path": self.path,
                        "headers": dict(self.headers),
                        "chunks": list(self.chunks),
                        "body": body,
                    }
                )
                if b"TRIGGER_413" in body:
                    return FakeResponse(
                        413,
                        {"Content-Type": "text/html", "X-Request-Id": "req-413-test"},
                        b"<html>413 Request Entity Too Large</html>",
                    )
                return FakeResponse(
                    200,
                    {"Content-Type": "application/json", "X-Request-Id": "req-200-test"},
                    json.dumps({"id": "file-stream-ok", "status": "active"}).encode(),
                )

            def close(self) -> None:
                self.closed = True

        with mock.patch("kv.client._open_http_connection", side_effect=lambda *a, **kw: FakeConn()):
            c = ArkKnowledgeVideoClient(api_key="test-key", base_url="https://ark.example.com/api/v3")
            resp, req_id = c.upload_file(
                self.sample_pdf,
                purpose="agent",
                expire_at=1800000000,
                mime_type=guess_mime_type(self.sample_pdf),
            )
            self.assertEqual(resp["id"], "file-stream-ok")
            self.assertEqual(req_id, "req-200-test")
            req0 = recorded[0]
            self.assertEqual(req0["method"], "POST")
            self.assertEqual(req0["path"], "/api/v3/files")
            self.assertIn("multipart/form-data; boundary=", req0["headers"]["Content-Type"])
            self.assertEqual(req0["headers"]["Authorization"], "Bearer test-key")
            self.assertEqual(int(req0["headers"]["Content-Length"]), len(req0["body"]))
            self.assertIn(b'name="purpose"\r\n\r\nagent\r\n', req0["body"])
            self.assertIn(b'name="expire_at"\r\n\r\n1800000000\r\n', req0["body"])
            self.assertIn(b"%PDF-1.4\nhello\n%%EOF\n", req0["body"])

            big_file = self.tmp / "big.pdf"
            big_file.write_bytes(b"TRIGGER_413")
            with self.assertRaisesRegex(RuntimeError, "HTTP 413.*req-413-test"):
                c.upload_file(big_file, purpose="agent", mime_type="application/pdf")

    def test_build_multipart_segments_without_file(self) -> None:
        prefix, suffix = build_multipart_segments("B123", [("purpose", "agent"), ("url", "https://a.com/x.pdf")])
        full = prefix + suffix
        self.assertIn(b"--B123\r\n", full)
        self.assertIn(b"https://a.com/x.pdf", full)
        self.assertTrue(full.endswith(b"--B123--\r\n"))

    def test_cache_isolated_by_key_and_prunes_expired(self) -> None:
        client_a = FakeFilesClient(statuses=[("active", "https://tos.example.com/a.pdf?sig=1")])
        client_a.api_key = "key-account-A"  # type: ignore[attr-defined]
        client_a.base_url = "https://ark.cn-beijing.volces.com/api/v3"  # type: ignore[attr-defined]
        state: Dict[str, Any] = {
            "sessions": {},
            "uploaded_files": {
                "deadbeef": {"file_id": "file-expired", "expire_at": 1000},
            },
        }
        info_a = upload_local_file(
            client=client_a,  # type: ignore[arg-type]
            state=state,
            state_file=self.state_file,
            file_path=self.sample_pdf,
            poll_interval=0.01,
        )
        self.assertFalse(info_a["cached"])
        self.assertNotIn("deadbeef", state["uploaded_files"])

        # Different API key must NOT reuse key-account-A's cached file_id
        client_b = FakeFilesClient(statuses=[("active", "https://tos.example.com/b.pdf?sig=2")])
        client_b.api_key = "key-account-B"  # type: ignore[attr-defined]
        client_b.base_url = "https://ark.cn-beijing.volces.com/api/v3"  # type: ignore[attr-defined]
        info_b = upload_local_file(
            client=client_b,  # type: ignore[arg-type]
            state=state,
            state_file=self.state_file,
            file_path=self.sample_pdf,
            poll_interval=0.01,
        )
        self.assertFalse(info_b["cached"])
        self.assertEqual(len(client_b.upload_calls), 1)

    def test_multi_pdf_doc_titles_mapping_and_mismatch_error(self) -> None:
        two_pdfs = [
            {"block_type": "document", "url": "https://example.com/1.pdf"},
            {"block_type": "document", "url": "https://example.com/2.pdf"},
        ]
        blocks = build_user_content_blocks("compare", attachments=two_pdfs, doc_title=["文档一", "文档二"])
        self.assertEqual(blocks[1]["title"], "文档一")
        self.assertEqual(blocks[2]["title"], "文档二")

        with self.assertRaisesRegex(RuntimeError, "--doc-title 数量"):
            build_user_content_blocks("compare", attachments=two_pdfs, doc_title=["只有一个标题"])

    def test_proxy_basic_auth_and_socks_rejection(self) -> None:
        import urllib.parse

        parsed = urllib.parse.urlsplit("https://ark.cn-beijing.volces.com/api/v3/files")
        with mock.patch("urllib.request.getproxies", return_value={"https": "socks5://127.0.0.1:1080"}), mock.patch(
            "urllib.request.proxy_bypass", return_value=False
        ):
            with self.assertRaisesRegex(RuntimeError, "SOCKS"):
                _open_http_connection(parsed, timeout=10)

        with mock.patch(
            "urllib.request.getproxies", return_value={"https": "http://alice:s3cr3t@proxy.local:8080"}
        ), mock.patch("urllib.request.proxy_bypass", return_value=False):
            conn = _open_http_connection(parsed, timeout=10)
            self.assertEqual(conn._tunnel_host, "ark.cn-beijing.volces.com")
            self.assertEqual(conn._tunnel_port, 443)
            self.assertIn("Proxy-Authorization", conn._tunnel_headers)
            self.assertTrue(conn._tunnel_headers["Proxy-Authorization"].startswith("Basic "))


if __name__ == "__main__":
    unittest.main()
