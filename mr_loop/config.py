from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PACKAGE_ROOT / "config.json"


@dataclass
class LoopConfig:
    # Execution topology: "local" (single laptop/server) or "ssh" (remote review host)
    review_mode: str = "local"  # local | ssh

    # Local repository & runtime state
    local_repo: str = "."
    state_dir: str = str(PACKAGE_ROOT / "state")

    # GitLab target
    gitlab_host: str = "gitlab.com"
    gitlab_project: str = "group/project"
    gitlab_token_path: str = ""  # Optional local token file; falls back to GITLAB_TOKEN env
    default_author: str = ""  # Optional default author filter in GitLab MR picker

    # Local review mode settings (used when review_mode == "local")
    local_codex_bin: str = "codex"
    local_review_proxy: str = ""
    local_review_workdir: str = ""  # Defaults to local_repo

    # Remote SSH review mode settings (used when review_mode == "ssh")
    remote_host: str = ""
    remote_workdir: str = ""
    remote_repo_dir: str = ""
    remote_reviews_root: str = ""
    remote_proxy: str = ""
    remote_gitlab_token_path: str = ""
    remote_gitlab_git_bin: str = ""
    remote_codex_bin: str = "codex"

    # Review settings (Codex)
    review_sandbox: str = "workspace-write"  # read-only | workspace-write
    review_model: str = ""
    review_effort: str = "medium"  # low | medium | high (used for incremental targeted rounds)
    r1_full_high_enabled: bool = True  # Run high-effort full audit upfront on R1 (unless tiny MR)
    final_full_audit_enabled: bool = True  # Run supplementary high-effort full audit if needed before PASSED
    final_audit_effort: str = "high"  # low | medium | high
    max_extra_full_audits: int = 1  # Hard cap on supplementary full audits per MR
    review_extra_instructions: str = ""
    fail_on: list[str] = field(default_factory=lambda: ["P0", "P1", "P2"])

    # Independent Arbiter AI settings (triages P2s with hard P0/P1 guardrails)
    arbiter_enabled: bool = True
    arbiter_tool: str = "agy"  # agy | claude | codex
    arbiter_effort: str = "low"  # low | medium | high
    arbiter_timeout: int = 240

    # Fixer settings (agy | claude | codex | cz)
    fixer: str = "claude"
    fixer_model: str = ""
    fixer_effort: str = "medium"  # "" | low | medium | high
    reuse_fix_session: bool = True
    unsafe_skip_permissions: bool = False
    claude_settings_path: str = ""  # Optional custom Claude settings JSON (e.g. for custom endpoints)

    # Loop & concurrency
    max_rounds: int = 5
    max_workers: int = 3
    review_timeout: int = 1800
    fix_timeout: int = 1800
    ssh_timeout: int = 60

    # Optional Feishu notifications via lark-cli
    feishu_notify_enabled: bool = False
    feishu_cli: str = ""
    feishu_recipient: str = ""
    feishu_workbench_url: str = "http://127.0.0.1:18890/"

    @classmethod
    def load(cls, path: Path | None = None) -> "LoopConfig":
        cfg_path = path or Path(os.environ.get("MR_LOOP_CONFIG", str(DEFAULT_CONFIG_PATH)))
        raw: dict[str, Any] = {}
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))

        normalized = dict(raw)
        if "review_mode" not in normalized and normalized.get("remote_host"):
            normalized["review_mode"] = "ssh"

        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in normalized.items() if k in valid_fields}
        cfg = cls(**filtered)
        if env_state := os.environ.get("MR_LOOP_STATE_DIR"):
            cfg.state_dir = env_state
        if env_repo := os.environ.get("MR_LOOP_LOCAL_REPO"):
            cfg.local_repo = env_repo
        return cfg

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def state_path(self) -> Path:
        return Path(self.state_dir).expanduser()

    @property
    def runs_path(self) -> Path:
        return self.state_path / "runs"

    @property
    def batches_path(self) -> Path:
        return self.state_path / "batches"

    @property
    def worktrees_path(self) -> Path:
        return self.state_path / "worktrees"

    @property
    def local_review_root(self) -> Path:
        return self.state_path / "reviews"

    @property
    def reviewer_label(self) -> str:
        if self.review_mode == "ssh" and self.remote_host:
            return f"{self.remote_host} cx"
        return "本地 Codex"
