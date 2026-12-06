"""Unit tests for URL extraction and signed-URL deduplication in kv.poller."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / ".agents" / "skills" / "knowledge-video" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from kv.poller import (  # noqa: E402
    classify_urls,
    extract_all_https_urls,
    normalize_event_text,
    strip_url_query,
)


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


if __name__ == "__main__":
    unittest.main()
