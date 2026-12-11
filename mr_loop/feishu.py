from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .config import LoopConfig
from .models import MrRunState, utc_now_iso

_OPTIONAL_MACOS_NOTIFY_STATE = (
    Path.home() / "Library" / "Application Support" / "Codex Feishu Notify" / "state.json"
)

NOTIFY_STATUSES = {"PASSED", "BLOCKED", "MAX_ROUNDS", "FAILED"}


def resolve_feishu_transport(config: LoopConfig) -> tuple[str, str]:
    """Resolve (lark_cli_path, recipient_user_id) from config, env, or optional local notify state."""
    cli = (config.feishu_cli or os.environ.get("FEISHU_CLI", "")).strip()
    recipient = (config.feishu_recipient or os.environ.get("FEISHU_USER_ID", "")).strip()

    if (not cli or not recipient) and _OPTIONAL_MACOS_NOTIFY_STATE.is_file():
        try:
            data = json.loads(_OPTIONAL_MACOS_NOTIFY_STATE.read_text(encoding="utf-8"))
            if not cli and isinstance(data.get("cli"), str):
                cli = data["cli"].strip()
            if not recipient and isinstance(data.get("recipient"), str):
                recipient = data["recipient"].strip()
        except Exception:
            pass

    if not cli:
        cli = shutil.which("lark-cli") or str(Path.home() / ".local" / "bin" / "lark-cli")
    return cli, recipient


def format_mr_notification(state: MrRunState, workbench_url: str = "http://127.0.0.1:18890/") -> str:
    c = state.last_counts or {}
    p0, p1, p2 = c.get("P0", 0), c.get("P1", 0), c.get("P2", 0)
    sha = state.current_sha[:8] if state.current_sha else "-"
    title = (state.title or f"MR !{state.mr_iid}").strip()
    if len(title) > 70:
        title = title[:67] + "..."

    if state.status == "PASSED":
        header = f"【MR 审查通过】!{state.mr_iid} {title}"
        deferred_count = len(state.deferred_issues or [])
        defer_note = f" · 已降级备案 {deferred_count} 项" if deferred_count else ""
        lines = [
            header,
            f"结果：0 P0 / 0 P1 / 0 P2（第 {state.current_round or 1} 轮通过{defer_note}）",
        ]
    else:
        status_label = {
            "BLOCKED": "需人工介入",
            "MAX_ROUNDS": "达轮次上限",
            "FAILED": "执行异常",
        }.get(state.status, state.status)
        header = f"【MR 审查结束 · {status_label}】!{state.mr_iid} {title}"
        lines = [
            header,
            f"进度：R{state.current_round}/{state.max_rounds} · 剩余 P0:{p0} P1:{p1} P2:{p2}",
        ]
        if state.stop_reason:
            reason = state.stop_reason.replace("\n", " ").strip()
            if len(reason) > 160:
                reason = reason[:157] + "..."
            lines.append(f"说明：{reason}")

    if state.deferred_issues:
        brief = []
        for idx, item in enumerate(state.deferred_issues[:3], 1):
            t = str(item.get("title") or "").strip()[:32]
            brief.append(f"{idx}) {t}")
        more = f" 等共 {len(state.deferred_issues)} 项" if len(state.deferred_issues) > 3 else ""
        lines.append(f"备案边缘项（可在工作台退回必修）：{'；'.join(brief)}{more}")

    branch_part = f" · {state.source_branch}" if state.source_branch else ""
    lines.append(f"版本：{sha}{branch_part}")
    if state.web_url:
        lines.append(f"MR：{state.web_url}")
    if workbench_url:
        lines.append(f"工作台：{workbench_url}")
    lines.append(f"时间：{utc_now_iso()}")
    return "\n".join(lines)


def send_feishu_text(
    config: LoopConfig,
    message: str,
    *,
    dedup_key: str = "",
    force: bool = False,
) -> dict[str, Any]:
    if not config.feishu_notify_enabled and not force:
        return {"ok": False, "status": "disabled"}

    cli, recipient = resolve_feishu_transport(config)
    if not recipient:
        return {"ok": False, "status": "failed", "error": "未配置飞书接收人（feishu_recipient 或 FEISHU_USER_ID）"}
    if not Path(cli).is_file():
        return {"ok": False, "status": "failed", "error": f"未找到飞书 CLI: {cli}"}

    raw_key = dedup_key or f"{utc_now_iso()}|{message}"
    idem_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:36]
    cmd = [
        cli,
        "im",
        "+messages-send",
        "--as",
        "bot",
        "--user-id",
        recipient,
        "--text",
        message,
        "--idempotency-key",
        f"mrloop-{idem_hash}",
        "--format",
        "json",
    ]
    env = {
        **os.environ,
        "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
        "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
    }
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "failed", "error": "飞书通知发送超时"}
    except OSError as exc:
        return {"ok": False, "status": "failed", "error": f"调用飞书 CLI 失败: {exc}"}

    raw_out = proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout)
    try:
        resp = json.loads(raw_out)
    except ValueError:
        return {"ok": False, "status": "failed", "error": f"飞书返回无法解析: {raw_out.strip()[:160]}"}

    if proc.returncode != 0 or resp.get("ok") is not True:
        code = (resp.get("error") or {}).get("code")
        return {"ok": False, "status": "failed", "error": f"飞书发送失败{f' ({code})' if code else ''}"}

    msg_id = (resp.get("data") or {}).get("message_id") or ""
    return {"ok": True, "status": "sent", "message_id": msg_id}


def notify_mr_finished(config: LoopConfig, state: MrRunState) -> dict[str, Any]:
    if not config.feishu_notify_enabled:
        return {"ok": False, "status": "disabled"}
    if state.status not in NOTIFY_STATUSES:
        return {"ok": False, "status": "skipped"}
    text = format_mr_notification(state, workbench_url=config.feishu_workbench_url)
    dedup = f"mr-{state.mr_iid}|{state.status}|R{state.current_round}|{state.current_sha}|{state.updated_at}"
    return send_feishu_text(config, text, dedup_key=dedup)
