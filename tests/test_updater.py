"""Unit tests for multi-file Skill upgrade & rollback in kv.updater."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_SRC = REPO_ROOT / ".agents" / "skills" / "knowledge-video"
SCRIPTS_DIR = SKILL_SRC / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from kv.updater import _safe_extract_zip, fetch_latest_release_zip, upgrade_skill  # noqa: E402


def _build_zip(src_root: Path, zip_path: Path, prefix: str, extra_files: dict[str, str] | None = None) -> None:
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(src_root.rglob("*")):
            if not file_path.is_file():
                continue
            if "__pycache__" in file_path.parts or file_path.suffix in (".pyc", ".pyo"):
                continue
            rel = file_path.relative_to(src_root)
            zf.write(file_path, f"{prefix}/{rel}")
        for rel_str, content in (extra_files or {}).items():
            zf.writestr(f"{prefix}/{rel_str}", content)


class TestSkillUpdater(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kv_test_upgrade_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_existing_install(self) -> Path:
        target = self.tmp / "installed" / "knowledge-video"
        (target / "scripts" / "kv").mkdir(parents=True)
        (target / "outputs").mkdir(parents=True)
        (target / "SKILL.md").write_text("# old skill\n", encoding="utf-8")
        (target / ".env").write_text("ARK_API_KEY=secret-keep-me\n", encoding="utf-8")
        (target / ".kv_state.json").write_text('{"latest_session_id": "sesn-old"}', encoding="utf-8")
        (target / "outputs" / "demo_v1.mp4").write_bytes(b"fake-mp4")
        # Legacy flat script (v0.1/v0.2) + obsolete module that should be removed on upgrade
        (target / "generate_video.py").write_text("# legacy flat\n", encoding="utf-8")
        (target / "scripts" / "kv" / "obsolete_old.py").write_text("# obsolete\n", encoding="utf-8")
        (target / "scripts" / "generate_video.py").write_text("print('old')\n", encoding="utf-8")
        return target

    def test_upgrade_from_pure_skill_zip_syncs_new_modules_and_preserves_user_data(self) -> None:
        target = self._make_existing_install()
        pure_zip = self.tmp / "knowledge-video-skill-v0.5.0.zip"
        _build_zip(
            SKILL_SRC,
            pure_zip,
            prefix="knowledge-video",
            extra_files={"scripts/kv/feishu.py": '"""Future Feishu module."""\nSUPPORTED = True\n'},
        )

        res = upgrade_skill(target_dir=target, from_zip=str(pure_zip))
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "upgraded")
        # New future module synced; obsolete module & legacy flat script cleaned up
        self.assertTrue((target / "scripts" / "kv" / "files.py").is_file())
        self.assertTrue((target / "scripts" / "kv" / "feishu.py").is_file())
        self.assertFalse((target / "scripts" / "kv" / "obsolete_old.py").exists())
        self.assertFalse((target / "generate_video.py").exists())
        self.assertIn("generate_video.py", res["removed_legacy_files"])
        # User data completely untouched
        self.assertEqual((target / ".env").read_text(encoding="utf-8"), "ARK_API_KEY=secret-keep-me\n")
        self.assertIn("sesn-old", (target / ".kv_state.json").read_text(encoding="utf-8"))
        self.assertEqual((target / "outputs" / "demo_v1.mp4").read_bytes(), b"fake-mp4")

    def test_upgrade_from_full_repo_zip_works(self) -> None:
        target = self._make_existing_install()
        repo_zip = self.tmp / "repo-main.zip"
        _build_zip(SKILL_SRC, repo_zip, prefix="repo-main/.agents/skills/knowledge-video")

        res = upgrade_skill(target_dir=target, from_zip=str(repo_zip), dry_run=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "dry_run")
        self.assertIn(".env", res["preserved_user_files"])

    def test_upgrade_refuses_git_repo_without_force(self) -> None:
        res = upgrade_skill(target_dir=SKILL_SRC, from_zip="/nonexistent.zip", force=False)
        self.assertFalse(res["ok"])
        self.assertIn("git pull", res["error"])

    def test_upgrade_rejects_broken_syntax_before_modifying_target(self) -> None:
        target = self._make_existing_install()
        bad_zip = self.tmp / "bad.zip"
        _build_zip(SKILL_SRC, bad_zip, prefix="knowledge-video", extra_files={"scripts/kv/broken.py": "def oops(:\n"})

        with self.assertRaises(Exception):
            upgrade_skill(target_dir=target, from_zip=str(bad_zip))
        # Old files remain intact
        self.assertEqual((target / "SKILL.md").read_text(encoding="utf-8"), "# old skill\n")
        self.assertEqual((target / ".env").read_text(encoding="utf-8"), "ARK_API_KEY=secret-keep-me\n")

    def test_zip_slip_sibling_prefix_rejected(self) -> None:
        extract_dir = self.tmp / "extracted"
        extract_dir.mkdir()
        evil_zip = self.tmp / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../extracted_evil/pwn.txt", "boom")

        with self.assertRaisesRegex(RuntimeError, "不安全的压缩包路径"):
            _safe_extract_zip(evil_zip, extract_dir)
        self.assertFalse((self.tmp / "extracted_evil").exists())

    def test_fetch_latest_release_prefers_redirect_without_api(self) -> None:
        downloaded_urls = []

        def fake_dl(url: str, dest: Path, timeout: float = 60.0) -> None:
            downloaded_urls.append(url)
            dest.write_bytes(b"zip-bytes")

        with mock.patch("kv.updater._resolve_latest_tag_via_redirect", return_value="v0.5.3"), mock.patch(
            "kv.updater._download_url_to_file", side_effect=fake_dl
        ):
            zp, kind, tag = fetch_latest_release_zip("owner/repo", self.tmp)
            self.assertTrue(zp.is_file())
            self.assertEqual(kind, "github_release_skill_zip")
            self.assertEqual(tag, "v0.5.3")
            self.assertEqual(
                downloaded_urls,
                ["https://github.com/owner/repo/releases/download/v0.5.3/knowledge-video-skill-v0.5.3.zip"],
            )


if __name__ == "__main__":
    unittest.main()
