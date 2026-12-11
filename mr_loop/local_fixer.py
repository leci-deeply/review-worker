from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import LoopConfig
from .models import MrMeta, ReviewResult

_LOCAL_GIT_THREAD_LOCK = threading.Lock()


class LocalFixError(RuntimeError):
    """Raised when local git or fixer execution fails unexpectedly."""


class LocalBlockedError(LocalFixError):
    """Raised when local repo/worktree hits a safety guardrail."""


@dataclass
class FixOutcome:
    fixer_tool: str
    session_id: str
    head_sha_before: str
    head_sha_after: str
    made_commit: bool
    summary: str
    raw_log: str
    duration_seconds: float = 0.0


def _git(cwd: Path | str, *args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise LocalFixError(
            f"git {' '.join(args)} 失败 (cwd={cwd}, exit={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def list_worktrees(local_repo: Path) -> list[dict[str, str]]:
    out = _git(local_repo, "worktree", "list", "--porcelain").stdout
    entries: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for raw_line in out.splitlines():
        line = raw_line.strip()
        if not line:
            if cur:
                entries.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree ") :]
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD ") :]
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch ") :]
        elif line == "detached":
            cur["detached"] = "true"
    if cur:
        entries.append(cur)
    return entries


def is_worktree_clean(worktree: Path) -> tuple[bool, str]:
    out = _git(worktree, "status", "--porcelain").stdout.strip()
    return (out == ""), out


def resolve_local_worktree(
    config: LoopConfig,
    meta: MrMeta,
    *,
    explicit_worktree: str | None = None,
    expected_sha: str | None = None,
) -> Path:
    """Safely find or create a clean local worktree checked out on meta.source_branch."""
    if not meta.source_branch:
        raise LocalBlockedError(f"MR !{meta.iid} 缺少 source_branch，无法解析本地工作区")

    local_repo = Path(config.local_repo)
    if not local_repo.is_dir():
        raise LocalBlockedError(f"本地主仓库不存在: {local_repo}")

    config.state_path.mkdir(parents=True, exist_ok=True)
    lock_path = config.state_path / ".local-git.lock"
    branch_ref = f"refs/heads/{meta.source_branch}"

    with _LOCAL_GIT_THREAD_LOCK:
        with open(lock_path, "w", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)

            remote_ref = f"refs/remotes/origin/{meta.source_branch}"
            _git(local_repo, "fetch", "--no-tags", "origin", f"+refs/heads/{meta.source_branch}:{remote_ref}")
            remote_sha = _git(local_repo, "rev-parse", remote_ref).stdout.strip()
            if expected_sha and remote_sha != expected_sha:
                raise LocalBlockedError(
                    f"本地拉取的 origin/{meta.source_branch} ({remote_sha[:10]}) "
                    f"与期望 MR SHA ({expected_sha[:10]}) 不一致"
                )

            worktrees = list_worktrees(local_repo)
            existing_for_branch = [
                Path(e["path"]) for e in worktrees if e.get("branch") == branch_ref
            ]

            target_wt: Path
            if explicit_worktree:
                target_wt = Path(explicit_worktree).expanduser().resolve()
                if not target_wt.is_dir():
                    raise LocalBlockedError(f"指定的本地 worktree 不存在: {target_wt}")
                cur_branch = _git(target_wt, "branch", "--show-current").stdout.strip()
                if cur_branch != meta.source_branch:
                    raise LocalBlockedError(
                        f"指定的 worktree {target_wt} 当前分支为 `{cur_branch}`，"
                        f"不是 MR !{meta.iid} 的源分支 `{meta.source_branch}`"
                    )
            elif existing_for_branch:
                target_wt = existing_for_branch[0]
            else:
                config.worktrees_path.mkdir(parents=True, exist_ok=True)
                target_wt = config.worktrees_path / f"mr-{meta.iid}"
                if target_wt.exists():
                    # Existing directory is not attached to this branch; check safety before reusing
                    if (target_wt / ".git").exists():
                        clean, dirty = is_worktree_clean(target_wt)
                        if not clean:
                            raise LocalBlockedError(
                                f"隔离工作区 {target_wt} 有未提交改动，已中止:\n{dirty[:400]}"
                            )
                    else:
                        raise LocalBlockedError(f"目标路径 {target_wt} 已存在且不是 git worktree")

                _git(local_repo, "worktree", "prune")
                # Check if local branch already exists
                has_local_branch = (
                    _git(local_repo, "show-ref", "--verify", "--quiet", branch_ref, check=False).returncode
                    == 0
                )
                if has_local_branch:
                    local_br_sha = _git(local_repo, "rev-parse", branch_ref).stdout.strip()
                    is_ancestor = (
                        _git(
                            local_repo,
                            "merge-base",
                            "--is-ancestor",
                            local_br_sha,
                            remote_sha,
                            check=False,
                        ).returncode
                        == 0
                    )
                    if not is_ancestor:
                        raise LocalBlockedError(
                            f"本地分支 `{meta.source_branch}` ({local_br_sha[:10]}) 存在未推送或分叉提交，"
                            f"与远端 ({remote_sha[:10]}) 无法 fast-forward，已中止以免覆盖"
                        )
                    _git(local_repo, "branch", "-f", meta.source_branch, remote_sha)
                    if (target_wt / ".git").exists():
                        _git(target_wt, "checkout", meta.source_branch)
                    else:
                        _git(local_repo, "worktree", "add", str(target_wt), meta.source_branch)
                else:
                    if (target_wt / ".git").exists():
                        _git(target_wt, "checkout", "-b", meta.source_branch, remote_sha)
                    else:
                        _git(
                            local_repo,
                            "worktree",
                            "add",
                            "-b",
                            meta.source_branch,
                            str(target_wt),
                            remote_sha,
                        )
                _git(
                    target_wt,
                    "branch",
                    "--set-upstream-to",
                    f"origin/{meta.source_branch}",
                    meta.source_branch,
                    check=False,
                )

            # Safety checks on resolved target_wt
            clean, dirty = is_worktree_clean(target_wt)
            if not clean:
                raise LocalBlockedError(
                    f"本地工作区 {target_wt} 有未提交改动，已中止以免覆盖他人/其他会话修改:\n{dirty[:500]}"
                )

            local_head = _git(target_wt, "rev-parse", "HEAD").stdout.strip()
            if local_head != remote_sha:
                is_ancestor = (
                    _git(
                        target_wt,
                        "merge-base",
                        "--is-ancestor",
                        local_head,
                        remote_sha,
                        check=False,
                    ).returncode
                    == 0
                )
                if not is_ancestor:
                    raise LocalBlockedError(
                        f"本地工作区 {target_wt} HEAD ({local_head[:10]}) 与远端 "
                        f"origin/{meta.source_branch} ({remote_sha[:10]}) 分叉，已中止"
                    )
                _git(target_wt, "merge", "--ff-only", remote_sha)

            final_head = _git(target_wt, "rev-parse", "HEAD").stdout.strip()
            if final_head != remote_sha:
                raise LocalBlockedError(
                    f"工作区同步后 HEAD ({final_head[:10]}) 仍不等于远端 ({remote_sha[:10]})"
                )
            return target_wt


def format_issues_for_prompt(result: ReviewResult, fail_on: list[str]) -> str:
    blocking = result.blocking_issues(fail_on)
    others = [i for i in result.issues if i not in blocking]
    lines: list[str] = []

    if blocking:
        lines.append("### 必须修复的阻断问题")
        for idx, issue in enumerate(blocking, 1):
            loc = f"`{issue.file}:{issue.line}`" if issue.line > 0 else f"`{issue.file}`"
            lines.append(f"{idx}. **[{issue.severity}] ({issue.id}) {issue.title}** — {loc}")
            lines.append(f"   - 问题详情：{issue.detail}")
            lines.append(f"   - 修复建议：{issue.suggestion}")
            if issue.needs_human_decision:
                lines.append("   - ⚠️ 标记为需要产品/人工口径确认")

    if others:
        lines.append("")
        lines.append("### 非阻断参考建议（可选顺手优化，不强制）")
        for issue in others:
            loc = f"`{issue.file}:{issue.line}`" if issue.line > 0 else f"`{issue.file}`"
            lines.append(f"- **[{issue.severity}] ({issue.id}) {issue.title}** — {loc}：{issue.detail}")

    return "\n".join(lines)


def build_fix_prompt(
    meta: MrMeta,
    round_num: int,
    worktree: Path,
    reviewed_sha: str,
    result: ReviewResult,
    fail_on: list[str],
    is_resumed_session: bool,
    human_notes: list[str] | None = None,
) -> str:
    issues_md = format_issues_for_prompt(result, fail_on)
    notes_block = ""
    if human_notes:
        joined = "\n".join(f"- {n.strip()}" for n in human_notes if n.strip())
        if joined:
            notes_block = f"\n## 用户补充指令 / 口径拍板（最高优先级，必须遵守）\n{joined}\n"

    if is_resumed_session:
        return f"""第 {round_num} 轮复审反馈（来自全新独立 Codex 审查会话，审查提交 `{reviewed_sha}`）：

## 审查摘要
{result.summary}

{issues_md}
{notes_block}
## 本轮要求（严禁盲目扩大修改范围）
1. 继续在当前工作区 `{worktree}` 的原 MR 分支 `{meta.source_branch}` 上修复上述必须修复的问题（优先补充能复现问题的回归测试）。
2. **最小精准修改红线（必守）**：
   - 只解决上述已确认的问题，**严禁为了修某一条问题盲目扩大修改范围**，不要顺手重构无关代码，也不要堆叠无依据的假设性防御分支或复杂兼容状态机，防止把文件越改越复杂并引入新 bug。
   - 若涉及鉴权、过滤、缓存键或状态校验，优先**收拢并复用统一 helper**，同步核对列表、详情、单条校验与选定上下文等相关入口是否一致，避免只改单点导致跨入口分裂。
   - 若发现修法需要不断叠 `if`/临时 flag，先简化设计再用最小改动收口；提交前核对 `git diff --stat` 确保变更克制聚焦。
3. 运行与本次改动直接相关的测试与静态检查（lint/typecheck/单测），确认通过。
4. **只提交与本次修复相关的改动**，提交并推送到原分支 `origin/{meta.source_branch}`；**严禁新建分支、严禁新建 MR、严禁 force-push、严禁合并或部署**。
5. 确保推送后 `git status` 完全干净。最后简明汇报：修复要点、运行的验证命令与结果、最新 commit SHA。
"""

    return f"""你是 MR !{meta.iid} 的专属修复工程师，正在处理来自独立 Codex 代码审查的第 {round_num} 轮反馈。

## MR 信息
- MR: !{meta.iid} — {meta.title}
- 链接: {meta.web_url}
- 分支: `{meta.source_branch}` -> `{meta.target_branch}`
- 本地工作区: `{worktree}`
- 本轮被审查的提交 SHA: `{reviewed_sha}`

## 独立审查摘要
{result.summary}

{issues_md}
{notes_block}
## 执行步骤与硬性红线
1. 先核实当前位于 `{worktree}` 且分支为 `{meta.source_branch}`、HEAD 为 `{reviewed_sha}`。
2. 逐项核实并修复上述「必须修复的阻断问题」（若某条审查意见与代码事实明显不符，先核查完整上下文再处理，不要盲目破坏正确逻辑）。
3. **最小精准修改红线（必守）**：
   - 只解决上述已确认的问题，**严禁盲目扩大修改范围**，不要顺手改动无关模块或堆叠多余的防御分支/状态机，避免引入新的回归问题。
   - 涉及鉴权、过滤、缓存键或状态校验时，优先**收拢复用统一 helper** 并核对列表、详情、单条校验及上下文筛选入口一致；提交前检查 `git diff --stat` 确保改动最小且清晰。
4. 按实际改动补充回归测试并运行受影响模块的测试与静态检查（如 ruff / tsc / pytest / vitest 等）。
5. 在原分支 `{meta.source_branch}` 创建清晰的修复提交并推送到 `origin/{meta.source_branch}`：
   - **严禁新建分支或新开 MR**
   - **严禁 `git push --force` 或重写远端历史**
   - **严禁合并 MR 或部署任何环境**
   - **推送后确保 `git status` 完全干净**
6. 完成后简明回复：每条问题的修复方式、执行的测试命令与结果、推送后的最新 commit SHA。
"""


def build_direct_user_prompt(
    meta: MrMeta,
    worktree: Path,
    head_sha: str,
    user_message: str,
    is_resumed_session: bool,
    pending_review: ReviewResult | None = None,
    fail_on: list[str] | None = None,
) -> str:
    pending_block = ""
    if pending_review and pending_review.blocking_issues(fail_on or ["P0", "P1", "P2"]):
        issues_md = format_issues_for_prompt(pending_review, fail_on or ["P0", "P1", "P2"])
        pending_block = (
            f"\n## 最新一轮独立 Codex 审查尚未修复的问题（提交 `{pending_review.reviewed_sha[:10]}`）\n"
            f"{pending_review.summary}\n\n{issues_md}\n"
        )

    if is_resumed_session:
        return f"""用户在 MR !{meta.iid} 工作台发来新指令：

{user_message.strip()}
{pending_block}
## 执行说明
- 当前工作区 `{worktree}`，原 MR 分支 `{meta.source_branch}`（当前 HEAD `{head_sha}`）。
- 如果上方列出了「尚未修复的问题」或用户要求修改代码：只做**最小精准修改**，严禁盲目扩大修改范围或堆叠无关防御分支引入新问题；涉及鉴权/过滤/键解析时优先复用统一 helper 并核对相关入口一致；跑相关测试，提交并推送到原分支 `origin/{meta.source_branch}`，保持工作区干净（严禁新建分支/新建 MR/强推/合并/部署）；推送后系统会自动触发新一轮独立复审。
- 如果用户只是提问或确认细节、不需要改代码：直接回答即可，不要制造空提交。
"""
    return f"""你是 MR !{meta.iid} 的专属开发助手。用户在工作台发来新指令：

{user_message.strip()}
{pending_block}
## MR 上下文
- MR: !{meta.iid} — {meta.title}
- 链接: {meta.web_url}
- 分支: `{meta.source_branch}` -> `{meta.target_branch}`
- 本地工作区: `{worktree}`（当前 HEAD `{head_sha}`）

## 执行说明
- 如果上方列出了「尚未修复的问题」或用户指令需要改代码：在本工作区原分支 `{meta.source_branch}` 上修复并运行相关测试，提交并推送到 `origin/{meta.source_branch}`，保持 `git status` 完全干净（严禁新建分支/新建 MR/强推/合并/部署）；推送后系统会自动触发新一轮独立复审。
- 如果只是提问或查看代码、无需修改：直接回答，不要修改文件。
"""


def _extract_json_from_stdout(stdout: str) -> dict[str, Any]:
    text = stdout.strip()
    if not text:
        return {}
    # Try whole payload first
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Fallback: scan lines from bottom for a JSON object
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    return {}


def _extract_codex_jsonl(stdout: str) -> tuple[str, str]:
    """Extract (thread_id, last_agent_message) from `codex exec --json` JSONL output."""
    thread_id = ""
    last_msg = ""
    for line in stdout.splitlines():
        s = line.strip()
        if not (s.startswith("{") and s.endswith("}")):
            continue
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "thread.started" and ev.get("thread_id"):
            thread_id = str(ev["thread_id"])
        item = ev.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
            last_msg = str(item["text"])
    return thread_id, last_msg


def build_fixer_command(
    config: LoopConfig,
    prompt: str,
    session_id: str | None = None,
) -> list[str]:
    tool = config.fixer.lower()
    if tool == "agy":
        cmd = [
            "agy",
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--mode",
            "auto",
        ]
        if config.unsafe_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if config.fixer_model:
            cmd.extend(["--model", config.fixer_model])
        if config.fixer_effort:
            cmd.extend(["--effort", config.fixer_effort])
        if session_id and config.reuse_fix_session:
            cmd.extend(["--conversation", session_id])
        # IMPORTANT: agy's --print takes the prompt as its option value!
        cmd.append(f"--print={prompt}")
        return cmd

    if tool in ("claude", "cz"):
        cmd = ["claude"]
        if config.claude_settings_path and (tool == "cz" or Path(config.claude_settings_path).expanduser().is_file()):
            cmd.extend(["--settings", str(Path(config.claude_settings_path).expanduser())])
        cmd.extend(["-p", "--output-format", "json"])
        if config.unsafe_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd.extend(["--permission-mode", "acceptEdits"])
        if config.fixer_model:
            cmd.extend(["--model", config.fixer_model])
        if config.fixer_effort:
            cmd.extend(["--effort", config.fixer_effort])
        if session_id and config.reuse_fix_session:
            cmd.extend(["--resume", session_id])
        cmd.append(prompt)
        return cmd

    if tool == "codex":
        codex_bin = config.local_codex_bin or "codex"
        if session_id and config.reuse_fix_session:
            cmd = [codex_bin, "exec", "resume", "--json", "--skip-git-repo-check"]
            if config.unsafe_skip_permissions:
                cmd.append("--dangerously-bypass-approvals-and-sandbox")
            if config.fixer_model:
                cmd.extend(["-m", config.fixer_model])
            if config.fixer_effort:
                cmd.extend(["-c", f'model_reasoning_effort="{config.fixer_effort}"'])
            cmd.extend([session_id, prompt])
            return cmd

        cmd = [codex_bin, "exec", "--json", "--skip-git-repo-check"]
        if config.unsafe_skip_permissions:
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            cmd.extend(["--sandbox", "workspace-write"])
        if config.fixer_model:
            cmd.extend(["-m", config.fixer_model])
        if config.fixer_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{config.fixer_effort}"'])
        cmd.append(prompt)
        return cmd

    raise LocalFixError(f"不支持的 fixer 工具: {config.fixer}（可选: agy | claude | codex | cz）")


def run_local_fixer(
    config: LoopConfig,
    meta: MrMeta,
    round_num: int,
    worktree: Path,
    reviewed_sha: str,
    review_result: ReviewResult | None,
    *,
    session_id: str | None = None,
    human_notes: list[str] | None = None,
    direct_user_message: str | None = None,
) -> tuple[FixOutcome, str]:
    """Run local agy / claude / cz fixer in `worktree`, verify clean commit & push."""
    is_resumed = bool(session_id and config.reuse_fix_session)
    if direct_user_message is not None:
        prompt = build_direct_user_prompt(
            meta=meta,
            worktree=worktree,
            head_sha=reviewed_sha,
            user_message=direct_user_message,
            is_resumed_session=is_resumed,
            pending_review=review_result,
            fail_on=config.fail_on,
        )
    else:
        assert review_result is not None
        prompt = build_fix_prompt(
            meta=meta,
            round_num=round_num,
            worktree=worktree,
            reviewed_sha=reviewed_sha,
            result=review_result,
            fail_on=config.fail_on,
            is_resumed_session=is_resumed,
            human_notes=human_notes,
        )
    cmd = build_fixer_command(config, prompt, session_id=session_id)

    head_before = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    t0 = time.monotonic()
    transient_err_re = re.compile(
        r"Eligibility check failed|fetchUserInfo|unexpected EOF|:\s*EOF\b|connection reset|TLS handshake timeout",
        re.IGNORECASE,
    )
    proc: subprocess.CompletedProcess[str] | None = None
    for attempt in range(2):
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(worktree),
                text=True,
                capture_output=True,
                timeout=config.fix_timeout,
                env=os.environ.copy(),
            )
        except subprocess.TimeoutExpired as exc:
            raise LocalFixError(
                f"本地修复工具 {config.fixer} 超时（>{config.fix_timeout}s），MR !{meta.iid} R{round_num}"
            ) from exc

        if proc.returncode == 0:
            break
        err_text = (proc.stderr or proc.stdout or "")[-600:]
        if attempt == 0 and transient_err_re.search(err_text):
            cur_head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
            dirty_now = _git(worktree, "status", "--porcelain").stdout.strip()
            if cur_head == head_before and not dirty_now:
                time.sleep(3)
                continue
        break
    assert proc is not None

    elapsed = time.monotonic() - t0
    raw_log = (
        f"=== Local fixer ({config.fixer}) MR !{meta.iid} Round {round_num} "
        f"({elapsed:.1f}s, exit={proc.returncode}, resumed={is_resumed}) ===\n"
        f"--- STDOUT ---\n{proc.stdout}\n"
        f"--- STDERR ---\n{proc.stderr}\n"
    )

    if config.fixer.lower() == "codex":
        thread_id, last_msg = _extract_codex_jsonl(proc.stdout)
        new_session_id = (thread_id or session_id or "").strip()
        summary = last_msg.strip() or proc.stdout.strip()[-1500:]
    else:
        payload = _extract_json_from_stdout(proc.stdout)
        new_session_id = (
            str(payload.get("conversation_id") or payload.get("session_id") or session_id or "").strip()
        )
        summary = str(payload.get("response") or payload.get("result") or "").strip()
        if not summary:
            summary = proc.stdout.strip()[-1500:]

    if proc.returncode != 0:
        raise LocalFixError(
            f"本地修复工具 {config.fixer} 退出码 {proc.returncode}。"
            f"输出尾部: {(proc.stderr.strip() or proc.stdout.strip())[-500:]}"
        )

    # Verify branch wasn't switched
    cur_branch = _git(worktree, "branch", "--show-current").stdout.strip()
    if cur_branch != meta.source_branch:
        raise LocalBlockedError(
            f"修复工具切换了分支：`{cur_branch}` != 预期 `{meta.source_branch}`，已中止"
        )

    # Verify worktree is clean after fixer finishes
    clean, dirty = is_worktree_clean(worktree)
    if not clean:
        raise LocalBlockedError(
            f"修复工具结束后工作区仍有未提交改动（未自动提交以免误纳无关文件），请检查 {worktree}:\n"
            f"{dirty[:500]}"
        )

    head_after = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    if head_after == head_before:
        return (
            FixOutcome(
                fixer_tool=config.fixer,
                session_id=new_session_id,
                head_sha_before=head_before,
                head_sha_after=head_after,
                made_commit=False,
                summary=summary,
                raw_log=raw_log,
                duration_seconds=elapsed,
            ),
            prompt,
        )

    # Verify commit was pushed to origin/<source_branch>; safely push if fast-forward ahead
    remote_ref = f"refs/remotes/origin/{meta.source_branch}"
    refspec = f"+refs/heads/{meta.source_branch}:{remote_ref}"
    _git(worktree, "fetch", "--no-tags", "origin", refspec)
    remote_sha = _git(worktree, "rev-parse", remote_ref).stdout.strip()
    if remote_sha != head_after:
        is_ff = (
            _git(
                worktree,
                "merge-base",
                "--is-ancestor",
                remote_sha,
                head_after,
                check=False,
            ).returncode
            == 0
        )
        if not is_ff:
            raise LocalBlockedError(
                f"本地修复提交 ({head_after[:10]}) 相对远端 origin/{meta.source_branch} "
                f"({remote_sha[:10]}) 非 fast-forward（可能发生 rebase/amend），严禁强推，已中止"
            )
        _git(worktree, "push", "origin", f"HEAD:{meta.source_branch}")
        _git(worktree, "fetch", "--no-tags", "origin", refspec)
        remote_sha = _git(worktree, "rev-parse", remote_ref).stdout.strip()
        if remote_sha != head_after:
            raise LocalFixError(
                f"推送后远端 SHA ({remote_sha[:10]}) 仍不等于本地 HEAD ({head_after[:10]})"
            )

    return (
        FixOutcome(
            fixer_tool=config.fixer,
            session_id=new_session_id,
            head_sha_before=head_before,
            head_sha_after=head_after,
            made_commit=True,
            summary=summary,
            raw_log=raw_log,
            duration_seconds=elapsed,
        ),
        prompt,
    )
