from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from .config import LoopConfig
from .models import REVIEW_JSON_SCHEMA, MrMeta, ReviewIssue, ReviewResult

_LOCAL_REVIEW_GIT_LOCK = threading.Lock()


class ReviewerError(RuntimeError):
    """Raised when GitLab query, review worktree sync, or Codex review fails."""


class ReviewerBlockedError(ReviewerError):
    """Raised when reviewer hits a deterministic guardrail (e.g. SHA mismatch or dirty worktree)."""


@dataclass
class SyncResult:
    review_dir: str
    artifacts_dir: str
    repo_dir: str
    head_sha: str
    base_sha: str
    branch_sha: str
    from_mr_description: bool = False


def _is_safe_under_root(path_str: str, allowed_root: str) -> bool:
    if not path_str or not allowed_root:
        return False
    root_norm = allowed_root.rstrip("/")
    if not root_norm.startswith("/"):
        return False
    if not (path_str == root_norm or path_str.startswith(root_norm + "/")):
        return False
    p = PurePosixPath(path_str)
    root_parts = PurePosixPath(root_norm).parts
    return ".." not in p.parts and len(p.parts) >= len(root_parts) + 2


def extract_review_paths_from_description(description: str, allowed_root: str) -> tuple[str, str]:
    """Extract (review_root_dir, repo_dir) from an MR description if confined under `allowed_root`."""
    if not description or not allowed_root:
        return "", ""
    root_esc = re.escape(allowed_root.rstrip("/"))
    code_re = re.compile(
        rf"(?:D1|remote)?\s*review\s*代码目录[^\n：:]*[：:]\s*`?({root_esc}/[^\s`）)】]+)`?",
        re.IGNORECASE,
    )
    root_re = re.compile(
        rf"(?:D1|remote)?\s*review\s*根目录[^\n：:]*[：:]\s*`?({root_esc}/[^\s`）)】]+)`?",
        re.IGNORECASE,
    )
    fallback_repo_re = re.compile(rf"`?({root_esc}/reviews/[A-Za-z0-9._-]+/repo)`?")
    fallback_record_re = re.compile(rf"(?:[A-Za-z0-9._-]+:)?({root_esc}/reviews/[A-Za-z0-9._-]+)/")

    code_m = code_re.search(description)
    root_m = root_re.search(description)

    repo_dir = code_m.group(1).rstrip("/") if code_m else ""
    root_dir = root_m.group(1).rstrip("/") if root_m else ""

    if not repo_dir:
        fb = fallback_repo_re.search(description)
        if fb:
            repo_dir = fb.group(1).rstrip("/")
    if not root_dir and not repo_dir:
        fb_rec = fallback_record_re.search(description)
        if fb_rec:
            root_dir = fb_rec.group(1).rstrip("/")

    if repo_dir and not _is_safe_under_root(repo_dir, allowed_root):
        repo_dir = ""
    if root_dir and not _is_safe_under_root(root_dir, allowed_root):
        root_dir = ""

    if repo_dir and not root_dir:
        parent = str(PurePosixPath(repo_dir).parent)
        if _is_safe_under_root(parent, allowed_root):
            root_dir = parent
    elif root_dir and not repo_dir:
        repo_dir = f"{root_dir}/repo"

    return root_dir, repo_dir


_HIGH_RISK_CHECKLIST = """### 高频漏检核查清单（按本次改动涉及的模块逐项核对）
1. **跨事务 / 外部调用 / 回调后的状态一致性**：外部 RPC、HTTP 请求或回调返回后，是否仍复用调用前读取的角色、状态、版本号或首次查询 ID，导致在并发提交或状态变更（READ COMMITTED）下写出陈旧数据或错误跳过校验。
2. **多步发布 / 回滚与故障恢复原子性**：涉及多资源变更（如配置、策略、Deployment/Pod、多节点）时，异常回滚是否只恢复部分资源、是否因单份「上一版快照」导致跨版本回滚（如 C→A）或重复执行覆盖基线；状态回读失败时是否静默吞错继续执行；运维命令/探针是否缺少前置权限（如 `get pods`）、校验过于宽松或仅校验单一节点。
3. **数据库与代码层大小写 / 编码语义差异**：SQL 大小写不敏感排序规则（如 `utf8mb4_0900_ai_ci`）查出的记录，在 Python/JS 代码层用区分大小写的 `dict` 或集合索引时是否返回 `None`、漏匹配或抛异常。
4. **前端布局极端视口、弹窗期静默刷新与旧版回退路径**：移动端横屏或小高度视口下预览/内容区是否被挤压或裁切；弹窗/编辑态打开期间后台静默刷新事件是否被直接丢弃而非延迟补刷；历史兼容分支或 fallback URL 是否漏传必要查询参数（如 `?v=1`）。"""


