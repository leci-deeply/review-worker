from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import LoopConfig
from .local_fixer import _extract_codex_jsonl, _extract_json_from_stdout
from .models import MrMeta, ReviewIssue, ReviewResult, RoundRecord

HIGH_RISK_PATH_RE = re.compile(
    r"(?:^|/)(?:auth|authz|rbac|permission|security|config|settings|migration|migrations|"
    r"release|k8s|deploy|helm|storage|oss|cdn|payment|billing|lock|rate_limit|session)",
    re.IGNORECASE,
)

DOC_OR_TEST_PATH_RE = re.compile(
    r"(?:\.(?:md|txt|rst)$|(^|/)(?:docs?|tests?|__tests__|fixtures?)/|\.(?:test|spec)\.[a-z0-9]+$)",
    re.IGNORECASE,
)

ALLOWED_DEFER_CATEGORIES = {
    "out_of_scope",
    "over_defensive_edge",
    "patch_churn_complexity",
}

ARBITER_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "decisions"],
    "properties": {
        "summary": {"type": "string"},
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "action", "category", "confidence", "reason"],
                "properties": {
                    "id": {"type": "string"},
                    "action": {"type": "string", "enum": ["FIX", "DEFER", "ESCALATE"]},
                    "category": {
                        "type": "string",
                        "enum": [
                            "core_bug",
                            "regression",
                            "out_of_scope",
                            "over_defensive_edge",
                            "patch_churn_complexity",
                            "human_policy",
                        ],
                    },
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "reason": {"type": "string"},
                },
            },
        },
    },
}

_TRANSIENT_CLI_ERR_RE = re.compile(
    r"Eligibility check failed|fetchUserInfo|unexpected EOF|:\s*EOF\b|connection reset|TLS handshake timeout",
    re.IGNORECASE,
)


@dataclass
class DiffStats:
    total_lines: int = 0
    file_count: int = 0
    files: list[str] = field(default_factory=list)
    high_risk_files: list[str] = field(default_factory=list)
    docs_or_tests_only: bool = False
    available: bool = False


@dataclass
class ReviewPlan:
    tier: str  # L1_LIGHT_FULL | L3_FULL_HIGH | L1_MICRO | L2_TARGETED | L3_FINAL_FULL
    review_kind: str  # full | incremental | final_full
    effort: str  # low | medium | high
    label: str
    reason: str
    diff_stats: DiffStats = field(default_factory=DiffStats)


@dataclass
class ArbiterDecisionItem:
    id: str
    action: str  # FIX | DEFER | ESCALATE
    category: str  # core_bug | regression | out_of_scope | over_defensive_edge | patch_churn_complexity | human_policy | hard_locked_p0_p1
    confidence: str  # high | medium | low
    reason: str
    overridden_by_guardrail: str = ""


@dataclass
class ArbiterOutcome:
    used_llm: bool
    tool: str
    summary: str
    fix_issues: list[ReviewIssue] = field(default_factory=list)
    deferred_issues: list[dict[str, Any]] = field(default_factory=list)
    escalate_issues: list[ReviewIssue] = field(default_factory=list)
    decisions: list[ArbiterDecisionItem] = field(default_factory=list)
    duration_seconds: float = 0.0
    raw_log: str = ""
    warning: str = ""


def compute_git_diff_stats(worktree: Path | None, sha_from: str, sha_to: str) -> DiffStats:
    """Read local git diff --numstat between two SHAs; gracefully returns available=False if unavailable."""
    if not worktree or not sha_from or not sha_to or not worktree.is_dir():
        return DiffStats(available=False)
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree), "diff", "--numstat", f"{sha_from}..{sha_to}"],
            text=True,
            capture_output=True,
            timeout=20,
        )
    except Exception:
        return DiffStats(available=False)
    if proc.returncode != 0:
        return DiffStats(available=False)

    total_lines = 0
    files: list[str] = []
    high_risk: list[str] = []
    non_doc_or_test = 0
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s, path = parts[0], parts[1], parts[2].strip()
        if add_s.isdigit():
            total_lines += int(add_s)
        if del_s.isdigit():
            total_lines += int(del_s)
        files.append(path)
        if HIGH_RISK_PATH_RE.search(path):
            high_risk.append(path)
        if not DOC_OR_TEST_PATH_RE.search(path):
            non_doc_or_test += 1

    return DiffStats(
        total_lines=total_lines,
        file_count=len(files),
        files=files,
        high_risk_files=high_risk,
        docs_or_tests_only=(len(files) > 0 and non_doc_or_test == 0),
        available=True,
    )


