"""Self-upgrade engine for standalone / global Knowledge Video Skill installations.

Design guarantees:
- Syncs managed code paths (SKILL.md, .env.example, and the entire scripts/ tree)
  so adding/renaming/removing future .py modules under scripts/kv/ always works cleanly.
- Never touches user data (.env, .kv_state*.json, outputs/, or any custom user files).
- Accepts both GitHub Release pure Skill zip (knowledge-video/SKILL.md) and full repo zip
  (repo-main/.agents/skills/knowledge-video/SKILL.md).
- Resolves latest Release via GitHub 302 redirect first (avoids anonymous API 403 rate limits).
- Pre-validates syntax with py_compile, creates a backup, verifies the upgraded CLI in a
  fresh subprocess, and rolls back automatically on any failure.
"""

from __future__ import annotations

import json
import os
import py_compile
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import GITHUB_REPO, SKILL_ASSET_PREFIX, VERSION
from .config import SKILL_DIR


MANAGED_FILES = ("SKILL.md", ".env.example")
PROTECTED_PATTERNS = (".env", ".kv_state*.json", "outputs")
IGNORE_NAMES = {"__pycache__", ".DS_Store", ".git"}


def is_inside_git_repo(skill_dir: Path) -> Optional[Path]:
    """Return the enclosing git repo root if skill_dir lives inside a git checkout."""
    for candidate in [skill_dir, *list(skill_dir.parents)[:3]]:
        if (candidate / ".git").exists():
            return candidate
    return None


def find_skill_root(extracted_dir: Path) -> Path:
    """Locate the Skill root directory inside an extracted zip (pure Skill zip or full repo zip)."""
    if (extracted_dir / "SKILL.md").is_file() and (extracted_dir / "scripts" / "generate_video.py").is_file():
        return extracted_dir

    candidates: List[Path] = []
    for skill_md in extracted_dir.rglob("SKILL.md"):
        parent = skill_md.parent
        if (parent / "scripts" / "generate_video.py").is_file():
            candidates.append(parent)
    if candidates:
        candidates.sort(key=lambda p: len(p.parts))
        return candidates[0]

    raise RuntimeError(
        "压缩包中未找到有效的 Skill 目录（需包含 SKILL.md 和 scripts/generate_video.py）。"
    )


def extract_package_version(skill_root: Path, fallback: str = "unknown") -> str:
    init_file = skill_root / "scripts" / "kv" / "__init__.py"
    if init_file.is_file():
        m = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', init_file.read_text(encoding="utf-8"), re.M)
        if m:
            return m.group(1).strip()
    return fallback


def validate_skill_package(skill_root: Path) -> List[str]:
    """Validate required files and compile-check every .py file in scripts/."""
    required = [skill_root / "SKILL.md", skill_root / "scripts" / "generate_video.py"]
    for req in required:
        if not req.is_file():
            raise RuntimeError(f"升级包不完整，缺少必要文件：{req.name}")

    py_files = sorted((skill_root / "scripts").rglob("*.py"))
    if not py_files:
        raise RuntimeError("升级包的 scripts/ 目录中未找到任何 Python 文件。")

    rel_files: List[str] = []
    for pyf in py_files:
        py_compile.compile(str(pyf), doraise=True)
        rel_files.append(str(pyf.relative_to(skill_root)))
    return rel_files


def _copy_scripts_tree(src_scripts: Path, dst_scripts: Path) -> List[str]:
    copied: List[str] = []
    for root, dirs, files in os.walk(src_scripts):
        dirs[:] = [d for d in dirs if d not in IGNORE_NAMES and not d.endswith(".egg-info")]
        rel_dir = Path(root).relative_to(src_scripts)
        target_dir = dst_scripts / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for fname in files:
            if fname in IGNORE_NAMES or fname.endswith((".pyc", ".pyo")):
                continue
            src_file = Path(root) / fname
            dst_file = target_dir / fname
            shutil.copy2(src_file, dst_file)
            copied.append(str(Path("scripts") / rel_dir / fname))
    entry = dst_scripts / "generate_video.py"
    if entry.is_file():
        mode = entry.stat().st_mode
        entry.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return sorted(copied)


def _download_url_to_file(url: str, dest: Path, timeout: float = 60.0) -> None:
    dl_req = urllib.request.Request(url, headers={"User-Agent": f"knowledge-video-skill/{VERSION}"})
    with urllib.request.urlopen(dl_req, timeout=timeout) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)


