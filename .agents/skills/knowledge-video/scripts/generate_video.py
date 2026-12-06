#!/usr/bin/env python3
"""
知识视频 API 多轮对话状态机 CLI（支持火山方舟 Volcengine 与海外版 BytePlus ModelArk）
纯 Python 标准库，兼容 Python 3.9+

命令：
- check   : 环境自检（API Key 配置、knowledge-video 场景权限、Key 对必需模型的访问权限，零费用）
- upload  : 上传本地 PDF/图片/视频或导入公网 URL 至 Files API，轮询至 active 返回 download_url
- start   : 创建会话、提交首条需求（支持 --file / --url 附件）并自适应轮询
- reply   : 向已有会话回复风格选择、补充说明（支持 --file / --url 附件）或成片修改意见
- status  : 查询已有会话最新进度或继续等待本轮完成
- list    : 列出本地记录的会话历史
- version : 输出当前 Skill 版本号与运行目录
- upgrade : 自动升级独立安装的 Skill（支持在线拉取 Release 纯 Skill 包或 --from-zip 离线包）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

# 确保无论从哪个工作目录调用，都能稳定导入同目录下的 kv 模块包
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from kv import GITHUB_REPO, VERSION  # noqa: E402
from kv.client import make_client  # noqa: E402
from kv.config import (  # noqa: E402
    APP_DIR,
    DEFAULT_PROVIDER,
    PROVIDERS,
    SKILL_DIR,
    get_output_dir,
    get_state_file,
    resolve_provider,
)
from kv.files import (  # noqa: E402
    build_user_content_blocks,
    import_remote_url,
    inspect_file,
    prepare_attachments,
    upload_local_file,
    validate_message_inputs,
)
from kv.poller import poll_session  # noqa: E402
from kv.preflight import needs_preflight, run_preflight_check  # noqa: E402
from kv.state import get_session_record, load_state, resolve_session_id, save_state  # noqa: E402
from kv.updater import upgrade_skill  # noqa: E402


def emit_json(obj: Dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2), flush=True)


def add_provider_arg(p: argparse.ArgumentParser, is_subcommand: bool = False) -> None:
    kwargs: Dict[str, Any] = {
        "choices": sorted(PROVIDERS.keys()),
        "help": "服务商：volcengine（默认，火山方舟）或 byteplus（BytePlus ModelArk），也可用 KV_PROVIDER 环境变量指定",
    }
    if is_subcommand:
        kwargs["default"] = argparse.SUPPRESS
    p.add_argument("--provider", **kwargs)


def add_attachment_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--file",
        action="append",
        dest="files",
        help="本地附件路径（PDF / 图片 / 视频，可多次传入；自动经 Files API 上传取得 download_url）",
    )
    p.add_argument(
        "--url",
        action="append",
        dest="urls",
        help="公网可读的 HTTPS 文件直链（PDF / 图片 / 视频，可多次传入）",
    )
    p.add_argument(
        "--import-urls",
        action="store_true",
        help="将 --url 传入的外部链接先通过 Files API 转存导入后再填入 source.url",
    )
    p.add_argument(
        "--doc-title",
        action="append",
        dest="doc_titles",
        help="PDF document 块的可选标题（多个 PDF 时按顺序各传一次）",
    )
    p.add_argument("--doc-context", help="PDF document 块的可选用途说明（如「作为讲解内容依据」）")
    p.add_argument("--video-fps", type=float, help="参考视频可选抽帧率（范围 0.2–5）")
    p.add_argument("--file-expire-days", type=int, help="Files API 文件保留天数（1–30 天，默认 7 天）")
    p.add_argument("--file-poll-interval", type=float, default=2.0, help="等待文件变为 active 的轮询间隔秒数（默认 2s）")
    p.add_argument("--file-timeout", type=float, default=600.0, help="等待文件变为 active 的最大秒数（默认 600s）")
    p.add_argument("--no-file-cache", action="store_true", help="忽略本地文件上传缓存，强制重新上传")


def _summarize_attachments(attachments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "filename": a["filename"],
            "block_type": a["block_type"],
            "file_id": a.get("file_id"),
            "bytes": a.get("bytes"),
            "via": a.get("via"),
            "cached": a.get("cached", False),
        }
        for a in attachments
    ]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="知识视频 API 多轮对话状态机 CLI（支持 volcengine / byteplus）")
    add_provider_arg(parser, is_subcommand=False)
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="安装/环境自检：验证 API Key、knowledge-video 场景权限与 Key 的必需模型访问权限")
    add_provider_arg(p_check, is_subcommand=True)

    p_upload = sub.add_parser("upload", help="上传本地 PDF/图片/视频或导入外部 URL 至 Files API，获取 download_url")
    add_provider_arg(p_upload, is_subcommand=True)
    p_upload.add_argument("file_path", nargs="?", help="本地文件路径（PDF / 图片 / 视频）")
    p_upload.add_argument("--url", dest="source_url", help="通过 Files API 导入公网可读的 HTTPS 文件地址")
    p_upload.add_argument("--file-id", help="查询已有文件 ID 的状态与最新 download_url")
    p_upload.add_argument("--expire-days", type=int, help="文件保留天数（1–30 天，默认 7 天）")
    p_upload.add_argument("--poll-interval", type=float, default=2.0, help="轮询间隔秒数（默认 2s）")
    p_upload.add_argument("--timeout", type=float, default=600.0, help="等待 active 最大秒数（默认 600s）")
    p_upload.add_argument("--no-cache", action="store_true", help="忽略本地上传缓存，强制重新上传")

    p_start = sub.add_parser("start", help="创建新会话并提交首条制作需求（支持附带 PDF/图片/视频）")
    add_provider_arg(p_start, is_subcommand=True)
    p_start.add_argument("prompt", help="一句话制作需求")
    p_start.add_argument("--title", help="会话标题（默认取需求前 40 字）")
    p_start.add_argument("--vault-id", action="append", dest="vault_ids", help="关联的 Vault ID（可多次传入）")
    add_attachment_args(p_start)
    p_start.add_argument("--wait", default="auto", help="等待秒数或 auto 自适应（默认 auto：120/300/600s）")
    p_start.add_argument("--poll-interval", type=int, default=0, help="轮询间隔秒数（0 表示跟随自适应 10/15/20s）")
    p_start.add_argument("-o", "--output", help="指定成片输出路径")
    p_start.add_argument("--no-download", action="store_true", help="仅返回链接不自动下载")
    p_start.add_argument("--skip-check", action="store_true", help="跳过首次运行前的自动环境自检")
    p_start.add_argument("--force-check", action="store_true", help="强制在发起前重新执行环境自检")

    p_reply = sub.add_parser("reply", help="向已有会话回复确认、补充信息/附件或视频修改意见")
    add_provider_arg(p_reply, is_subcommand=True)
    p_reply.add_argument("message", help="回复给知识视频 Agent 的内容")
    p_reply.add_argument("--session-id", help="会话 ID（省略则复用最近一次会话）")
    add_attachment_args(p_reply)
    p_reply.add_argument("--wait", default="auto", help="等待秒数或 auto 自适应（默认 auto：120/300/600s）")
    p_reply.add_argument("--poll-interval", type=int, default=0, help="轮询间隔秒数（0 表示跟随自适应 10/15/20s）")
    p_reply.add_argument("-o", "--output", help="指定新版成片输出路径")
    p_reply.add_argument("--no-download", action="store_true", help="仅返回链接不自动下载")

    p_status = sub.add_parser("status", help="查询已有会话最新进度或继续等待本轮结束")
    add_provider_arg(p_status, is_subcommand=True)
    p_status.add_argument("--session-id", help="会话 ID（省略则复用最近一次会话）")
    p_status.add_argument("--wait", default="auto", help="等待秒数或 auto 自适应（传 0 表示立即查一次，默认 auto：120/300/600s）")
    p_status.add_argument("--poll-interval", type=int, default=0, help="轮询间隔秒数（0 表示跟随自适应 10/15/20s）")
    p_status.add_argument("-o", "--output", help="指定成片输出路径")
    p_status.add_argument("--no-download", action="store_true", help="仅返回链接不自动下载")

    p_list = sub.add_parser("list", help="列出本地保存的会话记录")
    add_provider_arg(p_list, is_subcommand=True)

    sub.add_parser("version", help="输出当前 Skill 版本号与运行目录")

    p_upgrade = sub.add_parser("upgrade", help="自动升级独立安装的 Skill（保留 .env、状态与 outputs/）")
    p_upgrade.add_argument("--from-zip", help="从本地 zip 压缩包离线升级（兼容纯 Skill 包与整仓 zip）")
    p_upgrade.add_argument("--repo", default=GITHUB_REPO, help=f"GitHub 仓库（默认 {GITHUB_REPO}）")
    p_upgrade.add_argument("--dry-run", action="store_true", help="仅校验升级包并预览变更，不修改本地文件")
    p_upgrade.add_argument("--force", action="store_true", help="即使处于 Git 仓库内也强制执行覆写")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    provider = DEFAULT_PROVIDER
    created_session_id: Any = None

    try:
        if args.command == "version":
            emit_json(
                {
                    "ok": True,
                    "version": VERSION,
                    "skill_dir": str(SKILL_DIR),
                    "app_dir": str(APP_DIR),
                }
            )
            return 0

        if args.command == "upgrade":
            res = upgrade_skill(
                target_dir=SKILL_DIR,
                from_zip=args.from_zip,
                repo=args.repo,
                force=args.force,
                dry_run=args.dry_run,
            )
            emit_json(res)
            return 0 if res.get("ok") else 2

        provider = resolve_provider(getattr(args, "provider", None))
        state_file = get_state_file(provider)
        output_dir = get_output_dir(provider)
        state = load_state(state_file)

        if args.command == "check":
            res = run_preflight_check(provider=provider, state=state, state_file=state_file)
            emit_json(res)
            return 0 if res["ok"] else 2

        if args.command == "list":
            items = [
                {
                    "session_id": sid,
                    "title": rec.get("title", ""),
                    "last_status": rec.get("last_status", ""),
                    "updated_at": rec.get("updated_at", ""),
                    "videos": list(rec.get("downloaded_video_urls", {}).values()),
                }
                for sid, rec in state.get("sessions", {}).items()
            ]
            emit_json(
                {
                    "ok": True,
                    "version": VERSION,
                    "provider": provider,
                    "app_dir": str(APP_DIR),
                    "verified": isinstance(state.get("verification"), dict),
                    "latest_session_id": state.get("latest_session_id"),
                    "sessions": items,
                }
            )
            return 0

        if args.command == "upload":
            modes = sum(bool(x) for x in (args.file_path, args.source_url, args.file_id))
            if modes != 1:
                raise RuntimeError("upload 命令需要且仅能指定一项：本地文件路径、--url 或 --file-id。")
            client = make_client(provider)
            if args.file_id:
                info = inspect_file(client=client, file_id=args.file_id)
            elif args.source_url:
                info = import_remote_url(
                    client=client,
                    source_url=args.source_url,
                    expire_days=args.expire_days,
                    poll_interval=args.poll_interval,
                    timeout=args.timeout,
                )
            else:
                info = upload_local_file(
                    client=client,
                    state=state,
                    state_file=state_file,
                    file_path=Path(args.file_path),
                    expire_days=args.expire_days,
                    poll_interval=args.poll_interval,
                    timeout=args.timeout,
                    use_cache=not args.no_cache,
                )
            emit_json({"ok": True, "version": VERSION, "provider": provider, "file": info})
            return 0

        if args.command == "start":
            if not args.skip_check and needs_preflight(provider, state, args.force_check):
                check_res = run_preflight_check(provider=provider, state=state, state_file=state_file)
                if not check_res["ok"]:
                    emit_json(check_res)
                    return 2

            validate_message_inputs(
                text=args.prompt,
                files=args.files,
                urls=args.urls,
                import_urls=args.import_urls,
                expire_days=args.file_expire_days,
                video_fps=args.video_fps,
                doc_title=args.doc_titles,
            )
            client = make_client(provider)
            attachments = prepare_attachments(
                client=client,
                state=state,
                state_file=state_file,
                files=args.files,
                urls=args.urls,
                import_urls=args.import_urls,
                expire_days=args.file_expire_days,
                poll_interval=args.file_poll_interval,
                timeout=args.file_timeout,
                use_cache=not args.no_file_cache,
            )
            content_blocks = build_user_content_blocks(
                text=args.prompt,
                attachments=attachments,
                doc_title=args.doc_titles,
                doc_context=args.doc_context,
                video_fps=args.video_fps,
            )
            title = args.title or args.prompt.strip()[:40]
            sid, req_id = client.create_session(title=title, vault_ids=args.vault_ids)
            created_session_id = sid
            get_session_record(state, sid, title=title)
            state["latest_session_id"] = sid
            save_state(state_file, state)
            evt_id, evt_req_id = client.submit_user_message(sid, content_blocks)
            result = poll_session(
                client=client,
                state=state,
                state_file=state_file,
                output_dir=output_dir,
                provider=provider,
                session_id=sid,
                wait_arg=args.wait,
                poll_interval_arg=args.poll_interval,
                output_override=args.output,
                no_download=args.no_download,
                expect_new_turn=True,
            )
            result["create_request_id"] = req_id
            result["submit_event_id"] = evt_id
            result["submit_request_id"] = evt_req_id
            if attachments:
                result["attachments"] = _summarize_attachments(attachments)
            emit_json(result)
            return 0 if result["ok"] else 2

        client = make_client(provider)

        if args.command == "reply":
            sid = resolve_session_id(state, args.session_id)
            validate_message_inputs(
                text=args.message,
                files=args.files,
                urls=args.urls,
                import_urls=args.import_urls,
                expire_days=args.file_expire_days,
                video_fps=args.video_fps,
                doc_title=args.doc_titles,
            )
            attachments = prepare_attachments(
                client=client,
                state=state,
                state_file=state_file,
                files=args.files,
                urls=args.urls,
                import_urls=args.import_urls,
                expire_days=args.file_expire_days,
                poll_interval=args.file_poll_interval,
                timeout=args.file_timeout,
                use_cache=not args.no_file_cache,
            )
            content_blocks = build_user_content_blocks(
                text=args.message,
                attachments=attachments,
                doc_title=args.doc_titles,
                doc_context=args.doc_context,
                video_fps=args.video_fps,
            )
            evt_id, evt_req_id = client.submit_user_message(sid, content_blocks)
            result = poll_session(
                client=client,
                state=state,
                state_file=state_file,
                output_dir=output_dir,
                provider=provider,
                session_id=sid,
                wait_arg=args.wait,
                poll_interval_arg=args.poll_interval,
                output_override=args.output,
                no_download=args.no_download,
                expect_new_turn=True,
            )
            result["submit_event_id"] = evt_id
            result["submit_request_id"] = evt_req_id
            if attachments:
                result["attachments"] = _summarize_attachments(attachments)
            emit_json(result)
            return 0 if result["ok"] else 2

        if args.command == "status":
            sid = resolve_session_id(state, args.session_id)
            result = poll_session(
                client=client,
                state=state,
                state_file=state_file,
                output_dir=output_dir,
                provider=provider,
                session_id=sid,
                wait_arg=args.wait,
                poll_interval_arg=args.poll_interval,
                output_override=args.output,
                no_download=args.no_download,
                expect_new_turn=False,
            )
            emit_json(result)
            return 0 if result["ok"] else 2

    except Exception as exc:
        err_out: Dict[str, Any] = {
            "ok": False,
            "version": VERSION,
            "provider": provider,
            "status": "failed",
            "error": str(exc),
        }
        if created_session_id:
            err_out["session_id"] = created_session_id
        emit_json(err_out)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