def plan_review_strategy(
    config: LoopConfig,
    *,
    worktree: Path | None,
    base_sha: str,
    head_sha: str,
    prev_reviewed_sha: str,
    round_num: int,
) -> ReviewPlan:
    """Choose deterministic review tier (L1/L2/L3) based on round & local git diff metrics."""
    is_incremental = bool(prev_reviewed_sha and prev_reviewed_sha != head_sha)

    if not is_incremental:
        stats = compute_git_diff_stats(worktree, base_sha, head_sha)
        is_tiny = (
            stats.available
            and (
                stats.docs_or_tests_only
                or (stats.total_lines <= 50 and stats.file_count <= 2 and not stats.high_risk_files)
            )
        )
        if config.r1_full_high_enabled and not is_tiny:
            effort = config.final_audit_effort or "high"
            size_hint = f"（{stats.total_lines} 行 / {stats.file_count} 文件）" if stats.available else ""
            return ReviewPlan(
                tier="L3_FULL_HIGH",
                review_kind="full",
                effort=effort,
                label="首轮全量深审",
                reason=f"首轮前置 {effort} 全量深审{size_hint}，一次性挖全核心缺陷",
                diff_stats=stats,
            )
        size_hint = f"（{stats.total_lines} 行 / {stats.file_count} 文件）" if stats.available else ""
        return ReviewPlan(
            tier="L1_LIGHT_FULL",
            review_kind="full",
            effort=config.review_effort or "medium",
            label="全量审查",
            reason=f"轻量全量审查{size_hint}",
            diff_stats=stats,
        )

    # R2+ incremental fix verification
    inc_stats = compute_git_diff_stats(worktree, prev_reviewed_sha, head_sha)
    if (
        inc_stats.available
        and inc_stats.total_lines <= 80
        and inc_stats.file_count <= 2
        and not inc_stats.high_risk_files
    ):
        return ReviewPlan(
            tier="L1_MICRO",
            review_kind="incremental",
            effort="low",
            label="轻量验收复审",
            reason=(
                f"本轮修复改动小（{inc_stats.total_lines} 行 / {inc_stats.file_count} 文件，未触及高危路径），"
                "走轻量定向验收"
            ),
            diff_stats=inc_stats,
        )

    risk_tag = f"，含 {len(inc_stats.high_risk_files)} 个高危文件" if inc_stats.high_risk_files else ""
    size_tag = f"{inc_stats.total_lines} 行 / {inc_stats.file_count} 文件" if inc_stats.available else "增量改动"
    return ReviewPlan(
        tier="L2_TARGETED",
        review_kind="incremental",
        effort=config.review_effort or "medium",
        label="定向增量复审",
        reason=f"本轮修复 {size_tag}{risk_tag}，执行定向增量复审与调用链核查",
        diff_stats=inc_stats,
    )


def should_run_supplementary_full_audit(
    config: LoopConfig,
    *,
    worktree: Path | None,
    head_sha: str,
    current_plan: ReviewPlan,
    last_full_high_sha: str,
    extra_full_audits_used: int,
) -> tuple[bool, str]:
    """Decide whether an incremental/light PASS requires a supplementary high-effort full audit."""
    if not config.final_full_audit_enabled:
        return False, "已关闭补充全量终审"
    if current_plan.tier in ("L3_FULL_HIGH", "L3_FINAL_FULL"):
        return False, "本轮已是高强度全量深审"
    if current_plan.tier == "L1_LIGHT_FULL" and current_plan.diff_stats.available and current_plan.diff_stats.docs_or_tests_only:
        return False, "仅文档/测试改动，无需重型全量终审"

    max_extra = max(0, int(config.max_extra_full_audits))
    if extra_full_audits_used >= max_extra and last_full_high_sha:
        return False, f"已完成补充全量终审上限（{extra_full_audits_used}/{max_extra}），定向验收通过即收口"

    if not last_full_high_sha:
        if extra_full_audits_used >= max_extra and max_extra == 0:
            return False, "已配置不触发补充全量终审"
        return True, "本条 MR 尚未执行过 high 全量深审，通过前补充 1 次最终全量终审"

    if last_full_high_sha == head_sha:
        return False, "当前提交已完成 high 全量深审"

    cum_stats = compute_git_diff_stats(worktree, last_full_high_sha, head_sha)
    if cum_stats.available:
        if cum_stats.total_lines >= 250 or cum_stats.file_count >= 5:
            return (
                True,
                f"自上次全量深审以来修复累计扩散较大（{cum_stats.total_lines} 行 / {cum_stats.file_count} 文件），补充 1 次全量终审",
            )
        return (
            False,
            f"此前已完成 high 全量深审，后续修复局限（累计 {cum_stats.total_lines} 行 / {cum_stats.file_count} 文件），定向验收关闭即可通过",
        )

    # Fallback when local git diff is unavailable: don't re-run full audit if we already ran one on this MR
    return False, "此前已完成 high 全量深审，且定向验收已通过"


