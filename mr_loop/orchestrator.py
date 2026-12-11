from __future__ import annotations

import json
import os
import signal
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .arbiter import (
    ArbiterOutcome,
    DiffStats,
    plan_review_strategy,
    run_arbiter_triage,
    should_run_supplementary_full_audit,
)
from .config import LoopConfig
from .feishu import NOTIFY_STATUSES, notify_mr_finished
from .local_fixer import LocalBlockedError, LocalFixError, resolve_local_worktree, run_local_fixer
from .models import (
    MrMeta,
    MrRunState,
    ReviewResult,
    RoundRecord,
    atomic_write_json,
    utc_now_iso,
)
from .reviewer import ReviewerBlockedError, ReviewerError, create_review_client

EventCallback = Callable[[int, str, dict[str, Any]], None]
DrainQueuedCallback = Callable[[int], list[str]]


@dataclass
class MrTarget:
    iid: int
    explicit_worktree: str | None = None
    initial_session_id: str | None = None


@dataclass
class BatchState:
    batch_id: str
    mr_iids: list[int]
    pid: int
    status: str = "RUNNING"  # RUNNING | COMPLETED | STOPPED
    started_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    log_path: str = ""
    fixer: str = "agy"
    max_rounds: int = 5
    max_workers: int = 3

    def save(self, batches_dir: Path) -> Path:
        self.updated_at = utc_now_iso()
        path = batches_dir / f"{self.batch_id}.json"
        atomic_write_json(path, asdict(self))
        return path

    @classmethod
    def load(cls, path: Path) -> "BatchState":
        return cls(**json.loads(path.read_text(encoding="utf-8")))


def render_round_report_md(
    meta: MrMeta,
    round_num: int,
    head_sha: str,
    base_sha: str,
    d1_review_dir: str,
    result: ReviewResult,
    fail_on: list[str],
    title_label: str = "独立 Review",
) -> str:
    counts = result.severity_counts()
    lines = [
        f"# MR !{meta.iid} 第 {round_num} 轮{title_label}报告",
        "",
        f"- **MR**: !{meta.iid} — {meta.title}",
        f"- **链接**: {meta.web_url}",
        f"- **分支**: `{meta.source_branch}` -> `{meta.target_branch}`",
        f"- **审查提交**: `{head_sha}`（基线 `{base_sha[:10]}`）",
        f"- **审查目录**: `{d1_review_dir}`",
        f"- **结论**: `{result.verdict}`（阻断级别: `{', '.join(fail_on)}`）",
        f"- **统计**: P0={counts['P0']} / P1={counts['P1']} / P2={counts['P2']} / P3={counts['P3']}",
        f"- **时间**: {utc_now_iso()}",
        "",
        "## 审查摘要",
        result.summary or "(无)",
        "",
    ]
    if result.blocked_reason:
        lines.extend(["## 阻塞原因", result.blocked_reason, ""])
    if result.checks_run:
        lines.append("## 已执行检查")
        for chk in result.checks_run:
            lines.append(f"- {chk}")
        lines.append("")
    if result.issues:
        lines.append("## 发现问题列表")
        for issue in result.issues:
            loc = f"`{issue.file}:{issue.line}`" if issue.line > 0 else f"`{issue.file}`"
            flag = " · ⚠️需人工拍板" if issue.needs_human_decision else ""
            lines.append(f"### [{issue.severity}] {issue.id}: {issue.title}{flag}")
            lines.append(f"- **位置**: {loc}")
            lines.append(f"- **详情**: {issue.detail}")
            lines.append(f"- **建议**: {issue.suggestion}")
            lines.append("")
    else:
        lines.append("## 发现问题列表")
        lines.append("未发现问题。")
        lines.append("")
    return "\n".join(lines)


