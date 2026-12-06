"""Unit tests for URL extraction and signed-URL deduplication in kv.poller."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / ".agents" / "skills" / "knowledge-video" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from kv.poller import (  # noqa: E402
    classify_urls,
    download_file,
    extract_all_https_urls,
    normalize_event_text,
    poll_session,
    strip_url_query,
)
from kv.state import load_state, save_state  # noqa: E402


class TestPollerDedup(unittest.TestCase):
    def test_strip_url_query(self) -> None:
        u1 = "https://tos.example.com/a/b.png?X-Tos-Date=20261205T01&X-Tos-Signature=aaa"
        u2 = "https://tos.example.com/a/b.png?X-Tos-Date=20261205T02&X-Tos-Signature=bbb"
        self.assertEqual(strip_url_query(u1), "https://tos.example.com/a/b.png")
        self.assertEqual(strip_url_query(u1), strip_url_query(u2))

    def test_normalize_event_text_ignores_rotating_signatures(self) -> None:
        t1 = "预览：`https://tos.example.com/img.png?Sig=111` 视频：[下载](https://tos.example.com/v1.mp4?Sig=222)"
        t2 = "预览：`https://tos.example.com/img.png?Sig=999` 视频：[下载](https://tos.example.com/v1.mp4?Sig=888)"
        self.assertEqual(normalize_event_text(t1), normalize_event_text(t2))

    def test_classify_urls(self) -> None:
        text = "见 [video](https://a.com/out/v1.mp4?s=1) 和 `https://a.com/p/1.png?s=2`"
        urls = extract_all_https_urls(text)
        videos, images = classify_urls(urls)
        self.assertEqual(len(videos), 1)
        self.assertEqual(len(images), 1)
        self.assertTrue(videos[0].startswith("https://a.com/out/v1.mp4"))
        self.assertTrue(images[0].startswith("https://a.com/p/1.png"))

    def test_atomic_save_state_and_load_state(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kv_test_state_"))
        try:
            sf = tmp / ".kv_state.json"
            save_state(sf, {"latest_session_id": "sesn-1", "sessions": {}})
            self.assertEqual(load_state(sf)["latest_session_id"], "sesn-1")
            self.assertEqual(list(tmp.glob("*.tmp")), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_download_file_cleans_part_on_failure(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kv_test_dl_"))
        try:
            target = tmp / "out.mp4"
            with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
                with self.assertRaises(urllib.error.URLError):
                    download_file("https://example.com/v.mp4", target, max_retries=1)
            self.assertFalse(target.exists())
            self.assertEqual(list(tmp.glob("*.part")), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_poll_session_records_normal_idle_and_normalizes_video_ext(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kv_test_poll_"))
        try:
            sf = tmp / ".kv_state.json"
            out_dir = tmp / "outputs"
            state: Dict[str, Any] = {"latest_session_id": None, "sessions": {}}

            class MockClient:
                def list_events(self, sid: str, page: Optional[str] = None, limit: int = 20) -> Dict[str, Any]:
                    return {
                        "data": [
                            {
                                "id": "ev-idle-1",
                                "type": "session.status_idle",
                                "processed_at": "2026-12-06T00:00:02Z",
                                "stop_reason": {"type": "end_turn"},
                            },
                            {
                                "id": "ev-msg-1",
                                "type": "agent.message",
                                "processed_at": "2026-12-06T00:00:01Z",
                                "content": [
                                    {"type": "text", "text": "完成：`https://cdn.example.com/clip.mov?sig=abc`"}
                                ],
                            },
                        ]
                    }

                def get_session(self, sid: str) -> Dict[str, Any]:
                    return {"status": "idle", "title": "demo"}

            def fake_dl(url: str, path: Path, max_retries: int = 3) -> int:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"mov-data")
                return 8

            with mock.patch("kv.poller.download_file", side_effect=fake_dl):
                res = poll_session(
                    client=MockClient(),  # type: ignore[arg-type]
                    state=state,
                    state_file=sf,
                    output_dir=out_dir,
                    provider="volcengine",
                    session_id="sesn-mov",
                    wait_arg="0",
                    poll_interval_arg=1,
                )
            self.assertEqual(res["status"], "completed")
            self.assertTrue(res["video_paths"][0].endswith("sesn-mov_v1.mov"))
            rec = state["sessions"]["sesn-mov"]
            self.assertIn("ev-idle-1", rec["seen_events"])
            self.assertIn("https://cdn.example.com/clip.mov", rec["downloaded_video_urls"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