def compute_file_churn(rounds: list[RoundRecord]) -> dict[str, int]:
    """Count how many prior rounds each file appeared in blocking issues."""
    counts: dict[str, int] = {}
    for rec in rounds:
        seen_in_round: set[str] = set()
        for fp in rec.blocking_fingerprint or []:
            parts = fp.split("|", 2)
            if len(parts) >= 2 and parts[1]:
                seen_in_round.add(parts[1])
        for fpath in seen_in_round:
            counts[fpath] = counts.get(fpath, 0) + 1
    return counts


def _build_arbiter_prompt(
    meta: MrMeta,
    round_num: int,
    p2_issues: list[ReviewIssue],
    file_churn: dict[str, int],
    prior_deferred: list[dict[str, Any]],
    diff_stats: DiffStats,
) -> str:
    desc = (meta.description or "").strip()
    if len(desc) > 1500:
        desc = desc[:1500] + "\n...(truncated)"

    issue_blocks: list[str] = []
    for idx, issue in enumerate(p2_issues, 1):
        churn = file_churn.get(issue.file, 0)
        churn_note = f"（该文件已在之前 {churn} 轮连续出现阻断问题）" if churn > 0 else ""
        loc = f"{issue.file}:{issue.line}" if issue.line > 0 else issue.file
        issue_blocks.append(
            f"{idx}. id=`{issue.id}` | severity=`{issue.severity}` | loc=`{loc}` {churn_note}\n"
            f"   - 标题：{issue.title}\n"
            f"   - 详情：{issue.detail}\n"
            f"   - 建议：{issue.suggestion}"
        )

    deferred_note = "（无）"
    if prior_deferred:
        deferred_note = "\n".join(
            f"- [{d.get('file', '')}] {d.get('title', '')}（原因：{d.get('reason', '')}）"
            for d in prior_deferred[-10:]
        )

    stats_note = (
        f"本轮审查改动规模：{diff_stats.total_lines} 行 / {diff_stats.file_count} 文件"
        if diff_stats.available
        else "本轮改动规模：未知"
    )

    return f"""你是独立的代码审查裁决官（Arbiter），只负责对审查 AI 报出的 **P2** 问题做工程取舍裁决，不写代码、不额外挖新问题。

## 执行约束（必守）
- **禁止调用任何文件读取、命令执行、搜索或外部工具**；不要尝试打开仓库源码。
- 仅基于下方已给出的 MR 描述、审查详情与历史轮次数据，快速完成判断并直接输出 JSON。

## MR 背景与目标
- MR: !{meta.iid} — {meta.title}
- 分支: `{meta.source_branch}` -> `{meta.target_branch}`
- 当前轮次: 第 {round_num} 轮
- {stats_note}
- MR 描述摘要：
{desc or "(无)"}

## 本次待裁决的 P2 问题清单
{chr(10).join(issue_blocks)}

## 此前已降级备案的边缘项（避免重复内卷）
{deferred_note}

## 裁决硬规则（必须严格遵守）
对上述**每一条** P2 问题，给出 `action`（`FIX` | `DEFER` | `ESCALATE`）、`category`、`confidence`（`high` | `medium` | `low`）与简洁中文 `reason`：

1. **必须判 `FIX`**（绝不可降级）：
   - 属于本次 MR 目标范围内的真实功能缺陷、可复现回归、明显兼容性/数据一致性/安全边界/错误吞没问题，且修复清晰可控。
   - **严禁仅因“文件已修改很多轮”就降级有明确复现路径的逻辑漏洞、或上轮/人工审查刚指出的未闭环缺陷**（尤其是跨入口不一致、快照/UID 误匹配、回滚/补偿漏校验等）。
   - **注意**：若修复仅需极少改动（例如补充几行输入/参数校验）且无架构复杂度风险，即便该文件轮次较多也应判 `FIX`，不要一刀切降级。
2. **仅当明确满足以下任一硬条件、且你把握为 `high` 时，才可判 `DEFER`（降级备案、不阻断本次 MR）**：
   - `out_of_scope`：明显超出本次 MR 原始目标的既有历史代码问题或额外需求扩张；
   - `over_defensive_edge`：需要多个极低概率条件同时成立的过度防御假设（如理论微秒级多重并发组合、未合入脚本跨旧轮次检查点升级、与真实部署模型无关的极端构造）；
   - `patch_churn_complexity`：同一文件已连续修补 ≥ 2 轮，且该问题**无实质权限/数据/主流程影响**（如短暂 UI 展示陈旧、旧格式过渡兼容），继续在补丁上叠复杂状态机的回归风险明显大于实际收益。
3. **必须判 `ESCALATE`（暂停交人拍板）**：
   - 涉及产品/运维口径取舍，或你对是否该放行把握不足（`confidence` 不是 `high`）。

## 输出格式要求
**仅输出一个合法 JSON 对象**，不要输出任何额外解释或代码块外文字：
{{
  "summary": "一句话总结本轮裁决结论",
  "decisions": [
    {{
      "id": "原问题 id",
      "action": "FIX | DEFER | ESCALATE",
      "category": "core_bug | regression | out_of_scope | over_defensive_edge | patch_churn_complexity | human_policy",
      "confidence": "high | medium | low",
      "reason": "不超过 60 字的具体裁决理由"
    }}
  ]
}}
"""