def write_mr_summary_md(state: MrRunState, runs_dir: Path) -> Path:
    mr_dir = runs_dir / f"mr-{state.mr_iid}"
    mr_dir.mkdir(parents=True, exist_ok=True)
    summary_path = mr_dir / "summary.md"

    lines = [
        f"# MR !{state.mr_iid} 自动 Review-Fix 闭环汇总",
        "",
        f"- **标题**: {state.title}",
        f"- **链接**: {state.web_url}",
        f"- **分支**: `{state.source_branch}` -> `{state.target_branch}`",
        f"- **状态**: `{state.status}`（阶段: `{state.phase}`）",
        f"- **当前 SHA**: `{state.current_sha}`",
        f"- **本地 Worktree**: `{state.local_worktree}`",
        f"- **审查目录**: `{state.d1_review_dir}`",
        f"- **Fixer 工具 / 会话 ID**: `{state.fixer_tool}` / `{state.fixer_session_id or '-'}`",
        f"- **更新时间**: {state.updated_at}",
    ]
    if state.stop_reason:
        lines.append(f"- **结束/暂停说明**: {state.stop_reason}")

    lines.extend(
        [
            "",
            "## 各轮记录",
            "",
            "| 轮次 | 审查 SHA | 结论 | P0/P1/P2/P3 | 修复后 SHA | 结果 | 说明 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for rec in state.rounds:
        c = rec.severity_counts or {}
        cnt = f"{c.get('P0', 0)}/{c.get('P1', 0)}/{c.get('P2', 0)}/{c.get('P3', 0)}"
        sha_before = rec.head_sha_before[:10] if rec.head_sha_before else "-"
        sha_after = rec.head_sha_after[:10] if rec.head_sha_after else "-"
        note = (rec.note or rec.review_summary or "").replace("\n", " ")[:80]
        lines.append(
            f"| R{rec.round_num} | `{sha_before}` | `{rec.review_verdict or '-'}` | {cnt} | `{sha_after}` | `{rec.outcome or '-'}` | {note} |"
        )
    if state.deferred_issues:
        lines.extend(["", "## 裁决降级备案项（非阻断，可在工作台退回必修）", ""])
        for idx, item in enumerate(state.deferred_issues, 1):
            loc = f"`{item.get('file', '')}:{item.get('line', 0)}`" if item.get("line") else f"`{item.get('file', '')}`"
            lines.append(
                f"{idx}. **[{item.get('severity', 'P2')}] {item.get('title', '')}** — {loc} "
                f"（R{item.get('round_num', '-')}, `{item.get('category', '')}`：{item.get('reason', '')}）"
            )
    lines.append("")
    summary_path.write_text("\n".join(lines), encoding="utf-8")
    return summary_path


def _stop_sentinel_path(runs_dir: Path, mr_iid: int) -> Path:
    return runs_dir / f"mr-{mr_iid}" / "STOP"


def _is_stop_requested(runs_dir: Path, mr_iid: int) -> bool:
    return _stop_sentinel_path(runs_dir, mr_iid).exists()


def _clear_stop_sentinel(runs_dir: Path, mr_iid: int) -> None:
    p = _stop_sentinel_path(runs_dir, mr_iid)
    if p.exists():
        p.unlink()


def run_mr_loop(
    config: LoopConfig,
    target: MrTarget,
    *,
    resume_existing: bool = False,
    dry_run: bool = False,
    log_lock: threading.Lock | None = None,
    user_message: str | None = None,
    add_rounds: int = 0,
    on_event: EventCallback | None = None,
    drain_queued_messages: DrainQueuedCallback | None = None,
) -> MrRunState:
    """Execute the automated d1-review <-> local-fix loop for a single MR."""
    runs_dir = config.runs_path
    mr_dir = runs_dir / f"mr-{target.iid}"
    mr_dir.mkdir(parents=True, exist_ok=True)
    orch_log_path = mr_dir / "orchestrator.log"
    _clear_stop_sentinel(runs_dir, target.iid)

    def notify(event_type: str, payload: dict[str, Any]) -> None:
        if on_event:
            try:
                on_event(target.iid, event_type, payload)
            except Exception:
                pass

    def emit(msg: str) -> None:
        line = f"[{utc_now_iso()}] [MR !{target.iid}] {msg}"
        with open(orch_log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        notify("log", {"mr_iid": target.iid, "line": line})
        if log_lock:
            with log_lock:
                print(line, flush=True)
        else:
            print(line, flush=True)

    def save_and_notify(st: MrRunState) -> None:
        st.save(runs_dir)
        notify("state", st.to_dict())

    def finish_run(st: MrRunState, *, allow_feishu: bool = True) -> MrRunState:
        if allow_feishu and not dry_run and st.status in NOTIFY_STATUSES:
            res = notify_mr_finished(config, st)
            if res.get("status") == "sent":
                emit(f"已发送飞书通知 (message_id={res.get('message_id', '-')})")
            elif res.get("status") == "failed":
                emit(f"飞书通知发送失败: {res.get('error', 'unknown')}")
        return st

    reviewer = create_review_client(config)
    reviewer_tag = config.reviewer_label
    existing = MrRunState.load(runs_dir, target.iid)
    prev_status_before_run = existing.status if existing else ""

    if existing and (resume_existing or user_message is not None):
        state = existing
        state.status = "RUNNING"
        state.phase = "INIT"
        state.stop_reason = ""
        state.fixer_tool = config.fixer
        if target.initial_session_id:
            state.fixer_session_id = target.initial_session_id
        if target.explicit_worktree:
            state.local_worktree = target.explicit_worktree
        start_round = len(state.rounds) + 1
        budget = max(config.max_rounds, start_round + max(add_rounds, 0) - (1 if add_rounds > 0 else 0))
        if add_rounds > 0:
            budget = max(budget, len(state.rounds) + add_rounds)
        end_round = max(budget, start_round)
        state.max_rounds = end_round
    else:
        state = MrRunState(
            mr_iid=target.iid,
            fixer_tool=config.fixer,
            fixer_session_id=target.initial_session_id or "",
            local_worktree=target.explicit_worktree or "",
            status="RUNNING",
            phase="INIT",
            max_rounds=config.max_rounds,
        )
        start_round = 1
        end_round = config.max_rounds

    state.reset_nodes_for_round(keep_init_done=False)
    if user_message and user_message.strip():
        state.append_timeline(
            role="user",
            kind="user_message",
            title="你发来指令",
            body=user_message.strip(),
            round_num=state.current_round,
        )
    save_and_notify(state)

    def _consume_queued() -> list[str]:
        msgs: list[str] = []
        if drain_queued_messages:
            msgs.extend(drain_queued_messages(target.iid))
        if state.queued_messages:
            msgs.extend(state.queued_messages)
            state.queued_messages = []
        return [m.strip() for m in msgs if m and m.strip()]

    try:
        # Node 1: FETCH_META
        state.set_node("FETCH_META", "running", "拉取 GitLab MR 元数据")
        save_and_notify(state)
        emit("获取 GitLab MR 元数据...")
        meta = reviewer.fetch_mr_meta(target.iid)
        state.title = meta.title
        state.source_branch = meta.source_branch
        state.target_branch = meta.target_branch
        state.web_url = meta.web_url
        state.author = meta.author
        state.description = meta.description
        state.current_sha = meta.head_sha
        state.set_node("FETCH_META", "done", f"{meta.source_branch} @ {meta.head_sha[:8]}")
        save_and_notify(state)

        if meta.state and meta.state != "opened":
            state.status = "BLOCKED"
            state.phase = "DONE"
            state.stop_reason = f"MR 当前状态为 `{meta.state}`（非 opened），已停止"
            state.set_node("FETCH_META", "blocked", state.stop_reason)
            state.append_timeline(role="system", kind="blocked", title="任务暂停", body=state.stop_reason)
            save_and_notify(state)
            write_mr_summary_md(state, runs_dir)
            emit(state.stop_reason)
            return finish_run(state)

        # Node 2: PREPARE_LOCAL
        state.set_node("PREPARE_LOCAL", "running", f"检查分支 {meta.source_branch}")
        save_and_notify(state)
        emit(f"定位并校验本地工作区（分支 `{meta.source_branch}`）...")
        worktree = resolve_local_worktree(
            config,
            meta,
            explicit_worktree=target.explicit_worktree or (state.local_worktree or None),
            expected_sha=meta.head_sha or None,
        )
        state.local_worktree = str(worktree)
        state.set_node("PREPARE_LOCAL", "done", str(worktree))
        save_and_notify(state)
        emit(f"本地工作区就绪: {worktree} @ {meta.head_sha[:10]}")

        expected_sha: str | None = meta.head_sha or None

        # Optional pre-step: user sent a direct message/instruction from the bottom chat box
        if user_message and user_message.strip() and not dry_run:
            # Auto-attach latest unfixed review findings (e.g. after MAX_ROUNDS / BLOCKED / STOPPED)
            # so typing "继续" feeds the unresolved P0-P2 list straight into the local fixer!
            pending_review: ReviewResult | None = None
            if state.rounds:
                last_rec = state.rounds[-1]
                if not last_rec.head_sha_after and last_rec.review_result_path:
                    rp = Path(last_rec.review_result_path)
                    if rp.is_file():
                        try:
                            cand = ReviewResult.from_dict(json.loads(rp.read_text(encoding="utf-8")))
                            if cand.blocking_issues(config.fail_on):
                                pending_review = cand
                        except Exception:
                            pending_review = None

            state.phase = "FIXING"
            state.set_node("LOCAL_FIX", "running", f"本机 {config.fixer} 处理用户指令")
            save_and_notify(state)
            emit(
                f"将用户指令发送给本机 {config.fixer} ({state.fixer_session_id[:10] or '新建会话'})"
                + (f"（已自动附带上轮未修的 {len(pending_review.blocking_issues(config.fail_on))} 个阻断问题）" if pending_review else "")
                + "..."
            )
            direct_dir = mr_dir / f"direct-{len(state.timeline)}"
            direct_dir.mkdir(parents=True, exist_ok=True)
            fix_outcome, fix_prompt = run_local_fixer(
                config,
                meta,
                max(state.current_round, 1),
                worktree,
                meta.head_sha,
                pending_review,
                session_id=state.fixer_session_id or None,
                direct_user_message=user_message.strip(),
            )
            (direct_dir / "fix_prompt.md").write_text(fix_prompt, encoding="utf-8")
            (direct_dir / "fix_raw.log").write_text(fix_outcome.raw_log, encoding="utf-8")
            if fix_outcome.session_id:
                state.fixer_session_id = fix_outcome.session_id

            state.append_timeline(
                role="fixer",
                kind="fix",
                title=f"本机 {config.fixer} 回复",
                body=fix_outcome.summary or "(无文本摘要)",
                round_num=state.current_round,
                sha=fix_outcome.head_sha_before,
                sha_after=fix_outcome.head_sha_after if fix_outcome.made_commit else "",
                duration_seconds=round(fix_outcome.duration_seconds, 1),
                log_ref={"path": str(direct_dir / "fix_raw.log"), "kind": "fix"},
            )
            state.set_node("LOCAL_FIX", "done", f"{fix_outcome.head_sha_after[:8]}")

            if not fix_outcome.made_commit:
                # Pure Q&A or no code change: stop cleanly without forcing a review
                state.status = prev_status_before_run if prev_status_before_run in ("PASSED", "BLOCKED", "STOPPED") else "STOPPED"
                state.phase = "DONE"
                state.stop_reason = "本机对话已回复（未产生新提交，未触发新的独立审查）"
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state, allow_feishu=False)

            state.current_sha = fix_outcome.head_sha_after
            expected_sha = fix_outcome.head_sha_after
            save_and_notify(state)
            emit(
                f"用户指令已产生新提交并推送 {fix_outcome.head_sha_after[:10]}，"
                f"自动进入全新 {reviewer_tag} 审查闭环"
            )

        prev_fingerprint: list[str] = (
            state.rounds[-1].blocking_fingerprint if state.rounds else []
        )
        prev_reviewed_sha: str = state.rounds[-1].head_sha_before if state.rounds else ""
        prev_blocking_issues = []
        if state.rounds and state.rounds[-1].review_result_path:
            prev_path = Path(state.rounds[-1].review_result_path)
            if prev_path.is_file():
                try:
                    prev_res_obj = ReviewResult.from_dict(json.loads(prev_path.read_text(encoding="utf-8")))
                    prev_blocking_issues = prev_res_obj.blocking_issues(config.fail_on)
                except Exception:
                    prev_blocking_issues = []

        # Backfill last_full_high_sha from timeline for older saved states
        if not state.last_full_high_sha and state.timeline:
            for ev in reversed(state.timeline):
                if ev.get("kind") == "review" and "最终全量终审" in str(ev.get("title") or "") and ev.get("sha"):
                    state.last_full_high_sha = str(ev["sha"])
                    break

        for round_num in range(start_round, end_round + 1):
            if _is_stop_requested(runs_dir, target.iid):
                state.status = "STOPPED"
                state.phase = "DONE"
                state.stop_reason = "收到用户停止信号"
                state.append_timeline(role="system", kind="blocked", title="已手动停止", body=state.stop_reason, round_num=round_num)
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state)

            state.current_round = round_num
            state.phase = "SYNCING"
            state.reset_nodes_for_round(keep_init_done=True)
            state.set_node("D1_SYNC", "running", f"同步 R{round_num} 审查区")
            save_and_notify(state)

            round_dir = mr_dir / f"round-{round_num}"
            round_dir.mkdir(parents=True, exist_ok=True)

            emit(f"R{round_num}/{end_round}: 同步隔离 review 工作区...")
            sync = reviewer.sync_review_worktree(meta, expected_sha=expected_sha)
            state.d1_review_dir = sync.review_dir
            state.current_sha = sync.head_sha
            src_tag = "复用MR目录" if sync.from_mr_description else "隔离目录"
            state.set_node("D1_SYNC", "done", f"{sync.head_sha[:8]} ({src_tag})")
            save_and_notify(state)
            emit(
                f"R{round_num}: 审查区已同步 {sync.repo_dir} ({src_tag}) @ {sync.head_sha[:10]} "
                f"(base {sync.base_sha[:10]})"
            )

            if dry_run:
                state.status = "PASSED"
                state.phase = "DONE"
                state.stop_reason = (
                    f"[dry-run] 预检通过：开发目录 `{worktree}` 与审查目录 `{sync.repo_dir}` "
                    f"均对齐至 `{sync.head_sha[:10]}`（未调用模型）"
                )
                state.set_node("D1_REVIEW", "done", "dry-run 跳过")
                state.set_node("JUDGE", "done", "dry-run 跳过")
                state.set_node("LOCAL_FIX", "done", "dry-run 跳过")
                state.append_timeline(
                    role="system",
                    kind="passed",
                    title="预检通过（dry-run）",
                    body=state.stop_reason,
                    round_num=round_num,
                    sha=sync.head_sha,
                )
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state)

            rec = RoundRecord(
                round_num=round_num,
                started_at=utc_now_iso(),
                head_sha_before=sync.head_sha,
                base_sha=sync.base_sha,
                d1_review_dir=sync.review_dir,
                fixer_tool=config.fixer,
            )

            codex_live_path = mr_dir / "codex-live.log"

            def _stream_codex_line(line: str) -> None:
                with open(codex_live_path, "a", encoding="utf-8") as cf:
                    cf.write(line + "\n")
                notify("codex_log", {"mr_iid": target.iid, "line": line})

            # Reuse already-completed unfixed review on the exact same SHA when resuming from STOPPED/MAX_ROUNDS
            reused_review: ReviewResult | None = None
            if round_num == start_round and state.rounds:
                last_rec = state.rounds[-1]
                if (
                    not last_rec.head_sha_after
                    and last_rec.head_sha_before == sync.head_sha
                    and last_rec.outcome in ("STOPPED", "MAX_ROUNDS")
                    and last_rec.review_result_path
                ):
                    rp = Path(last_rec.review_result_path)
                    if rp.is_file():
                        try:
                            cand = ReviewResult.from_dict(json.loads(rp.read_text(encoding="utf-8")))
                            if cand.verdict == "FAIL" and cand.blocking_issues(config.fail_on):
                                reused_review = cand
                        except Exception:
                            reused_review = None

            if reused_review is not None:
                plan = plan_review_strategy(
                    config,
                    worktree=worktree,
                    base_sha=sync.base_sha,
                    head_sha=sync.head_sha,
                    prev_reviewed_sha="",
                    round_num=round_num,
                )
                rec.review_tier = "REUSED_PRIOR_REVIEW"
                review_result = reused_review
                prev_fingerprint = []  # Avoid false oscillation against the exact review we just resumed
                review_json_path = round_dir / "review_result.json"
                atomic_write_json(review_json_path, asdict(review_result))
                counts = review_result.severity_counts()
                blocking = review_result.blocking_issues(config.fail_on)
                fingerprint = review_result.fingerprint(config.fail_on)
                rec.review_verdict = review_result.verdict
                rec.review_summary = review_result.summary
                rec.severity_counts = counts
                rec.blocking_fingerprint = fingerprint
                rec.review_result_path = str(review_json_path)
                state.last_verdict = review_result.verdict
                state.last_counts = counts
                state.set_node(
                    "D1_REVIEW",
                    "done",
                    f"复用上轮结果 (P0:{counts['P0']} P1:{counts['P1']} P2:{counts['P2']})",
                )
                emit(
                    f"R{round_num}: 提交 {sync.head_sha[:10]} 已在上轮完成审查且尚未修复，"
                    f"跳过重复审查，直接交裁决 AI 分诊 ({len(blocking)} 项)..."
                )
            else:
                # Node 4: D1_REVIEW (tiered fresh ephemeral Codex session via strategy planner)
                plan = plan_review_strategy(
                    config,
                    worktree=worktree,
                    base_sha=sync.base_sha,
                    head_sha=sync.head_sha,
                    prev_reviewed_sha=prev_reviewed_sha,
                    round_num=round_num,
                )
                rec.review_tier = plan.tier
                state.phase = "REVIEWING"
                state.set_node("D1_REVIEW", "running", f"{reviewer_tag} {plan.label} ({plan.effort}) {sync.head_sha[:8]}")
                save_and_notify(state)
                emit(
                    f"R{round_num}: 策略路由={plan.tier}（{plan.reason}）→ "
                    f"启动全新独立 {reviewer_tag} 会话（{plan.label}，effort={plan.effort}）审查 {sync.head_sha[:10]}..."
                )

                header_line = (
                    f"=== [R{round_num}] {reviewer_tag} 独立{plan.label} {sync.head_sha[:10]} "
                    f"(tier={plan.tier}, effort={plan.effort}, {sync.repo_dir}) ==="
                )
                with open(codex_live_path, "a", encoding="utf-8") as cf:
                    cf.write("\n" + header_line + "\n")
                notify("codex_log", {"mr_iid": target.iid, "line": header_line})

                review_result, review_raw_log, _remote_json = reviewer.run_cx_review(
                    meta,
                    round_num,
                    sync,
                    prev_reviewed_sha=prev_reviewed_sha if plan.review_kind == "incremental" else "",
                    prev_issues=prev_blocking_issues if plan.review_kind == "incremental" else None,
                    review_kind=plan.review_kind,
                    effort_override=plan.effort,
                    deferred_issues=state.deferred_issues or None,
                    on_output_line=_stream_codex_line,
                )

                if plan.tier == "L3_FULL_HIGH" and review_result.verdict != "BLOCKED":
                    state.last_full_high_sha = sync.head_sha

                review_json_path = round_dir / "review_result.json"
                review_raw_path = round_dir / "review_raw.log"
                review_md_path = round_dir / "review_report.md"
                atomic_write_json(review_json_path, asdict(review_result))
                review_raw_path.write_text(review_raw_log, encoding="utf-8")
                report_md = render_round_report_md(
                    meta,
                    round_num,
                    sync.head_sha,
                    sync.base_sha,
                    sync.review_dir,
                    review_result,
                    config.fail_on,
                    title_label=plan.label,
                )
                review_md_path.write_text(report_md, encoding="utf-8")
                reviewer.write_review_markdown(f"{sync.artifacts_dir}/round-{round_num}-review.md", report_md)

                counts = review_result.severity_counts()
                blocking = review_result.blocking_issues(config.fail_on)
                fingerprint = review_result.fingerprint(config.fail_on)

                rec.review_verdict = review_result.verdict
                rec.review_summary = review_result.summary
                rec.severity_counts = counts
                rec.blocking_fingerprint = fingerprint
                rec.review_result_path = str(review_json_path)
                rec.review_report_path = str(review_md_path)

                state.last_verdict = review_result.verdict
                state.last_counts = counts
                state.set_node(
                    "D1_REVIEW",
                    "done",
                    f"{review_result.verdict} (P0:{counts['P0']} P1:{counts['P1']} P2:{counts['P2']})",
                )
                state.append_timeline(
                    role="cx",
                    kind="review",
                    title=f"{reviewer_tag} · R{round_num} {plan.label} ({plan.effort})",
                    body=review_result.summary,
                    round_num=round_num,
                    sha=sync.head_sha,
                    verdict=review_result.verdict,
                    counts=counts,
                    issues=[asdict(i) for i in review_result.issues],
                    checks_run=review_result.checks_run,
                    log_ref={"round": round_num, "kind": "review"},
                )
                emit(
                    f"R{round_num}: Review 结论={review_result.verdict} "
                    f"(P0={counts['P0']} P1={counts['P1']} P2={counts['P2']} P3={counts['P3']})"
                )

            # Node 5: JUDGE (Independent Arbiter AI with hard P0/P1 guardrails + supplementary full audit router)
            state.set_node("JUDGE", "running", "裁决 AI 分诊 P0/P1/P2 与收敛门禁")
            save_and_notify(state)

            def _apply_arbiter(
                cur_review: ReviewResult,
                cur_stats: DiffStats,
                file_prefix: str = "",
            ) -> tuple[ReviewResult, list[Any], list[Any], list[str], dict[str, int]]:
                raw_blocking = cur_review.blocking_issues(config.fail_on)
                if cur_review.verdict == "BLOCKED" or not raw_blocking:
                    return (
                        cur_review,
                        raw_blocking,
                        [],
                        cur_review.fingerprint(config.fail_on),
                        cur_review.severity_counts(),
                    )

                arb = run_arbiter_triage(
                    config,
                    meta,
                    round_num,
                    sync.head_sha,
                    cur_review,
                    rounds=state.rounds,
                    prior_deferred=state.deferred_issues,
                    diff_stats=cur_stats,
                    sandbox_cwd=round_dir,
                )

                if arb.used_llm:
                    arb_json_path = round_dir / f"{file_prefix}arbiter_result.json"
                    arb_log_path = round_dir / f"{file_prefix}arbiter_raw.log"
                    atomic_write_json(
                        arb_json_path,
                        {
                            "tool": arb.tool,
                            "summary": arb.summary,
                            "duration_seconds": arb.duration_seconds,
                            "warning": arb.warning,
                            "decisions": [asdict(d) for d in arb.decisions],
                            "deferred_issues": arb.deferred_issues,
                        },
                    )
                    arb_log_path.write_text(arb.raw_log or "", encoding="utf-8")

                # Persist newly deferred items (dedup by file + title)
                existing_keys = {(str(d.get("file", "")), str(d.get("title", ""))) for d in state.deferred_issues}
                for d_item in arb.deferred_issues:
                    k = (str(d_item.get("file", "")), str(d_item.get("title", "")))
                    if k not in existing_keys:
                        state.deferred_issues.append(d_item)
                        existing_keys.add(k)

                if arb.used_llm or arb.deferred_issues or arb.escalate_issues:
                    issue_by_id = {i.id: i for i in cur_review.issues}
                    tl_items = []
                    for dec in arb.decisions:
                        src_i = issue_by_id.get(dec.id)
                        tl_items.append(
                            {
                                "id": dec.id,
                                "severity": src_i.severity if src_i else "P2",
                                "file": src_i.file if src_i else "",
                                "line": src_i.line if src_i else 0,
                                "title": src_i.title if src_i else dec.id,
                                "detail": dec.reason
                                + (f"（护栏：{dec.overridden_by_guardrail}）" if dec.overridden_by_guardrail else ""),
                                "suggestion": f"裁决：{dec.action} ({dec.category}, confidence={dec.confidence})",
                                "arbiter_action": dec.action,
                                "arbiter_category": dec.category,
                                "arbiter_confidence": dec.confidence,
                                "needs_human_decision": dec.action == "ESCALATE",
                            }
                        )
                    state.append_timeline(
                        role="arbiter",
                        kind="arbiter",
                        title=f"裁决 AI ({arb.tool}) · R{round_num}" + (" 终审分诊" if file_prefix else " 分诊"),
                        body=arb.summary + (f"\n⚠️ {arb.warning}" if arb.warning else ""),
                        round_num=round_num,
                        sha=sync.head_sha,
                        verdict="PASS" if (not arb.fix_issues and not arb.escalate_issues) else ("BLOCKED" if arb.escalate_issues else "FAIL"),
                        issues=tl_items,
                        duration_seconds=arb.duration_seconds if arb.used_llm else None,
                        log_ref={"round": round_num, "kind": f"{file_prefix}arbiter"} if arb.used_llm else {},
                    )
                    emit(
                        f"R{round_num}: 裁决 AI ({arb.tool}) → 必修 {len(arb.fix_issues)} 项"
                        f" / 降级备案 {len(arb.deferred_issues)} 项 / 交人拍板 {len(arb.escalate_issues)} 项"
                        f"（{arb.summary}）"
                    )

                allowed_fail = {s.upper() for s in config.fail_on}
                non_blocking_rest = [i for i in cur_review.issues if i.severity.upper() not in allowed_fail]
                effective_issues = list(arb.fix_issues) + list(arb.escalate_issues) + non_blocking_rest
                effective_verdict = (
                    "PASS" if (not arb.fix_issues and not arb.escalate_issues) else "FAIL"
                )
                eff_review = ReviewResult(
                    verdict=effective_verdict,
                    reviewed_sha=cur_review.reviewed_sha,
                    summary=cur_review.summary,
                    issues=effective_issues,
                    checks_run=cur_review.checks_run,
                    blocked_reason=cur_review.blocked_reason,
                )
                if arb.deferred_issues:
                    eff_path = round_dir / f"{file_prefix}effective_review_result.json"
                    atomic_write_json(eff_path, asdict(eff_review))
                    rec.review_result_path = str(eff_path)

                eff_counts = eff_review.severity_counts()
                eff_fp = eff_review.fingerprint(config.fail_on)
                rec.review_verdict = eff_review.verdict
                rec.severity_counts = eff_counts
                rec.blocking_fingerprint = eff_fp
                state.last_verdict = eff_review.verdict
                state.last_counts = eff_counts
                return eff_review, arb.fix_issues, arb.escalate_issues, eff_fp, eff_counts

            review_result, blocking, escalate_issues, fingerprint, counts = _apply_arbiter(
                review_result, plan.diff_stats
            )
            queued_notes = _consume_queued()

            # Supplementary Full Audit Gate (only when needed & capped by max_extra_full_audits):
            final_audit_ran = False
            if review_result.verdict == "PASS" and not blocking and not escalate_issues and not queued_notes:
                need_full, full_reason = should_run_supplementary_full_audit(
                    config,
                    worktree=worktree,
                    head_sha=sync.head_sha,
                    current_plan=plan,
                    last_full_high_sha=state.last_full_high_sha,
                    extra_full_audits_used=state.extra_full_audits_used,
                )
                emit(
                    f"R{round_num}: 终审门禁路由 → {'触发补充全量终审' if need_full else '直接收口'}（{full_reason}）"
                )
                if need_full:
                    if _is_stop_requested(runs_dir, target.iid):
                        rec.outcome = "STOPPED"
                        rec.finished_at = utc_now_iso()
                        rec.note = "收到用户停止信号，未进入补充全量终审"
                        state.rounds.append(rec)
                        state.status = "STOPPED"
                        state.phase = "DONE"
                        state.stop_reason = rec.note
                        state.set_node("JUDGE", "blocked", "已停止")
                        state.append_timeline(role="system", kind="blocked", title="已手动停止", body=rec.note, round_num=round_num)
                        save_and_notify(state)
                        write_mr_summary_md(state, runs_dir)
                        emit(state.stop_reason)
                        return finish_run(state)

                    final_audit_ran = True
                    final_effort = config.final_audit_effort or config.review_effort
                    rec.review_tier = "L3_FINAL_FULL"
                    state.phase = "REVIEWING"
                    state.set_node("D1_REVIEW", "running", f"{reviewer_tag} 终审全量复核 {sync.head_sha[:8]}")
                    state.set_node("JUDGE", "pending", "等待终审全量复核")
                    save_and_notify(state)
                    emit(
                        f"R{round_num}: 启动补充最终全量终审（base..HEAD，effort={final_effort}）"
                        f"复核 {sync.head_sha[:10]}..."
                    )

                    final_header = (
                        f"=== [R{round_num}-FINAL] {reviewer_tag} 最终全量终审 {sync.head_sha[:10]} "
                        f"(effort={final_effort}, {sync.repo_dir}) ==="
                    )
                    with open(codex_live_path, "a", encoding="utf-8") as cf:
                        cf.write("\n" + final_header + "\n")
                    notify("codex_log", {"mr_iid": target.iid, "line": final_header})

                    review_result, final_raw_log, _final_remote_json = reviewer.run_cx_review(
                        meta,
                        round_num,
                        sync,
                        review_kind="final_full",
                        effort_override=final_effort,
                        artifact_tag="final",
                        deferred_issues=state.deferred_issues or None,
                        on_output_line=_stream_codex_line,
                    )
                    if review_result.verdict != "BLOCKED":
                        state.extra_full_audits_used += 1
                        state.last_full_high_sha = sync.head_sha

                    final_json_path = round_dir / "final_review_result.json"
                    final_raw_path = round_dir / "final_review_raw.log"
                    final_md_path = round_dir / "final_review_report.md"
                    atomic_write_json(final_json_path, asdict(review_result))
                    final_raw_path.write_text(final_raw_log, encoding="utf-8")
                    final_report_md = render_round_report_md(
                        meta,
                        round_num,
                        sync.head_sha,
                        sync.base_sha,
                        sync.review_dir,
                        review_result,
                        config.fail_on,
                        title_label="最终全量终审",
                    )
                    final_md_path.write_text(final_report_md, encoding="utf-8")
                    reviewer.write_review_markdown(f"{sync.artifacts_dir}/round-{round_num}-final-review.md", final_report_md)

                    counts = review_result.severity_counts()
                    rec.review_verdict = review_result.verdict
                    rec.review_summary = review_result.summary
                    rec.severity_counts = counts
                    rec.blocking_fingerprint = review_result.fingerprint(config.fail_on)
                    rec.review_result_path = str(final_json_path)
                    rec.review_report_path = str(final_md_path)

                    state.last_verdict = review_result.verdict
                    state.last_counts = counts
                    state.set_node(
                        "D1_REVIEW",
                        "done",
                        f"终审 {review_result.verdict} (P0:{counts['P0']} P1:{counts['P1']} P2:{counts['P2']})",
                    )
                    state.append_timeline(
                        role="cx",
                        kind="review",
                        title=f"{reviewer_tag} · R{round_num} 最终全量终审 (effort={final_effort})",
                        body=review_result.summary,
                        round_num=round_num,
                        sha=sync.head_sha,
                        verdict=review_result.verdict,
                        counts=counts,
                        issues=[asdict(i) for i in review_result.issues],
                        checks_run=review_result.checks_run,
                        log_ref={"round": round_num, "kind": "final_review"},
                    )
                    emit(
                        f"R{round_num}: 最终全量终审结论={review_result.verdict} "
                        f"(P0={counts['P0']} P1={counts['P1']} P2={counts['P2']} P3={counts['P3']})"
                    )

                    state.set_node("JUDGE", "running", "裁决 AI 分诊终审结果与最新提交核验")
                    save_and_notify(state)
                    review_result, blocking, escalate_issues, fingerprint, counts = _apply_arbiter(
                        review_result, DiffStats(available=False), file_prefix="final_"
                    )
                    queued_notes.extend(_consume_queued())

            # Decision gate 1: PASS (only pass if no blocking/escalated issues, no queued user notes, AND GitLab HEAD still matches)
            if review_result.verdict == "PASS" and not blocking and not escalate_issues and not queued_notes:
                try:
                    latest_meta = reviewer.fetch_mr_meta(target.iid)
                except ReviewerError as exc:
                    raise ReviewerBlockedError(
                        f"审查通过后无法核验 GitLab 最新提交（已审 {sync.head_sha[:10]}）：{exc}"
                    ) from exc

                if latest_meta.head_sha and latest_meta.head_sha != sync.head_sha:
                    meta = latest_meta
                    state.title = meta.title or state.title
                    state.source_branch = meta.source_branch or state.source_branch
                    state.target_branch = meta.target_branch or state.target_branch
                    state.current_sha = meta.head_sha
                    expected_sha = meta.head_sha
                    prev_reviewed_sha = sync.head_sha
                    prev_blocking_issues = []
                    rec.outcome = "STALE_HEAD"
                    rec.finished_at = utc_now_iso()
                    rec.note = f"审查期间 MR 已更新至新提交 {meta.head_sha[:10]}（已审 {sync.head_sha[:10]}）"
                    state.rounds.append(rec)
                    state.append_timeline(
                        role="system",
                        kind="status",
                        title="检测到新提交，继续复审",
                        body=rec.note,
                        round_num=round_num,
                        sha=meta.head_sha,
                    )
                    if round_num >= end_round:
                        state.status = "BLOCKED"
                        state.phase = "DONE"
                        state.stop_reason = (
                            f"已审提交 {sync.head_sha[:10]} 通过，但 GitLab 最新提交已变更为 "
                            f"{meta.head_sha[:10]} 且已达轮次上限 ({end_round})，请续跑复审最新提交"
                        )
                        state.set_node("JUDGE", "blocked", "存在未审新提交")
                        save_and_notify(state)
                        write_mr_summary_md(state, runs_dir)
                        emit(state.stop_reason)
                        return finish_run(state)

                    worktree = resolve_local_worktree(
                        config,
                        meta,
                        explicit_worktree=str(worktree),
                        expected_sha=meta.head_sha,
                    )
                    state.local_worktree = str(worktree)
                    state.set_node("JUDGE", "done", f"新提交 {meta.head_sha[:8]}，继续复审")
                    save_and_notify(state)
                    write_mr_summary_md(state, runs_dir)
                    emit(f"R{round_num}: {rec.note}，自动进入下一轮复审")
                    continue

                rec.outcome = "PASSED"
                rec.finished_at = utc_now_iso()
                audit_tag = "最终全量终审通过" if final_audit_ran else "独立审查通过"
                defer_hint = f"（已降级备案 {len(state.deferred_issues)} 项）" if state.deferred_issues else ""
                rec.note = f"{audit_tag}（0 P0/P1/P2）{defer_hint}"
                state.rounds.append(rec)
                state.status = "PASSED"
                state.phase = "DONE"
                state.stop_reason = (
                    f"第 {round_num} 轮全新 {reviewer_tag} {audit_tag}（提交 {sync.head_sha[:10]}，0 P0/P1/P2）{defer_hint}"
                )
                state.set_node("JUDGE", "done", "通过")
                state.set_node("LOCAL_FIX", "done", "无需修复")
                state.append_timeline(
                    role="system",
                    kind="passed",
                    title="已绿灯通过",
                    body=state.stop_reason,
                    round_num=round_num,
                    sha=sync.head_sha,
                    counts=counts,
                )
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state)

            # Decision gate 2: BLOCKED or human/arbiter escalation needed
            if review_result.verdict == "BLOCKED":
                rec.outcome = "BLOCKED"
                rec.finished_at = utc_now_iso()
                rec.note = review_result.blocked_reason or "Reviewer 报告 BLOCKED"
                state.rounds.append(rec)
                state.status = "BLOCKED"
                state.phase = "DONE"
                state.stop_reason = f"第 {round_num} 轮审查受阻：{rec.note}"
                state.set_node("JUDGE", "blocked", rec.note)
                state.append_timeline(role="system", kind="blocked", title="需要你介入", body=state.stop_reason, round_num=round_num)
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state)

            human_issues = list(escalate_issues)
            if human_issues and not queued_notes:
                titles = "；".join(f"{i.id}:{i.title}" for i in human_issues)
                rec.outcome = "BLOCKED"
                rec.finished_at = utc_now_iso()
                rec.note = f"需要人工/产品口径拍板：{titles}"
                state.rounds.append(rec)
                state.status = "BLOCKED"
                state.phase = "DONE"
                state.stop_reason = rec.note
                state.set_node("JUDGE", "blocked", "待人工拍板")
                state.append_timeline(role="system", kind="blocked", title="待你拍板口径", body=rec.note, round_num=round_num)
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state)

            # Decision gate 3: Oscillation circuit breaker
            if prev_fingerprint and fingerprint and fingerprint == prev_fingerprint and not queued_notes:
                rec.outcome = "OSCILLATION"
                rec.finished_at = utc_now_iso()
                rec.note = "连续两轮出现完全相同的阻断问题，触发熔断暂停"
                state.rounds.append(rec)
                state.status = "BLOCKED"
                state.phase = "DONE"
                state.stop_reason = rec.note
                state.set_node("JUDGE", "blocked", "同错熔断")
                state.append_timeline(role="system", kind="blocked", title="同问题连卡 2 轮（熔断）", body=rec.note, round_num=round_num)
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state)
            prev_fingerprint = fingerprint

            # Decision gate 4: Max rounds reached
            if round_num >= end_round:
                rec.outcome = "MAX_ROUNDS"
                rec.finished_at = utc_now_iso()
                rec.note = f"已达最大轮次上限 ({end_round})，仍有 {len(blocking)} 个阻断问题"
                state.rounds.append(rec)
                state.status = "MAX_ROUNDS"
                state.phase = "DONE"
                state.stop_reason = rec.note
                state.set_node("JUDGE", "blocked", f"达上限 {end_round} 轮")
                state.append_timeline(role="system", kind="blocked", title="达到轮次上限", body=rec.note, round_num=round_num)
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state)

            if _is_stop_requested(runs_dir, target.iid):
                rec.outcome = "STOPPED"
                rec.finished_at = utc_now_iso()
                rec.note = "Review 完成后收到停止信号，未进入修复"
                state.rounds.append(rec)
                state.status = "STOPPED"
                state.phase = "DONE"
                state.stop_reason = rec.note
                state.set_node("JUDGE", "blocked", "已停止")
                state.append_timeline(role="system", kind="blocked", title="已手动停止", body=rec.note, round_num=round_num)
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state)

            state.set_node("JUDGE", "done", f"转本机修复 {len(blocking)} 项")

            # Node 6: LOCAL_FIX (reusing per-MR session)
            state.phase = "FIXING"
            sess_hint = (
                f"复用会话 {state.fixer_session_id[:8]}"
                if (state.fixer_session_id and config.reuse_fix_session)
                else "新建会话"
            )
            state.set_node("LOCAL_FIX", "running", f"{config.fixer} ({sess_hint})")
            save_and_notify(state)

            emit(
                f"R{round_num}: 调用本地 {config.fixer} ({sess_hint}) "
                f"修复 {len(blocking)} 个阻断问题"
                + (f"（附带 {len(queued_notes)} 条用户补充指令）" if queued_notes else "")
                + "..."
            )
            fix_outcome, fix_prompt = run_local_fixer(
                config,
                meta,
                round_num,
                worktree,
                sync.head_sha,
                review_result,
                session_id=state.fixer_session_id or None,
                human_notes=queued_notes or None,
            )

            (round_dir / "fix_prompt.md").write_text(fix_prompt, encoding="utf-8")
            (round_dir / "fix_raw.log").write_text(fix_outcome.raw_log, encoding="utf-8")
            atomic_write_json(
                round_dir / "fix_result.json",
                {
                    "fixer_tool": fix_outcome.fixer_tool,
                    "session_id": fix_outcome.session_id,
                    "head_sha_before": fix_outcome.head_sha_before,
                    "head_sha_after": fix_outcome.head_sha_after,
                    "made_commit": fix_outcome.made_commit,
                    "duration_seconds": fix_outcome.duration_seconds,
                    "summary": fix_outcome.summary,
                },
            )

            if fix_outcome.session_id:
                state.fixer_session_id = fix_outcome.session_id
            rec.fixer_session_id = state.fixer_session_id
            rec.head_sha_after = fix_outcome.head_sha_after
            rec.fix_summary = fix_outcome.summary[:1000]
            rec.finished_at = utc_now_iso()

            state.append_timeline(
                role="fixer",
                kind="fix",
                title=f"本机 {config.fixer} · R{round_num} 修复" + ("（复用会话）" if sess_hint.startswith("复用") else ""),
                body=fix_outcome.summary or "(无文本摘要)",
                round_num=round_num,
                sha=fix_outcome.head_sha_before,
                sha_after=fix_outcome.head_sha_after if fix_outcome.made_commit else "",
                duration_seconds=round(fix_outcome.duration_seconds, 1),
                log_ref={"round": round_num, "kind": "fix"},
            )

            if not fix_outcome.made_commit:
                rec.outcome = "BLOCKED"
                rec.note = "修复会话未产生新提交，已暂停等待人工查看"
                state.rounds.append(rec)
                state.status = "BLOCKED"
                state.phase = "DONE"
                state.stop_reason = rec.note
                state.set_node("LOCAL_FIX", "blocked", "未产生新提交")
                state.append_timeline(role="system", kind="blocked", title="修复未产生新提交", body=rec.note, round_num=round_num)
                save_and_notify(state)
                write_mr_summary_md(state, runs_dir)
                emit(state.stop_reason)
                return finish_run(state)

            rec.outcome = "FIXED"
            rec.note = f"已推送新提交 {fix_outcome.head_sha_after[:10]}"
            state.rounds.append(rec)
            state.current_sha = fix_outcome.head_sha_after
            expected_sha = fix_outcome.head_sha_after
            prev_reviewed_sha = sync.head_sha
            prev_blocking_issues = blocking
            state.set_node("LOCAL_FIX", "done", f"已推送 {fix_outcome.head_sha_after[:8]}")
            save_and_notify(state)
            write_mr_summary_md(state, runs_dir)
            emit(
                f"R{round_num}: 修复完成并推送 {fix_outcome.head_sha_after[:10]} "
                f"(session={state.fixer_session_id[:12] or '-'})，进入下一轮复审"
            )

    except (ReviewerBlockedError, LocalBlockedError) as exc:
        state.status = "BLOCKED"
        state.phase = "DONE"
        state.stop_reason = str(exc)
        for node in state.nodes:
            if node["status"] == "running":
                node["status"] = "blocked"
                node["detail"] = str(exc)[:80]
        state.append_timeline(role="system", kind="blocked", title="受阻暂停", body=str(exc), round_num=state.current_round)
        save_and_notify(state)
        write_mr_summary_md(state, runs_dir)
        emit(f"受阻暂停: {exc}")
        return finish_run(state)
    except (ReviewerError, LocalFixError, Exception) as exc:
        state.status = "FAILED"
        state.phase = "DONE"
        state.stop_reason = f"{type(exc).__name__}: {exc}"
        for node in state.nodes:
            if node["status"] == "running":
                node["status"] = "failed"
                node["detail"] = str(exc)[:80]
        state.append_timeline(role="system", kind="error", title="执行异常", body=state.stop_reason, round_num=state.current_round)
        save_and_notify(state)
        write_mr_summary_md(state, runs_dir)
        emit(f"执行异常: {state.stop_reason}")
        return finish_run(state)

    return state