def _resolve_latest_tag_via_redirect(repo: str, timeout: float = 20.0) -> Optional[str]:
    """
    通过 github.com/<repo>/releases/latest 的 302 重定向解析最新 Release tag。
    不消耗 api.github.com 匿名配额（共享出口 IP 不会遇到 403 限流）。
    """
    latest_url = f"https://github.com/{repo}/releases/latest"
    req = urllib.request.Request(
        latest_url,
        method="HEAD",
        headers={"User-Agent": f"knowledge-video-skill/{VERSION}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
    except Exception:
        return None

    m = re.search(r"/releases/tag/([^/?#]+)$", urllib.parse.urlsplit(final_url).path)
    return urllib.parse.unquote(m.group(1)) if m else None


def fetch_latest_release_zip(repo: str, work_dir: Path) -> Tuple[Path, str, str]:
    """Download the latest GitHub Release pure Skill zip (redirect first, API fallback, main.zip last resort)."""
    zip_path = work_dir / "release.zip"

    # 1. 免 API 限流：通过 releases/latest 302 重定向拿最新 tag，直接下载纯 Skill 包
    tag_via_redirect = _resolve_latest_tag_via_redirect(repo)
    if tag_via_redirect:
        asset_url = f"https://github.com/{repo}/releases/download/{tag_via_redirect}/{SKILL_ASSET_PREFIX}{tag_via_redirect}.zip"
        try:
            _download_url_to_file(asset_url, zip_path)
            return zip_path, "github_release_skill_zip", tag_via_redirect
        except Exception:
            # 该 tag 可能没有挂纯 Skill 资产，继续尝试 GitHub API 或回退
            pass

    # 2. GitHub Releases API（兼容自定义命名资产或 zipball）
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"knowledge-video-skill/{VERSION}",
    }
    download_url = f"https://github.com/{repo}/archive/refs/heads/main.zip"
    source_kind = "github_main_zip"
    tag_name = tag_via_redirect or "main"

    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            rel = json.loads(resp.read().decode("utf-8"))
        tag_name = str(rel.get("tag_name") or tag_name)
        assets = rel.get("assets") or []
        skill_asset = next(
            (
                a
                for a in assets
                if isinstance(a, dict)
                and str(a.get("name", "")).startswith(SKILL_ASSET_PREFIX)
                and str(a.get("name", "")).endswith(".zip")
                and a.get("browser_download_url")
            ),
            None,
        )
        if skill_asset:
            download_url = str(skill_asset["browser_download_url"])
            source_kind = "github_release_skill_zip"
        elif rel.get("zipball_url"):
            download_url = str(rel["zipball_url"])
            source_kind = "github_release_zipball"
    except Exception:
        if tag_via_redirect:
            download_url = f"https://github.com/{repo}/archive/refs/tags/{tag_via_redirect}.zip"
            source_kind = "github_tag_zip"

    _download_url_to_file(download_url, zip_path)
    return zip_path, source_kind, tag_name


def _list_preserved_user_files(target_dir: Path) -> List[str]:
    preserved: List[str] = []
    if (target_dir / ".env").is_file():
        preserved.append(".env")
    for p in sorted(target_dir.glob(".kv_state*.json")):
        preserved.append(p.name)
    if (target_dir / "outputs").exists():
        preserved.append("outputs/")
    return preserved


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """安全解压压缩包：严格防御 Zip Slip（含同前缀目录名绕过与绝对路径）。"""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (dest_dir / member.filename).resolve()
            try:
                member_path.relative_to(dest_resolved)
            except ValueError as exc:
                raise RuntimeError(f"检测到不安全的压缩包路径：{member.filename}") from exc
        zf.extractall(dest_dir)


def _restore_backup(target_dir: Path, backup_dir: Path) -> None:
    if (backup_dir / "scripts").is_dir():
        dst_scripts = target_dir / "scripts"
        if dst_scripts.exists():
            shutil.rmtree(dst_scripts)
        shutil.move(str(backup_dir / "scripts"), str(dst_scripts))
    for fname in MANAGED_FILES:
        bf = backup_dir / fname
        if bf.is_file():
            shutil.copy2(bf, target_dir / fname)


def upgrade_skill(
    target_dir: Path = SKILL_DIR,
    from_zip: Optional[str] = None,
    repo: str = GITHUB_REPO,
    force: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Upgrade a standalone/global Knowledge Video Skill directory safely.
    - Online mode (default): downloads latest GitHub Release pure Skill zip.
    - Offline mode (--from-zip): upgrades from a local zip (pure Skill zip or repo zip).
    """
    target_dir = target_dir.resolve()
    git_root = is_inside_git_repo(target_dir)
    if git_root is not None and not force:
        return {
            "ok": False,
            "version": VERSION,
            "status": "failed",
            "target_dir": str(target_dir),
            "error": (
                f"当前 Skill 位于 Git 仓库（{git_root}）内，请直接使用 `git pull` 升级；"
                "若确认要覆写文件，可附加 --force。"
            ),
            "conclusion": "当前处于 Git 仓库中，建议直接运行 `git pull` 完成升级。",
        }

    with tempfile.TemporaryDirectory(prefix="kv_upgrade_") as tmp_str:
        tmp_dir = Path(tmp_str)
        if from_zip:
            zip_path = Path(from_zip).expanduser().resolve()
            if not zip_path.is_file():
                raise RuntimeError(f"未找到指定的升级压缩包：{zip_path}")
            source_kind = "local_zip"
            tag_hint = zip_path.stem
        else:
            zip_path, source_kind, tag_hint = fetch_latest_release_zip(repo, tmp_dir)

        extract_dir = tmp_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_zip(zip_path, extract_dir)

        src_root = find_skill_root(extract_dir)
        validated_py = validate_skill_package(src_root)
        new_version = extract_package_version(src_root, fallback=tag_hint.lstrip("v"))
        preserved = _list_preserved_user_files(target_dir)

        if dry_run:
            return {
                "ok": True,
                "status": "dry_run",
                "old_version": VERSION,
                "new_version": new_version,
                "source": source_kind,
                "target_dir": str(target_dir),
                "would_sync_python_files": validated_py,
                "preserved_user_files": preserved,
                "conclusion": f"预演通过：将从 v{VERSION} 升级至 v{new_version}，共 {len(validated_py)} 个脚本文件，用户配置与历史数据保持不变。",
            }

        run_suffix = f"{int(time.time())}_{uuid.uuid4().hex[:6]}"
        backup_dir = target_dir / f".kv_upgrade_backup_{run_suffix}"
        staged_scripts = target_dir / f".scripts_staging_{run_suffix}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        updated_files: List[str] = []
        removed_legacy: List[str] = []

        try:
            # 1. Backup existing managed files and scripts/
            existing_scripts = target_dir / "scripts"
            if existing_scripts.is_dir():
                shutil.copytree(existing_scripts, backup_dir / "scripts")
            for fname in MANAGED_FILES:
                ef = target_dir / fname
                if ef.is_file():
                    shutil.copy2(ef, backup_dir / fname)

            # 2. Replace scripts/ atomically via staging directory
            if staged_scripts.exists():
                shutil.rmtree(staged_scripts)
            updated_files.extend(_copy_scripts_tree(src_root / "scripts", staged_scripts))
            if existing_scripts.exists():
                shutil.rmtree(existing_scripts)
            shutil.move(str(staged_scripts), str(existing_scripts))

            # 3. Sync SKILL.md and .env.example
            for fname in MANAGED_FILES:
                sf = src_root / fname
                if sf.is_file():
                    shutil.copy2(sf, target_dir / fname)
                    updated_files.append(fname)

            # 4. Clean up legacy v0.1/v0.2 flat generate_video.py in standalone skill root
            legacy_flat = target_dir / "generate_video.py"
            if legacy_flat.is_file():
                legacy_flat.unlink()
                removed_legacy.append("generate_video.py")

            # 5. Smoke-test newly installed scripts in a fresh Python process
            smoke_cmd = [sys.executable, str(target_dir / "scripts" / "generate_video.py"), "version"]
            proc = subprocess.run(
                smoke_cmd,
                cwd=str(target_dir),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"新版脚本启动自检失败：{proc.stderr.strip() or proc.stdout.strip()}")

        except Exception as exc:
            _restore_backup(target_dir, backup_dir)
            shutil.rmtree(staged_scripts, ignore_errors=True)
            shutil.rmtree(backup_dir, ignore_errors=True)
            raise RuntimeError(f"升级失败并已自动回滚：{exc}") from exc

        shutil.rmtree(staged_scripts, ignore_errors=True)
        shutil.rmtree(backup_dir, ignore_errors=True)

        return {
            "ok": True,
            "status": "upgraded",
            "old_version": VERSION,
            "new_version": new_version,
            "source": source_kind,
            "target_dir": str(target_dir),
            "updated_files": sorted(updated_files),
            "removed_legacy_files": removed_legacy,
            "preserved_user_files": preserved,
            "conclusion": (
                f"升级成功（v{VERSION} → v{new_version}），已保留您的配置与历史数据。"
                "请新开一个对话以加载新版 Skill，如需复检可运行 check。"
            ),
        }