def build_review_prompt(
    meta: MrMeta,
    round_num: int,
    repo_dir: str,
    head_sha: str,
    base_sha: str,
    fail_on: list[str],
    extra_instructions: str = "",
    prev_reviewed_sha: str = "",
    prev_issues: list[ReviewIssue] | None = None,
    review_kind: str = "full",
    deferred_issues: list[dict[str, Any]] | None = None,
) -> str:
    extra_block = ""
    if extra_instructions.strip():
        extra_block = f"\n## 额外审查要求\n{extra_instructions.strip()}\n"

    deferred_block = ""
    if deferred_issues:
        d_lines = [
            f"- [{d.get('file', '')}] {d.get('title', '')}（已裁决降级备案：{d.get('reason', '')}）"
            for d in deferred_issues[-12:]
        ]
        deferred_block = (
            "\n## 已裁决降级备案项（勿重复报为阻断项，除非本轮新改动将其恶化为 P0/P1）\n"
            + "\n".join(d_lines)
            + "\n"
        )

    desc_snippet = (meta.description or "").strip()
    if len(desc_snippet) > 1500:
        desc_snippet = desc_snippet[:1500] + "\n...(truncated)"

    effective_kind = review_kind
    if effective_kind == "full" and prev_reviewed_sha and prev_reviewed_sha != head_sha:
        effective_kind = "incremental"

    if effective_kind == "incremental":
        prev_list_lines = []
        for idx, issue in enumerate(prev_issues or [], 1):
            loc = f"`{issue.file}:{issue.line}`" if issue.line > 0 else f"`{issue.file}`"
            prev_list_lines.append(
                f"{idx}. [{issue.severity}] ({issue.id}) {issue.title} — {loc}\n"
                f"   - 上轮详情：{issue.detail}"
            )
        prev_issues_block = "\n".join(prev_list_lines) if prev_list_lines else "（无）"

        return f"""你正在对 GitLab MR !{meta.iid} 执行第 {round_num} 轮**全新独立定向复审**（无任何历史对话上下文）。

## 复审对象
- MR: !{meta.iid} — {meta.title}
- 链接: {meta.web_url}
- 分支: `{meta.source_branch}` -> `{meta.target_branch}`
- 审查代码目录: `{repo_dir}`
- 本轮必审提交 SHA: `{head_sha}`
- 上轮已审提交 SHA: `{prev_reviewed_sha}`（增量范围：`{prev_reviewed_sha}..{head_sha}`）
- MR 基线 SHA (`merge-base`): `{base_sha}`
- 阻断通过的严重级别: `{", ".join(fail_on)}`

## 上轮待确认关闭的问题清单
{prev_issues_block}
{deferred_block}{extra_block}
## 定向复审步骤与硬性要求
1. 首先核实 `git -C {repo_dir} rev-parse HEAD` 必须等于 `{head_sha}`；若不一致，直接返回 `verdict="BLOCKED"`。
2. **聚焦本轮增量修复**：优先检查 `git -C {repo_dir} diff --stat {prev_reviewed_sha}..{head_sha}` 与 `git -C {repo_dir} diff {prev_reviewed_sha}..{head_sha}`，结合相关受影响文件的调用链做验证：
   - 逐条核实上述「上轮问题清单」是否已彻底修复；
   - 检查本轮新增修改是否引入新的回归、边界错误、跨调用/回调状态漂移、大小写不匹配或回滚/契约问题；
   - **严禁发散扫描本轮未触及的旧代码，也不要把风格偏好或极端假设过度防御标为 P0/P1/P2**。
3. **效率护栏（必守）**：禁止全盘 `find` 搜索或尝试寻找/启动 `docker`、`podman`、`mysqld`、`mariadbd`、`redis-server` 等外部服务，也不要跑全仓重型测试；只做源码/调用链审查与必要的轻量单测或静态检查。
4. 只有当你能给出**确切文件路径、行号、触发条件和代码证据**时才记为问题；确需产品口径拍板时将 `needs_human_decision` 设为 `true`。
5. **禁止修改任何源码文件、禁止提交、禁止推送、禁止部署**。
6. 裁决规则：
   - 若上轮问题未修干净，或本轮修复引入了属于 `{", ".join(fail_on)}` 的新确认问题，则 `verdict` 必须为 `"FAIL"`；
   - 若因仓库异常无法完成复审，则 `verdict` 必须为 `"BLOCKED"` 并在 `blocked_reason` 写明原因；
   - 若上轮问题均已关闭且未发现 `{", ".join(fail_on)}` 新问题，`verdict` 为 `"PASS"`。

请仅输出符合指定 JSON Schema 的最终 JSON 对象（中文表述清晰、具体）。
"""

    if effective_kind == "final_full":
        return f"""你正在对 GitLab MR !{meta.iid} 执行**最终全量终审**（第 {round_num} 轮通过前的全新独立全量门禁，无任何历史对话上下文）。

## 终审对象
- MR: !{meta.iid} — {meta.title}
- 链接: {meta.web_url}
- 分支: `{meta.source_branch}` -> `{meta.target_branch}`
- 审查代码目录: `{repo_dir}`
- 最终必审提交 SHA: `{head_sha}`
- 基线提交 SHA (`merge-base`): `{base_sha}`
- 阻断通过的严重级别: `{", ".join(fail_on)}`

## MR 描述摘要
{desc_snippet or "(无)"}
{deferred_block}{extra_block}
## 终审步骤与实证验证要求
1. 首先核实 `git -C {repo_dir} rev-parse HEAD` 必须等于 `{head_sha}`；若不一致，直接返回 `verdict="BLOCKED"`。
2. **完整全量复核（忽略中间增量轮次）**：必须基于完整改动 `git -C {repo_dir} diff --stat {base_sha}..{head_sha}` 与 `git -C {repo_dir} diff {base_sha}..{head_sha}` 逐文件审查，尤其重点复核早期提交新增但最近几轮未再触及的文件和工具脚本，以及上下游调用链和最终代码整体一致性。
3. **定向实证复现（核心）**：对疑似 P0/P1/P2 路径，不要只凭肉眼静态推测，应尽量编写轻量最小复现脚本或运行相关模块定向单测（例如用内存/SQLite 模拟回调期间状态变更、畸形响应/异常探针输入、大小写差异查找、前端组件或边界参数测试）并在 `checks_run` 如实记录结果；临时脚本仅可放在 `/tmp`，运行后清理干净，确保 `{repo_dir}` 的 `git status` 保持完全干净。
4. **效率护栏（必守）**：禁止全盘 `find` 搜索或尝试寻找/启动 `docker`、`podman`、`mysqld`、`mariadbd`、`redis-server` 等外部守护进程，也不要跑无关的全仓重型测试。
5. 重点检查以下工程质量维度与高频漏检项（按实际改动命中项逐条核验）：
   - 正确性与边界条件（空值、错误分支、状态机转换、幂等性、重试/超时/取消）
   - 并发/竞态/锁顺序/数据一致性/SQL 性能与行数放大
   - 接口契约与兼容性（前后向兼容、Schema 与运行时校验一致、配置/服务地址、浏览器与移动端兼容）
   - 访问控制与配置合规性（按业务规则校验角色/范围判断一致、避免日志误输出凭据）
   - 回归风险与关键行为测试覆盖缺口

{_HIGH_RISK_CHECKLIST}

6. 严格分级，不为凑数制造问题，不把纯代码风格偏好标为 P0/P1/P2：
   - **P0**: 系统不可用、严重数据损坏/丢失、严重访问控制失效
   - **P1**: 核心路径功能失败、并发死锁、契约破坏、关键权限校验或数据一致性错误
   - **P2**: 特定条件下的功能缺陷、明显兼容/无障碍/资源泄漏/恢复能力问题、缺失关键回归测试
   - **P3**: 轻微可改进项、可读性或非阻断优化建议
7. 只有当你能给出**确切文件路径、行号、触发条件和代码/实证证据**时才记为问题；需要产品口径拍板且无法从代码/文档判断时，将对应问题的 `needs_human_decision` 设为 `true`。
8. **禁止修改任何仓库源码文件、禁止提交、禁止推送、禁止部署**。
9. 裁决规则：
   - 若存在任意级别在 `{", ".join(fail_on)}` 内的确认问题，则 `verdict` 必须为 `"FAIL"`；
   - 若因环境/仓库异常无法完成有效终审，则 `verdict` 必须为 `"BLOCKED"` 并在 `blocked_reason` 写明原因；
   - 仅当完整全量终审未发现 `{", ".join(fail_on)}` 级别问题时，`verdict` 才可为 `"PASS"`。

请仅输出符合指定 JSON Schema 的最终 JSON 对象（中文表述清晰、具体、可直接指导开发修复）。
"""

    return f"""你正在对 GitLab MR !{meta.iid} 执行第 {round_num} 轮**全新独立全量代码审查**（无任何历史对话上下文）。

## 审查对象
- MR: !{meta.iid} — {meta.title}
- 链接: {meta.web_url}
- 分支: `{meta.source_branch}` -> `{meta.target_branch}`
- 审查代码目录: `{repo_dir}`
- 必审提交 SHA: `{head_sha}`
- 基线提交 SHA (`merge-base`): `{base_sha}`
- 阻断通过的严重级别: `{", ".join(fail_on)}`

## MR 描述摘要
{desc_snippet or "(无)"}
{deferred_block}{extra_block}
## 审查步骤与硬性要求
1. 首先核实 `git -C {repo_dir} rev-parse HEAD` 必须等于 `{head_sha}`；若不一致，直接返回 `verdict="BLOCKED"`。
2. 检查完整改动：`git -C {repo_dir} diff --stat {base_sha}..{head_sha}` 与 `git -C {repo_dir} diff {base_sha}..{head_sha}`，并阅读受影响文件的完整上下文与上下游调用链，一次性将核心问题查全，不要只看单行 diff。
3. **定向实证复现与效率护栏（必守）**：对疑似 P0/P1/P2 路径，尽量用受影响模块的轻量定向单测或在 `/tmp` 编写最小复现脚本验证（运行后清理干净，确保 `{repo_dir}` 的 `git status` 干净）；禁止全盘 `find` 搜索或尝试寻找/启动 `docker`、`podman`、`mysqld`、`mariadbd`、`redis-server` 等外部守护进程，也不要跑无关的全仓重型测试。
4. 重点检查以下工程质量维度（按实际改动命中项检查）：
   - 正确性与边界条件（空值、错误分支、状态机转换、幂等性、重试/超时/取消）
   - 并发/竞态/锁顺序/数据一致性/SQL 性能与行数放大
   - 接口契约与兼容性（前后向兼容、Schema 与运行时校验一致、配置/服务地址、浏览器兼容）
   - 访问控制与配置合规性（按业务规则校验角色/范围判断一致、避免日志误输出凭据）
   - 回归风险与关键行为测试覆盖缺口

{_HIGH_RISK_CHECKLIST}

5. 严格分级，不为凑数制造问题，不把纯代码风格偏好标为 P0/P1/P2：
   - **P0**: 系统不可用、严重数据损坏/丢失、严重访问控制失效
   - **P1**: 核心路径功能失败、并发死锁、契约破坏、关键权限校验或数据一致性错误
   - **P2**: 特定条件下的功能缺陷、明显兼容/无障碍/资源泄漏/恢复能力问题、缺失关键回归测试
   - **P3**: 轻微可改进项、可读性或非阻断优化建议
6. 只有当你能给出**确切文件路径、行号、触发条件和代码证据**时才记为问题；需要产品口径拍板且无法从代码/文档判断时，将对应问题的 `needs_human_decision` 设为 `true`。
7. **禁止修改任何源码文件、禁止提交、禁止推送、禁止部署**。
8. 裁决规则：
   - 若存在任意级别在 `{", ".join(fail_on)}` 内的确认问题，则 `verdict` 必须为 `"FAIL"`；
   - 若因环境/仓库异常无法完成有效审查，则 `verdict` 必须为 `"BLOCKED"` 并在 `blocked_reason` 写明原因；
   - 仅当未发现 `{", ".join(fail_on)}` 级别问题且审查完整完成时，`verdict` 为 `"PASS"`。

请仅输出符合指定 JSON Schema 的最终 JSON 对象（中文表述清晰、具体、可直接指导开发修复）。
"""