def run_batch(
    config: LoopConfig,
    targets: list[MrTarget],
    *,
    batch_id: str,
    resume_existing: bool = False,
    dry_run: bool = False,
    log_path: str = "",
) -> dict[int, MrRunState]:
    config.batches_path.mkdir(parents=True, exist_ok=True)
    config.runs_path.mkdir(parents=True, exist_ok=True)

    batch = BatchState(
        batch_id=batch_id,
        mr_iids=[t.iid for t in targets],
        pid=os.getpid(),
        status="RUNNING",
        log_path=log_path,
        fixer=config.fixer,
        max_rounds=config.max_rounds,
        max_workers=config.max_workers,
    )
    batch.save(config.batches_path)

    stop_received = {"flag": False}

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_received["flag"] = True
        for t in targets:
            p = _stop_sentinel_path(config.runs_path, t.iid)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("signal\n", encoding="utf-8")

    try:
        signal.signal(signal.SIGTERM, _handle_signal)
    except ValueError:
        pass

    log_lock = threading.Lock()
    results: dict[int, MrRunState] = {}
    workers = max(1, min(config.max_workers, len(targets)))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        fut_map = {
            pool.submit(
                run_mr_loop,
                config,
                t,
                resume_existing=resume_existing,
                dry_run=dry_run,
                log_lock=log_lock,
            ): t.iid
            for t in targets
        }
        for fut in as_completed(fut_map):
            iid = fut_map[fut]
            results[iid] = fut.result()

    batch.status = "STOPPED" if stop_received["flag"] else "COMPLETED"
    batch.save(config.batches_path)
    return results