def _invoke_arbiter_cli(config: LoopConfig, prompt: str, cwd: Path) -> tuple[str, str]:
    """Invoke fresh stateless CLI (agy | claude | codex) for fast read-only Arbiter JSON decision."""
    tool = (config.arbiter_tool or "agy").strip().lower()
    effort = (config.arbiter_effort or "low").strip().lower()
    schema_json = json.dumps(ARBITER_JSON_SCHEMA, ensure_ascii=False, separators=(",", ":"))

    if tool == "agy":
        if not shutil.which("agy"):
            raise RuntimeError("未找到本机 agy 命令")
        cmd = [
            "agy",
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--json-schema",
            schema_json,
        ]
        if effort in ("none", "low", "medium", "high"):
            cmd.extend(["--effort", effort])
        cmd.append(f"--print={prompt}")

        last_err = ""
        for attempt in range(2):
            proc = subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, timeout=config.arbiter_timeout)
            raw_log = f"=== Arbiter (agy, effort={effort}) exit={proc.returncode} ===\n{proc.stdout}\n{proc.stderr}\n"
            if proc.returncode == 0:
                parsed = _extract_json_from_stdout(proc.stdout)
                structured = parsed.get("structured_output")
                if isinstance(structured, dict) and isinstance(structured.get("decisions"), list):
                    return json.dumps(structured, ensure_ascii=False), raw_log
                text = str(parsed.get("response") or parsed.get("result") or proc.stdout)
                return text, raw_log
            err_tail = (proc.stderr or proc.stdout).strip()[-300:]
            last_err = f"agy 裁决失败 (exit {proc.returncode}): {err_tail}"
            if attempt == 0 and _TRANSIENT_CLI_ERR_RE.search(err_tail):
                time.sleep(3)
                continue
            raise RuntimeError(last_err)
        raise RuntimeError(last_err)

    if tool == "claude":
        if not shutil.which("claude"):
            raise RuntimeError("未找到本机 claude 命令")
        cmd = ["claude", "-p", prompt, "--output-format", "json"]
        if effort in ("low", "medium", "high"):
            cmd.extend(["--effort", effort])
        proc = subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, timeout=config.arbiter_timeout)
        raw_log = f"=== Arbiter (claude, effort={effort}) exit={proc.returncode} ===\n{proc.stdout}\n{proc.stderr}\n"
        if proc.returncode != 0:
            raise RuntimeError(f"claude 裁决失败 (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[-300:]}")
        parsed = _extract_json_from_stdout(proc.stdout)
        text = str(parsed.get("result") or parsed.get("response") or proc.stdout)
        return text, raw_log

    if tool == "codex":
        codex_bin = config.local_codex_bin or "codex"
        if not shutil.which(codex_bin) and not Path(codex_bin).is_file():
            raise RuntimeError(f"未找到本地 codex 命令: {codex_bin}")
        cmd = [
            codex_bin,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--json",
            "--color",
            "never",
        ]
        if effort in ("low", "medium", "high"):
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        cmd.append(prompt)
        proc = subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, timeout=config.arbiter_timeout)
        raw_log = f"=== Arbiter (codex, effort={effort}) exit={proc.returncode} ===\n{proc.stdout}\n{proc.stderr}\n"
        if proc.returncode != 0:
            raise RuntimeError(f"codex 裁决失败 (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[-300:]}")
        _tid, text = _extract_codex_jsonl(proc.stdout)
        return text or proc.stdout, raw_log

    raise RuntimeError(f"不支持的 arbiter_tool: {tool}")