def _validate_review_result(result: ReviewResult, sync: SyncResult, fail_on: list[str]) -> ReviewResult:
    if result.reviewed_sha:
        if sync.head_sha.startswith(result.reviewed_sha) and len(result.reviewed_sha) >= 7:
            result.reviewed_sha = sync.head_sha
        elif result.reviewed_sha != sync.head_sha:
            raise ReviewerBlockedError(
                f"Reviewer 报告的 SHA ({result.reviewed_sha}) 与同步目标 ({sync.head_sha}) 不一致"
            )
    else:
        result.reviewed_sha = sync.head_sha

    if result.blocking_issues(fail_on) and result.verdict == "PASS":
        result.verdict = "FAIL"
    return result


# ---------------------------------------------------------------------------
# Single-machine local reviewer (runs Codex + GitLab API directly on this host)
# ---------------------------------------------------------------------------

class LocalReviewClient:
    """Runs MR metadata lookup, isolated review worktree sync, and ephemeral Codex locally."""

    def __init__(self, config: LoopConfig):
        self.config = config

    def _read_gitlab_token(self) -> str:
        if env_tok := os.environ.get("GITLAB_TOKEN", "").strip():
            return env_tok
        if self.config.gitlab_token_path:
            p = Path(self.config.gitlab_token_path).expanduser()
            if p.is_file():
                return p.read_text(encoding="utf-8").strip()
        return ""

    def _gitlab_get(self, path: str) -> Any:
        token = self._read_gitlab_token()
        if not token:
            raise ReviewerError("未配置 GitLab Token（请设置环境变量 GITLAB_TOKEN 或配置 gitlab_token_path）")
        req = urllib.request.Request(
            f"https://{self.config.gitlab_host}/api/v4{path}",
            headers={"PRIVATE-TOKEN": token},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ReviewerError(f"GitLab API 请求失败 ({path}): {exc}") from exc

    @staticmethod
    def _item_to_meta(item: dict[str, Any]) -> MrMeta:
        diff_refs = item.get("diff_refs") or {}
        return MrMeta(
            iid=int(item["iid"]),
            title=str(item.get("title") or ""),
            source_branch=str(item.get("source_branch") or ""),
            target_branch=str(item.get("target_branch") or "master"),
            head_sha=str(item.get("sha") or diff_refs.get("head_sha") or ""),
            web_url=str(item.get("web_url") or ""),
            state=str(item.get("state") or "opened"),
            description=str(item.get("description") or "")[:4000],
            author=str((item.get("author") or {}).get("username") or ""),
        )

    def fetch_mr_meta(self, iid: int) -> MrMeta:
        encoded = urllib.parse.quote(self.config.gitlab_project, safe="")
        try:
            item = self._gitlab_get(f"/projects/{encoded}/merge_requests/{iid}")
            return self._item_to_meta(item)
        except ReviewerError as api_err:
            # Fallback to git ls-remote against local_repo origin when API token is absent
            repo = Path(self.config.local_repo).expanduser()
            try:
                mr_ref = subprocess.check_output(
                    ["git", "-C", str(repo), "ls-remote", "origin", f"refs/merge-requests/{iid}/head"],
                    text=True,
                    timeout=30,
                ).strip()
                if not mr_ref:
                    raise ReviewerError(f"{api_err}；且远端未找到 refs/merge-requests/{iid}/head")
                head_sha = mr_ref.split()[0]
                heads = subprocess.check_output(
                    ["git", "-C", str(repo), "ls-remote", "--heads", "origin"],
                    text=True,
                    timeout=30,
                )
                source_branch = ""
                for line in heads.splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[0] == head_sha and parts[1].startswith("refs/heads/"):
                        source_branch = parts[1][len("refs/heads/") :]
                        break
                return MrMeta(
                    iid=iid,
                    title=f"MR !{iid}",
                    source_branch=source_branch,
                    target_branch="master",
                    head_sha=head_sha,
                    web_url=f"https://{self.config.gitlab_host}/{self.config.gitlab_project}/-/merge_requests/{iid}",
                    state="opened",
                )
            except Exception as git_err:
                raise ReviewerError(f"无法获取 MR !{iid} 元数据：{api_err} / {git_err}") from git_err

    def list_open_mrs(self, author: str = "", limit: int = 20) -> list[MrMeta]:
        encoded = urllib.parse.quote(self.config.gitlab_project, safe="")
        qs = f"state=opened&order_by=updated_at&sort=desc&per_page={limit}"
        if author:
            qs += "&author_username=" + urllib.parse.quote(author, safe="")
        items = self._gitlab_get(f"/projects/{encoded}/merge_requests?{qs}")
        return [self._item_to_meta(item) for item in items]

    def sync_review_worktree(self, meta: MrMeta, expected_sha: str | None = None) -> SyncResult:
        repo_dir = Path(self.config.local_repo).expanduser().resolve()
        if not repo_dir.is_dir():
            raise ReviewerBlockedError(f"本地仓库不存在: {repo_dir}")

        reviews_root = self.config.local_review_root
        reviews_root.mkdir(parents=True, exist_ok=True)
        review_dir = reviews_root / f"mr-{meta.iid}"
        review_dir.mkdir(parents=True, exist_ok=True)
        wt_dir = review_dir / "repo"
        lock_file = reviews_root / ".git-fetch.lock"

        def run(cmd: list[str], cwd: Path) -> str:
            res = subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, timeout=180)
            if res.returncode != 0:
                raise ReviewerError(
                    f"本地命令失败 ({res.returncode}): {' '.join(cmd)}\n{res.stderr.strip()}"
                )
            return res.stdout.strip()

        target_branch = meta.target_branch or "master"
        mr_ref_local = f"refs/remotes/origin/auto-loop-mr-{meta.iid}"
        branch_ref_local = f"refs/remotes/origin/auto-loop-branch-{meta.iid}"
        target_ref_local = f"refs/remotes/origin/{target_branch}"

        head_sha = ""
        branch_sha = ""

        with _LOCAL_REVIEW_GIT_LOCK:
            with open(lock_file, "w", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)

                attempts = 5 if expected_sha else 1
                for attempt in range(attempts):
                    refspecs = [f"+refs/heads/{target_branch}:{target_ref_local}"]
                    if meta.source_branch:
                        refspecs.append(f"+refs/heads/{meta.source_branch}:{branch_ref_local}")
                    # Try GitLab MR ref first; if repo is non-GitLab, source_branch ref suffices
                    mr_ref_probe = subprocess.run(
                        ["git", "ls-remote", "origin", f"refs/merge-requests/{meta.iid}/head"],
                        cwd=str(repo_dir),
                        text=True,
                        capture_output=True,
                        timeout=30,
                    )
                    has_mr_ref = bool(mr_ref_probe.returncode == 0 and mr_ref_probe.stdout.strip())
                    if has_mr_ref:
                        refspecs.append(f"+refs/merge-requests/{meta.iid}/head:{mr_ref_local}")

                    run(["git", "fetch", "--no-tags", "origin", *refspecs], cwd=repo_dir)
                    branch_sha = (
                        run(["git", "rev-parse", branch_ref_local], cwd=repo_dir)
                        if meta.source_branch
                        else ""
                    )
                    head_sha = (
                        run(["git", "rev-parse", mr_ref_local], cwd=repo_dir)
                        if has_mr_ref
                        else branch_sha
                    )
                    if not branch_sha:
                        branch_sha = head_sha
                    if not expected_sha or (head_sha == expected_sha and branch_sha == expected_sha):
                        break
                    if attempt + 1 < attempts:
                        time.sleep(2)

                if expected_sha and (head_sha != expected_sha or branch_sha != expected_sha):
                    raise ReviewerBlockedError(
                        f"本地 review 目录同步 SHA 不一致：期望 {expected_sha[:10]}，远端 MR={head_sha[:10]} 分支={branch_sha[:10]}"
                    )

                base_sha = run(["git", "merge-base", target_ref_local, head_sha], cwd=repo_dir)

                if wt_dir.exists() and (wt_dir / ".git").exists():
                    run(["git", "checkout", "--detach", "--force", head_sha], cwd=wt_dir)
                    run(["git", "reset", "--hard", head_sha], cwd=wt_dir)
                    run(["git", "clean", "-fdx"], cwd=wt_dir)
                else:
                    if wt_dir.exists():
                        shutil.rmtree(wt_dir)
                    run(["git", "worktree", "prune"], cwd=repo_dir)
                    run(["git", "worktree", "add", "--detach", "--force", str(wt_dir), head_sha], cwd=repo_dir)

                wt_head = run(["git", "rev-parse", "HEAD"], cwd=wt_dir)
                if wt_head != head_sha:
                    raise ReviewerBlockedError(
                        f"本地 review worktree HEAD ({wt_head[:10]}) != 期望 ({head_sha[:10]})"
                    )

        return SyncResult(
            review_dir=str(review_dir),
            artifacts_dir=str(review_dir),
            repo_dir=str(wt_dir),
            head_sha=head_sha,
            base_sha=base_sha,
            branch_sha=branch_sha,
            from_mr_description=False,
        )

    def run_cx_review(
        self,
        meta: MrMeta,
        round_num: int,
        sync: SyncResult,
        *,
        extra_instructions: str = "",
        prev_reviewed_sha: str = "",
        prev_issues: list[ReviewIssue] | None = None,
        review_kind: str = "full",
        effort_override: str = "",
        artifact_tag: str = "",
        deferred_issues: list[dict[str, Any]] | None = None,
        on_output_line: Callable[[str], None] | None = None,
    ) -> tuple[ReviewResult, str, str]:
        prompt = build_review_prompt(
            meta=meta,
            round_num=round_num,
            repo_dir=sync.repo_dir,
            head_sha=sync.head_sha,
            base_sha=sync.base_sha,
            fail_on=self.config.fail_on,
            extra_instructions=extra_instructions or self.config.review_extra_instructions,
            prev_reviewed_sha=prev_reviewed_sha,
            prev_issues=prev_issues,
            review_kind=review_kind,
            deferred_issues=deferred_issues,
        )
        artifacts = Path(sync.artifacts_dir)
        artifacts.mkdir(parents=True, exist_ok=True)
        round_prefix = f"round-{round_num}-{artifact_tag}" if artifact_tag else f"round-{round_num}"
        schema_path = artifacts / "review-schema.json"
        result_path = artifacts / f"{round_prefix}-result.json"
        prompt_path = artifacts / f"{round_prefix}-prompt.md"

        schema_path.write_text(json.dumps(REVIEW_JSON_SCHEMA, ensure_ascii=False, indent=2), encoding="utf-8")
        prompt_path.write_text(prompt, encoding="utf-8")

        codex_bin = self.config.local_codex_bin or "codex"
        if not shutil.which(codex_bin) and not Path(codex_bin).is_file():
            raise ReviewerError(f"未找到本地 codex 可执行文件: {codex_bin}")

        effective_effort = effort_override or self.config.review_effort
        cmd = [
            codex_bin,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            self.config.review_sandbox,
            "--add-dir",
            sync.review_dir,
            "--output-schema",
            str(schema_path),
            "-o",
            str(result_path),
            "--color",
            "never",
        ]
        if effective_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effective_effort}"'])
        if self.config.review_model:
            cmd.extend(["-m", self.config.review_model])
        cmd.append("-")

        env = os.environ.copy()
        if self.config.local_review_proxy:
            env["http_proxy"] = self.config.local_review_proxy
            env["https_proxy"] = self.config.local_review_proxy

        workdir = Path(self.config.local_review_workdir or sync.repo_dir).expanduser()
        t0 = time.monotonic()
        output_lines: list[str] = []
        timed_out = {"flag": False}

        proc = subprocess.Popen(
            cmd,
            cwd=str(workdir),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
        )

        def _kill() -> None:
            timed_out["flag"] = True
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(self.config.review_timeout, _kill)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                output_lines.append(line)
                if on_output_line:
                    try:
                        on_output_line(line)
                    except Exception:
                        pass
            proc.wait()
        finally:
            timer.cancel()

        if timed_out["flag"]:
            raise ReviewerError(f"本地 Codex review 超时（>{self.config.review_timeout}s），MR !{meta.iid} R{round_num}")

        elapsed = time.monotonic() - t0
        combined = "\n".join(output_lines)
        raw_log = (
            f"=== Local Codex review MR !{meta.iid} Round {round_num} ({elapsed:.1f}s, exit={proc.returncode}) ===\n"
            f"{combined}\n"
        )
        if proc.returncode != 0:
            raise ReviewerError(
                f"本地 Codex review 执行失败 (exit {proc.returncode})。输出尾部: {combined.strip()[-500:]}"
            )
        if not result_path.is_file() or not result_path.read_text(encoding="utf-8").strip():
            raise ReviewerError(f"未生成 review 结果文件: {result_path}")

        try:
            parsed = json.loads(result_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ReviewerError(f"Codex 输出不是合法 JSON: {result_path}") from exc

        result = _validate_review_result(ReviewResult.from_dict(parsed), sync, self.config.fail_on)
        return result, raw_log, str(result_path)

    def write_review_markdown(self, path: str, content: str) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# Remote SSH reviewer (runs GitLab sync + ephemeral Codex on a remote SSH host)
# ---------------------------------------------------------------------------

_REMOTE_GITLAB_MR_SCRIPT = r"""
import json, os, sys, urllib.parse, urllib.request, subprocess
from pathlib import Path

mode = sys.argv[1]
host = sys.argv[2]
project = sys.argv[3]
token_path = Path(sys.argv[4]) if sys.argv[4] else None
repo_dir = sys.argv[5]
gitlab_git = sys.argv[6]

encoded_project = urllib.parse.quote(project, safe="")
token = os.environ.get("GITLAB_TOKEN", "").strip()
if not token and token_path and token_path.is_file():
    token = token_path.read_text(encoding="utf-8").strip()

def api_get(path):
    if not token:
        raise RuntimeError("missing token")
    req = urllib.request.Request(
        f"https://{host}/api/v4{path}",
        headers={"PRIVATE-TOKEN": token},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))

def to_meta(item):
    diff_refs = item.get("diff_refs") or {}
    return {
        "iid": int(item["iid"]),
        "title": item.get("title") or "",
        "source_branch": item.get("source_branch") or "",
        "target_branch": item.get("target_branch") or "master",
        "head_sha": item.get("sha") or diff_refs.get("head_sha") or "",
        "web_url": item.get("web_url") or "",
        "state": item.get("state") or "",
        "description": (item.get("description") or "")[:4000],
        "author": (item.get("author") or {}).get("username") or "",
    }

if mode == "get":
    iid = int(sys.argv[7])
    try:
        item = api_get(f"/projects/{encoded_project}/merge_requests/{iid}")
        print(json.dumps(to_meta(item), ensure_ascii=False))
        sys.exit(0)
    except Exception as api_err:
        git_bin = gitlab_git if (gitlab_git and Path(gitlab_git).is_file()) else "git"
        mr_ref = subprocess.check_output(
            [git_bin, "-C", repo_dir, "ls-remote", "origin", f"refs/merge-requests/{iid}/head"],
            cwd=repo_dir,
            text=True,
            timeout=30,
        ).strip()
        if not mr_ref:
            print(json.dumps({"error": f"API error: {api_err}; MR ref not found"}), file=sys.stderr)
            sys.exit(2)
        head_sha = mr_ref.split()[0]
        heads_out = subprocess.check_output(
            [git_bin, "-C", repo_dir, "ls-remote", "--heads", "origin"],
            cwd=repo_dir,
            text=True,
            timeout=30,
        )
        source_branch = ""
        for line in heads_out.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == head_sha and parts[1].startswith("refs/heads/"):
                source_branch = parts[1][len("refs/heads/"):]
                break
        print(json.dumps({
            "iid": iid,
            "title": f"MR !{iid}",
            "source_branch": source_branch,
            "target_branch": "master",
            "head_sha": head_sha,
            "web_url": f"https://{host}/{project}/-/merge_requests/{iid}",
            "state": "opened",
            "description": "",
            "author": "",
        }, ensure_ascii=False))
        sys.exit(0)

elif mode == "list":
    author = sys.argv[7]
    limit = int(sys.argv[8])
    qs = f"state=opened&order_by=updated_at&sort=desc&per_page={limit}"
    if author:
        qs += "&author_username=" + urllib.parse.quote(author, safe="")
    items = api_get(f"/projects/{encoded_project}/merge_requests?{qs}")
    print(json.dumps([to_meta(item) for item in items], ensure_ascii=False))
    sys.exit(0)
"""


_REMOTE_SYNC_WORKTREE_SCRIPT = r"""
import fcntl, json, shutil, subprocess, sys, time
from pathlib import Path

repo_dir = Path(sys.argv[1])
reviews_root = Path(sys.argv[2])
gitlab_git = sys.argv[3]
iid = int(sys.argv[4])
source_branch = sys.argv[5]
target_branch = sys.argv[6]
expected_sha = sys.argv[7]
custom_root_arg = sys.argv[8] if len(sys.argv) > 8 else ""
custom_repo_arg = sys.argv[9] if len(sys.argv) > 9 else ""

git_bin = gitlab_git if (gitlab_git and Path(gitlab_git).is_file()) else "git"
reviews_root.mkdir(parents=True, exist_ok=True)
lock_file = reviews_root / ".git-fetch.lock"

def run(cmd, cwd=None, check=True):
    res = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, timeout=180)
    if check and res.returncode != 0:
        raise RuntimeError(f"cmd failed ({res.returncode}): {' '.join(cmd)}\n{res.stderr.strip()}")
    return res.stdout.strip()

use_custom = False
if custom_repo_arg:
    cand_repo = Path(custom_repo_arg)
    if cand_repo.is_dir() and (cand_repo / ".git").exists():
        use_custom = True

if use_custom:
    wt_dir = Path(custom_repo_arg)
    review_dir = Path(custom_root_arg) if custom_root_arg else wt_dir.parent
    artifacts_dir = review_dir / ".mr-loop"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    fetch_cwd = str(wt_dir)
else:
    review_dir = reviews_root / f"mr-{iid}"
    review_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir = review_dir
    wt_dir = review_dir / "repo"
    fetch_cwd = str(repo_dir)

mr_ref_local = f"refs/remotes/origin/auto-loop-mr-{iid}"
branch_ref_local = f"refs/remotes/origin/auto-loop-branch-{iid}"
target_ref_local = f"refs/remotes/origin/{target_branch}"

head_sha = ""
branch_sha = ""

with open(lock_file, "w") as lf:
    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)

    attempts = 5 if expected_sha else 1
    for attempt in range(attempts):
        refspecs = [
            f"+refs/merge-requests/{iid}/head:{mr_ref_local}",
            f"+refs/heads/{target_branch}:{target_ref_local}",
        ]
        if source_branch:
            refspecs.append(f"+refs/heads/{source_branch}:{branch_ref_local}")
        run([git_bin, "fetch", "--no-tags", "origin", *refspecs], cwd=fetch_cwd)
        head_sha = run(["git", "rev-parse", mr_ref_local], cwd=fetch_cwd)
        branch_sha = (
            run(["git", "rev-parse", branch_ref_local], cwd=fetch_cwd)
            if source_branch
            else head_sha
        )
        if not expected_sha or (head_sha == expected_sha and branch_sha == expected_sha):
            break
        if attempt + 1 < attempts:
            time.sleep(2)

    if expected_sha and (head_sha != expected_sha or branch_sha != expected_sha):
        print(json.dumps({
            "error": "sha_mismatch",
            "expected_sha": expected_sha,
            "mr_head_sha": head_sha,
            "branch_sha": branch_sha,
        }))
        sys.exit(3)

    base_sha = run(["git", "merge-base", target_ref_local, head_sha], cwd=fetch_cwd)

    if use_custom:
        dirty = run(["git", "status", "--porcelain"], cwd=str(wt_dir))
        if dirty:
            print(json.dumps({
                "error": "remote_dirty_worktree",
                "repo_dir": str(wt_dir),
                "dirty": dirty[:500],
            }))
            sys.exit(5)
        cur_head = run(["git", "rev-parse", "HEAD"], cwd=str(wt_dir))
        if cur_head != head_sha:
            run(["git", "checkout", "--detach", head_sha], cwd=str(wt_dir))
    else:
        if wt_dir.exists() and (wt_dir / ".git").exists():
            run(["git", "checkout", "--detach", "--force", head_sha], cwd=str(wt_dir))
            run(["git", "reset", "--hard", head_sha], cwd=str(wt_dir))
            run(["git", "clean", "-fdx"], cwd=str(wt_dir))
        else:
            if wt_dir.exists():
                shutil.rmtree(wt_dir)
            run(["git", "worktree", "prune"], cwd=str(repo_dir))
            run(["git", "worktree", "add", "--detach", "--force", str(wt_dir), head_sha], cwd=str(repo_dir))

    wt_head = run(["git", "rev-parse", "HEAD"], cwd=str(wt_dir))
    if wt_head != head_sha:
        print(json.dumps({
            "error": "worktree_head_mismatch",
            "expected_sha": head_sha,
            "worktree_head": wt_head,
        }))
        sys.exit(4)

print(json.dumps({
    "review_dir": str(review_dir),
    "artifacts_dir": str(artifacts_dir),
    "repo_dir": str(wt_dir),
    "head_sha": head_sha,
    "base_sha": base_sha,
    "branch_sha": branch_sha,
    "from_mr_description": use_custom,
}))
"""


_REMOTE_POLL_JOB_SCRIPT = r"""
import json, os, sys
from pathlib import Path

pid_file = Path(sys.argv[1])
exit_file = Path(sys.argv[2])
log_file = Path(sys.argv[3])
offset = max(0, int(sys.argv[4]))
max_bytes = max(1024, int(sys.argv[5]))

def read_exit():
    if not exit_file.is_file():
        return None
    raw = exit_file.read_text(encoding="utf-8", errors="replace").strip()
    try:
        return int(raw)
    except ValueError:
        return None

def is_alive():
    if not pid_file.is_file():
        return False
    raw = pid_file.read_text(encoding="utf-8", errors="replace").strip()
    if not raw.isdigit():
        return False
    pid = int(raw)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

exit_code = read_exit()
alive = False if exit_code is not None else is_alive()
if exit_code is None and not alive:
    exit_code = read_exit()

chunk = ""
new_offset = offset
has_more = False
if log_file.is_file():
    size = log_file.stat().st_size
    if offset < size:
        with open(log_file, "rb") as f:
            f.seek(offset)
            data = f.read(max_bytes)
        new_offset = offset + len(data)
        has_more = new_offset < size
        chunk = data.decode("utf-8", errors="replace")
    else:
        new_offset = size

print(json.dumps({
    "alive": alive,
    "exit_code": exit_code,
    "offset": new_offset,
    "has_more": has_more,
    "chunk": chunk,
}, ensure_ascii=False))
"""


class SSHReviewClient:
    """Runs MR metadata lookup, worktree sync, and detached auto-reconnecting Codex over SSH."""

    _POLL_INTERVAL_SECONDS = 4.0
    _RETRY_BACKOFFS = (2.0, 4.0, 6.0, 10.0)

    def __init__(self, config: LoopConfig):
        self.config = config
        if not config.remote_host:
            raise ReviewerError("SSH 模式需要配置 remote_host")

    def _ssh_base_cmd(self) -> list[str]:
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=6",
            self.config.remote_host,
        ]

    def _run_ssh_cmd(
        self,
        remote_cmd: str,
        *,
        input_text: str | None = None,
        timeout: int | None = None,
        retries: int = 4,
    ) -> subprocess.CompletedProcess[str]:
        effective_timeout = timeout or self.config.ssh_timeout
        last_proc: subprocess.CompletedProcess[str] | None = None
        for attempt in range(retries + 1):
            try:
                proc = subprocess.run(
                    self._ssh_base_cmd() + [remote_cmd],
                    input=input_text,
                    text=True,
                    capture_output=True,
                    timeout=effective_timeout,
                )
            except subprocess.TimeoutExpired as exc:
                if attempt < retries:
                    time.sleep(self._RETRY_BACKOFFS[min(attempt, len(self._RETRY_BACKOFFS) - 1)])
                    continue
                raise ReviewerError(
                    f"SSH 连接远端主机 {self.config.remote_host} 超时（重试 {retries + 1} 次仍未恢复）"
                ) from exc

            # Exit 255 = OpenSSH transport / network disconnect (e.g. VPN switch)
            if proc.returncode == 255 and attempt < retries:
                last_proc = proc
                time.sleep(self._RETRY_BACKOFFS[min(attempt, len(self._RETRY_BACKOFFS) - 1)])
                continue
            return proc

        assert last_proc is not None
        return last_proc

    def _run_remote_python(
        self,
        script: str,
        args: list[str],
        *,
        timeout: int | None = None,
        retries: int = 4,
    ) -> subprocess.CompletedProcess[str]:
        remote_cmd = "python3 - " + " ".join(shlex.quote(a) for a in args)
        return self._run_ssh_cmd(remote_cmd, input_text=script, timeout=timeout, retries=retries)

    def fetch_mr_meta(self, iid: int) -> MrMeta:
        res = self._run_remote_python(
            _REMOTE_GITLAB_MR_SCRIPT,
            [
                "get",
                self.config.gitlab_host,
                self.config.gitlab_project,
                self.config.remote_gitlab_token_path,
                self.config.remote_repo_dir,
                self.config.remote_gitlab_git_bin,
                str(iid),
            ],
            timeout=max(self.config.ssh_timeout, 60),
        )
        if res.returncode != 0:
            raise ReviewerError(
                f"无法从远端主机 {self.config.remote_host} 获取 MR !{iid} 元数据 (exit {res.returncode}): "
                f"{res.stderr.strip() or res.stdout.strip()}"
            )
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            raise ReviewerError(f"远端返回的 MR !{iid} 元数据不是合法 JSON: {res.stdout[:300]}") from exc
        return MrMeta.from_dict(data)

    def list_open_mrs(self, author: str = "", limit: int = 20) -> list[MrMeta]:
        res = self._run_remote_python(
            _REMOTE_GITLAB_MR_SCRIPT,
            [
                "list",
                self.config.gitlab_host,
                self.config.gitlab_project,
                self.config.remote_gitlab_token_path,
                self.config.remote_repo_dir,
                self.config.remote_gitlab_git_bin,
                author,
                str(limit),
            ],
            timeout=max(self.config.ssh_timeout, 60),
        )
        if res.returncode != 0:
            raise ReviewerError(
                f"无法列出 GitLab MR (exit {res.returncode}): {res.stderr.strip() or res.stdout.strip()}"
            )
        return [MrMeta.from_dict(item) for item in json.loads(res.stdout)]

    def sync_review_worktree(self, meta: MrMeta, expected_sha: str | None = None) -> SyncResult:
        custom_root, custom_repo = extract_review_paths_from_description(
            meta.description, self.config.remote_workdir
        )
        res = self._run_remote_python(
            _REMOTE_SYNC_WORKTREE_SCRIPT,
            [
                self.config.remote_repo_dir,
                self.config.remote_reviews_root,
                self.config.remote_gitlab_git_bin,
                str(meta.iid),
                meta.source_branch,
                meta.target_branch or "master",
                expected_sha or "",
                custom_root,
                custom_repo,
            ],
            timeout=240,
        )
        if res.returncode == 5:
            detail = res.stdout.strip() or res.stderr.strip()
            raise ReviewerBlockedError(f"远端 review 目录存在未提交改动，已中止以免覆盖: {detail}")
        if res.returncode in (3, 4):
            detail = res.stdout.strip() or res.stderr.strip()
            raise ReviewerBlockedError(f"远端 review 目录同步 SHA 不一致: {detail}")
        if res.returncode != 0:
            raise ReviewerError(
                f"远端 review 目录同步失败 (exit {res.returncode}): {res.stderr.strip() or res.stdout.strip()}"
            )
        data = json.loads(res.stdout)
        return SyncResult(
            review_dir=data["review_dir"],
            artifacts_dir=data["artifacts_dir"],
            repo_dir=data["repo_dir"],
            head_sha=data["head_sha"],
            base_sha=data["base_sha"],
            branch_sha=data["branch_sha"],
            from_mr_description=bool(data.get("from_mr_description", False)),
        )

    def run_cx_review(
        self,
        meta: MrMeta,
        round_num: int,
        sync: SyncResult,
        *,
        extra_instructions: str = "",
        prev_reviewed_sha: str = "",
        prev_issues: list[ReviewIssue] | None = None,
        review_kind: str = "full",
        effort_override: str = "",
        artifact_tag: str = "",
        deferred_issues: list[dict[str, Any]] | None = None,
        on_output_line: Callable[[str], None] | None = None,
    ) -> tuple[ReviewResult, str, str]:
        prompt = build_review_prompt(
            meta=meta,
            round_num=round_num,
            repo_dir=sync.repo_dir,
            head_sha=sync.head_sha,
            base_sha=sync.base_sha,
            fail_on=self.config.fail_on,
            extra_instructions=extra_instructions or self.config.review_extra_instructions,
            prev_reviewed_sha=prev_reviewed_sha,
            prev_issues=prev_issues,
            review_kind=review_kind,
            deferred_issues=deferred_issues,
        )
        schema_b64 = base64.b64encode(
            json.dumps(REVIEW_JSON_SCHEMA, ensure_ascii=False, indent=2).encode("utf-8")
        ).decode("ascii")

        round_prefix = f"round-{round_num}-{artifact_tag}" if artifact_tag else f"round-{round_num}"
        job_prefix = f"{round_prefix}-{int(time.time())}-{os.getpid()}"
        schema_remote = f"{sync.artifacts_dir}/review-schema.json"
        result_remote = f"{sync.artifacts_dir}/{round_prefix}-result.json"
        prompt_remote = f"{sync.artifacts_dir}/{round_prefix}-prompt.md"
        runner_remote = f"{sync.artifacts_dir}/{job_prefix}-run.sh"
        pid_remote = f"{sync.artifacts_dir}/{job_prefix}.pid"
        exit_remote = f"{sync.artifacts_dir}/{job_prefix}.exit"
        log_remote = f"{sync.artifacts_dir}/{job_prefix}.log"

        effective_effort = effort_override or self.config.review_effort
        codex_args = [
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            self.config.review_sandbox,
            "--add-dir",
            sync.review_dir,
            "--output-schema",
            schema_remote,
            "-o",
            result_remote,
            "--color",
            "never",
        ]
        if effective_effort:
            codex_args.extend(["-c", f'model_reasoning_effort="{effective_effort}"'])
        if self.config.review_model:
            codex_args.extend(["-m", self.config.review_model])
        codex_args.append("-")

        codex_args_str = " ".join(shlex.quote(arg) for arg in codex_args)
        codex_bin_q = shlex.quote(self.config.remote_codex_bin or "codex")
        workdir_q = shlex.quote(self.config.remote_workdir or sync.repo_dir)
        artifacts_dir_q = shlex.quote(sync.artifacts_dir)
        schema_q = shlex.quote(schema_remote)
        result_q = shlex.quote(result_remote)
        prompt_q = shlex.quote(prompt_remote)
        runner_q = shlex.quote(runner_remote)
        pid_q = shlex.quote(pid_remote)
        exit_q = shlex.quote(exit_remote)
        log_q = shlex.quote(log_remote)

        runner_lines = [
            "#!/usr/bin/env bash",
            "set -uo pipefail",
            'export PATH="$HOME/.local/bin:$PATH"',
            f"echo $$ > {pid_q}",
            f"rm -f {exit_q} {shlex.quote(exit_remote + '.tmp')} {result_q}",
            f": > {log_q}",
            f"cd {workdir_q}",
        ]
        if self.config.remote_proxy:
            proxy_q = shlex.quote(self.config.remote_proxy)
            runner_lines.append(f"export http_proxy={proxy_q}")
            runner_lines.append(f"export https_proxy={proxy_q}")
        runner_lines.extend(
            [
                f"CODEX_BIN={codex_bin_q}",
                'if [ ! -x "$CODEX_BIN" ]; then CODEX_BIN="codex"; fi',
                "set +e",
                f'"$CODEX_BIN" {codex_args_str} < {prompt_q} > {log_q} 2>&1',
                "rc=$?",
                f"printf '%s\\n' \"$rc\" > {shlex.quote(exit_remote + '.tmp')}",
                f"mv -f {shlex.quote(exit_remote + '.tmp')} {exit_q}",
            ]
        )
        runner_b64 = base64.b64encode(("\n".join(runner_lines) + "\n").encode("utf-8")).decode("ascii")

        # Detached idempotent launcher: survives local SSH disconnect / VPN switches
        launch_shell = "\n".join(
            [
                "set -euo pipefail",
                f"mkdir -p {artifacts_dir_q}",
                f"if [ -f {exit_q} ]; then echo ALREADY_DONE; exit 0; fi",
                f"if [ -f {pid_q} ]; then",
                f"  OLD_PID=$(cat {pid_q} 2>/dev/null || true)",
                '  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then',
                '    echo "ALREADY_RUNNING $OLD_PID"',
                "    exit 0",
                "  fi",
                "fi",
                f"printf '%s' {shlex.quote(schema_b64)} | base64 -d > {schema_q}",
                f"cat > {prompt_q}",
                f"printf '%s' {shlex.quote(runner_b64)} | base64 -d > {runner_q}",
                f"chmod +x {runner_q}",
                "if command -v setsid >/dev/null 2>&1; then",
                f"  nohup setsid bash {runner_q} </dev/null >/dev/null 2>&1 &",
                "else",
                f"  nohup bash {runner_q} </dev/null >/dev/null 2>&1 &",
                "fi",
                "for _i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do",
                f"  if [ -f {pid_q} ] || [ -f {exit_q} ]; then break; fi",
                "  sleep 0.1",
                "done",
                f"echo STARTED $(cat {pid_q} 2>/dev/null || echo 0)",
            ]
        )

        t0 = time.monotonic()
        launch_proc = self._run_ssh_cmd(
            launch_shell,
            input_text=prompt,
            timeout=max(self.config.ssh_timeout, 60),
            retries=4,
        )
        if launch_proc.returncode != 0:
            raise ReviewerError(
                f"远端 Codex review 启动失败 (exit {launch_proc.returncode}): "
                f"{launch_proc.stderr.strip() or launch_proc.stdout.strip()}"
            )

        output_lines: list[str] = []
        partial_line = ""
        log_offset = 0
        exit_code: int | None = None
        disconnected = False
        disconnect_attempts = 0
        missing_proc_grace = 0

        def _emit_line(line: str) -> None:
            output_lines.append(line)
            if on_output_line:
                try:
                    on_output_line(line)
                except Exception:
                    pass

        def _consume_chunk(chunk: str) -> None:
            nonlocal partial_line
            if not chunk:
                return
            combined_chunk = partial_line + chunk
            parts = combined_chunk.splitlines(keepends=True)
            partial_line = ""
            for part in parts:
                if part.endswith("\n") or part.endswith("\r"):
                    _emit_line(part.rstrip("\r\n"))
                else:
                    partial_line = part

        while True:
            elapsed = time.monotonic() - t0
            if elapsed > self.config.review_timeout:
                try:
                    kill_cmd = (
                        f"if [ -f {pid_q} ]; then "
                        f"P=$(cat {pid_q} 2>/dev/null || true); "
                        f'[ -n "$P" ] && (kill -TERM -- -"$P" 2>/dev/null || kill -TERM "$P" 2>/dev/null || true); '
                        f"fi"
                    )
                    self._run_ssh_cmd(kill_cmd, timeout=15, retries=0)
                except Exception:
                    pass
                raise ReviewerError(
                    f"远端 Codex review 超时（>{self.config.review_timeout}s），MR !{meta.iid} R{round_num}"
                )

            try:
                poll_proc = self._run_remote_python(
                    _REMOTE_POLL_JOB_SCRIPT,
                    [pid_remote, exit_remote, log_remote, str(log_offset), "131072"],
                    timeout=min(max(self.config.ssh_timeout, 30), 60),
                    retries=0,
                )
            except ReviewerError:
                poll_proc = None

            if poll_proc is None or poll_proc.returncode == 255:
                disconnect_attempts += 1
                if not disconnected:
                    disconnected = True
                    _emit_line(
                        f"[mr-loop] SSH 连接波动（可能是切换 VPN/网络），远端任务仍在 {self.config.remote_host} 后台运行，自动重连中..."
                    )
                backoff = self._RETRY_BACKOFFS[min(disconnect_attempts - 1, len(self._RETRY_BACKOFFS) - 1)]
                time.sleep(backoff)
                continue

            if poll_proc.returncode != 0:
                raise ReviewerError(
                    f"轮询远端 Codex 状态失败 (exit {poll_proc.returncode}): "
                    f"{poll_proc.stderr.strip() or poll_proc.stdout.strip()}"
                )

            try:
                poll_data = json.loads(poll_proc.stdout)
            except json.JSONDecodeError as exc:
                raise ReviewerError(f"远端轮询返回非法 JSON: {poll_proc.stdout[:300]}") from exc

            if disconnected:
                disconnected = False
                disconnect_attempts = 0
                _emit_line(f"[mr-loop] SSH 已重新连上 {self.config.remote_host}，继续同步远端 Codex 进度。")

            chunk = str(poll_data.get("chunk") or "")
            log_offset = int(poll_data.get("offset", log_offset))
            has_more = bool(poll_data.get("has_more", False))
            _consume_chunk(chunk)

            if poll_data.get("exit_code") is not None:
                exit_code = int(poll_data["exit_code"])
                if has_more:
                    continue
                break

            if not poll_data.get("alive", False):
                missing_proc_grace += 1
                if missing_proc_grace >= 2:
                    raise ReviewerError(
                        f"远端 Codex 后台进程异常消失且未写入退出码（MR !{meta.iid} R{round_num}，可能被系统终止或远端重启）"
                    )
                time.sleep(min(2.0, self._POLL_INTERVAL_SECONDS))
                continue

            missing_proc_grace = 0
            if not has_more:
                time.sleep(self._POLL_INTERVAL_SECONDS)

        if partial_line:
            _emit_line(partial_line.rstrip("\r\n"))

        elapsed = time.monotonic() - t0
        combined = "\n".join(output_lines)
        raw_log = (
            f"=== Remote ({self.config.remote_host}) Codex review MR !{meta.iid} Round {round_num} "
            f"({elapsed:.1f}s, exit={exit_code}) ===\n{combined}\n"
        )
        if exit_code != 0:
            raise ReviewerError(
                f"远端 Codex review 执行失败 (exit {exit_code})。输出尾部: {combined.strip()[-500:]}"
            )

        read_proc = self._run_ssh_cmd(
            f"cat {result_q}",
            timeout=self.config.ssh_timeout,
            retries=4,
        )
        if read_proc.returncode != 0 or not read_proc.stdout.strip():
            raise ReviewerError(f"无法读取远端 review 结果文件 {result_remote}: {read_proc.stderr.strip()}")

        try:
            parsed = json.loads(read_proc.stdout)
        except json.JSONDecodeError as exc:
            raise ReviewerError(f"远端 Codex 输出不是合法 JSON ({result_remote}): {read_proc.stdout[:400]}") from exc

        result = _validate_review_result(ReviewResult.from_dict(parsed), sync, self.config.fail_on)
        return result, raw_log, result_remote

    def write_review_markdown(self, remote_path: str, content: str) -> None:
        b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        self._run_ssh_cmd(
            f"printf '%s' {shlex.quote(b64)} | base64 -d > {shlex.quote(remote_path)}",
            timeout=self.config.ssh_timeout,
            retries=3,
        )


def create_review_client(config: LoopConfig) -> LocalReviewClient | SSHReviewClient:
    if config.review_mode == "ssh":
        return SSHReviewClient(config)
    return LocalReviewClient(config)