def _extract_arbiter_payload(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    obj = _extract_json_from_stdout(cleaned)
    if isinstance(obj, dict) and isinstance(obj.get("decisions"), list):
        return obj
    # Try matching outermost JSON object containing "decisions"
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        cand = json.loads(cleaned[start : end + 1])
        if isinstance(cand, dict) and isinstance(cand.get("decisions"), list):
            return cand
    raise ValueError("裁决 AI 未返回包含 decisions 列表的合法 JSON")


def run_arbiter_triage(
    config: LoopConfig,
    meta: MrMeta,
    round_num: int,
    head_sha: str,
    review_result: ReviewResult,
    *,
    rounds: list[RoundRecord],
    prior_deferred: list[dict[str, Any]],
    diff_stats: DiffStats,
    sandbox_cwd: Path,
) -> ArbiterOutcome:
    """
    Triage blocking issues with hard guardrails:
    - P0/P1 are ALWAYS hard-locked to FIX (Arbiter cannot waive them).
    - Reviewer-flagged needs_human_decision=True are locked to ESCALATE.
    - P2 issues are evaluated by independent stateless Arbiter CLI (default: agy).
    - DEFER requires confidence=="high" and a valid guardrail category; otherwise converted to ESCALATE/FIX.
    - Any Arbiter runtime/parse error fails SAFE by keeping all issues as FIX.
    """
    blocking = review_result.blocking_issues(config.fail_on)
    tool = (config.arbiter_tool or "agy").strip().lower()
    if not blocking:
        return ArbiterOutcome(used_llm=False, tool=tool, summary="无阻断问题")

    fix_issues: list[ReviewIssue] = []
    escalate_issues: list[ReviewIssue] = []
    p2_candidates: list[ReviewIssue] = []
    decisions: list[ArbiterDecisionItem] = []

    for issue in blocking:
        sev = issue.severity.upper()
        if issue.needs_human_decision:
            escalate_issues.append(issue)
            decisions.append(
                ArbiterDecisionItem(
                    id=issue.id,
                    action="ESCALATE",
                    category="human_policy",
                    confidence="high",
                    reason="审查 AI 标记需产品/人工口径拍板",
                    overridden_by_guardrail="reviewer_human_decision",
                )
            )
        elif sev in ("P0", "P1"):
            fix_issues.append(issue)
            decisions.append(
                ArbiterDecisionItem(
                    id=issue.id,
                    action="FIX",
                    category="hard_locked_p0_p1",
                    confidence="high",
                    reason=f"{sev} 红线问题不可降级，强制必修",
                    overridden_by_guardrail="hard_lock_p0_p1",
                )
            )
        else:
            p2_candidates.append(issue)

    # No P2 issues or Arbiter disabled -> no LLM call needed
    if not p2_candidates or not config.arbiter_enabled:
        fix_issues.extend(p2_candidates)
        for issue in p2_candidates:
            decisions.append(
                ArbiterDecisionItem(
                    id=issue.id,
                    action="FIX",
                    category="core_bug",
                    confidence="high",
                    reason="未启用裁决 AI，默认全部纳入必修",
                )
            )
        return ArbiterOutcome(
            used_llm=False,
            tool=tool,
            summary=f"规则裁决：必修 {len(fix_issues)} 项" + (f"，待拍板 {len(escalate_issues)} 项" if escalate_issues else ""),
            fix_issues=fix_issues,
            escalate_issues=escalate_issues,
            decisions=decisions,
        )

    file_churn = compute_file_churn(rounds)
    prompt = _build_arbiter_prompt(meta, round_num, p2_candidates, file_churn, prior_deferred, diff_stats)
    sandbox_cwd.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()

    try:
        resp_text, raw_log = _invoke_arbiter_cli(config, prompt, sandbox_cwd)
        payload = _extract_arbiter_payload(resp_text)
    except Exception as exc:
        # Fail-safe: never silently drop issues if Arbiter fails
        fix_issues.extend(p2_candidates)
        for issue in p2_candidates:
            decisions.append(
                ArbiterDecisionItem(
                    id=issue.id,
                    action="FIX",
                    category="core_bug",
                    confidence="low",
                    reason="裁决 AI 调用异常，安全回退为必修",
                    overridden_by_guardrail="arbiter_fail_safe",
                )
            )
        return ArbiterOutcome(
            used_llm=True,
            tool=tool,
            summary=f"裁决 AI 异常，按安全回退保留全部 {len(fix_issues)} 项必修",
            fix_issues=fix_issues,
            escalate_issues=escalate_issues,
            decisions=decisions,
            duration_seconds=round(time.monotonic() - t0, 1),
            raw_log=str(exc),
            warning=str(exc),
        )

    by_id: dict[str, dict[str, Any]] = {}
    for item in payload.get("decisions", []):
        if isinstance(item, dict) and item.get("id"):
            by_id[str(item["id"]).strip()] = item

    deferred_records: list[dict[str, Any]] = []
    for issue in p2_candidates:
        raw_dec = by_id.get(issue.id)
        if not raw_dec:
            fix_issues.append(issue)
            decisions.append(
                ArbiterDecisionItem(
                    id=issue.id,
                    action="FIX",
                    category="core_bug",
                    confidence="low",
                    reason="裁决输出漏掉该项，安全回退为必修",
                    overridden_by_guardrail="missing_decision_fail_safe",
                )
            )
            continue

        action = str(raw_dec.get("action") or "FIX").upper().strip()
        category = str(raw_dec.get("category") or "core_bug").strip().lower()
        confidence = str(raw_dec.get("confidence") or "low").strip().lower()
        reason = str(raw_dec.get("reason") or "").strip()[:200]
        override_note = ""

        if action == "DEFER":
            if confidence != "high" or category not in ALLOWED_DEFER_CATEGORIES:
                # Guardrail: low/medium confidence or invalid category cannot silently DEFER
                action = "FIX" if round_num == 1 else "ESCALATE"
                override_note = (
                    f"降级未满足高置信度/白名单条件(confidence={confidence}, category={category})，"
                    f"护栏转为 {action}"
                )
        elif action not in ("FIX", "ESCALATE"):
            action = "FIX"
            override_note = "未知动作，安全回退为 FIX"

        decisions.append(
            ArbiterDecisionItem(
                id=issue.id,
                action=action,
                category=category,
                confidence=confidence,
                reason=reason or "裁决完成",
                overridden_by_guardrail=override_note,
            )
        )

        if action == "FIX":
            fix_issues.append(issue)
        elif action == "ESCALATE":
            escalate_issues.append(issue)
        elif action == "DEFER":
            deferred_records.append(
                {
                    "id": issue.id,
                    "severity": issue.severity,
                    "file": issue.file,
                    "line": issue.line,
                    "title": issue.title,
                    "detail": issue.detail,
                    "suggestion": issue.suggestion,
                    "category": category,
                    "confidence": confidence,
                    "reason": reason,
                    "round_num": round_num,
                    "sha": head_sha,
                }
            )

    summary = str(payload.get("summary") or "").strip()
    if not summary:
        summary = (
            f"裁决完成：必修 {len(fix_issues)} 项"
            + (f"，降级备案 {len(deferred_records)} 项" if deferred_records else "")
            + (f"，交人拍板 {len(escalate_issues)} 项" if escalate_issues else "")
        )

    return ArbiterOutcome(
        used_llm=True,
        tool=tool,
        summary=summary,
        fix_issues=fix_issues,
        deferred_issues=deferred_records,
        escalate_issues=escalate_issues,
        decisions=decisions,
        duration_seconds=round(time.monotonic() - t0, 1),
        raw_log=raw_log,
    )
