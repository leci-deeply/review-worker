from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SEVERITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

PIPELINE_NODES: list[tuple[str, str]] = [
    ("FETCH_META", "获取元数据"),
    ("PREPARE_LOCAL", "本地工作区"),
    ("D1_SYNC", "同步审查区"),
    ("D1_REVIEW", "Codex 审查"),
    ("JUDGE", "裁决"),
    ("LOCAL_FIX", "自动修复"),
]

# Strict JSON Schema compatible with OpenAI / Codex `--output-schema`
REVIEW_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "verdict",
        "reviewed_sha",
        "summary",
        "issues",
        "checks_run",
        "blocked_reason",
    ],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["PASS", "FAIL", "BLOCKED"],
        },
        "reviewed_sha": {
            "type": "string",
            "description": "Full 40-char git commit SHA that was actually reviewed.",
        },
        "summary": {
            "type": "string",
            "description": "Concise Chinese summary of the review findings.",
        },
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "id",
                    "severity",
                    "file",
                    "line",
                    "title",
                    "detail",
                    "suggestion",
                    "needs_human_decision",
                ],
                "properties": {
                    "id": {"type": "string"},
                    "severity": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "suggestion": {"type": "string"},
                    "needs_human_decision": {"type": "boolean"},
                },
            },
        },
        "checks_run": {
            "type": "array",
            "items": {"type": "string"},
        },
        "blocked_reason": {
            "type": "string",
        },
    },
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_event_id() -> str:
    return f"evt-{uuid.uuid4().hex[:10]}"


def default_pipeline_nodes() -> list[dict[str, Any]]:
    return [
        {"id": nid, "label": label, "status": "pending", "detail": "", "updated_at": ""}
        for nid, label in PIPELINE_NODES
    ]


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class MrMeta:
    iid: int
    title: str
    source_branch: str
    target_branch: str
    head_sha: str
    web_url: str = ""
    state: str = "opened"
    description: str = ""
    author: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MrMeta":
        return cls(
            iid=int(data["iid"]),
            title=str(data.get("title", "")),
            source_branch=str(data.get("source_branch", "")),
            target_branch=str(data.get("target_branch", "master")),
            head_sha=str(data.get("head_sha", "")),
            web_url=str(data.get("web_url", "")),
            state=str(data.get("state", "opened")),
            description=str(data.get("description", "")),
            author=str(data.get("author", "")),
        )


@dataclass
class ReviewIssue:
    id: str
    severity: str
    file: str
    line: int
    title: str
    detail: str
    suggestion: str
    needs_human_decision: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReviewIssue":
        return cls(
            id=str(data.get("id", "")),
            severity=str(data.get("severity", "P2")).upper(),
            file=str(data.get("file", "")),
            line=int(data.get("line", 0) or 0),
            title=str(data.get("title", "")),
            detail=str(data.get("detail", "")),
            suggestion=str(data.get("suggestion", "")),
            needs_human_decision=bool(data.get("needs_human_decision", False)),
        )


@dataclass
class ReviewResult:
    verdict: str  # PASS | FAIL | BLOCKED
    reviewed_sha: str
    summary: str
    issues: list[ReviewIssue] = field(default_factory=list)
    checks_run: list[str] = field(default_factory=list)
    blocked_reason: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReviewResult":
        return cls(
            verdict=str(data.get("verdict", "BLOCKED")).upper(),
            reviewed_sha=str(data.get("reviewed_sha", "")).strip(),
            summary=str(data.get("summary", "")).strip(),
            issues=[ReviewIssue.from_dict(item) for item in data.get("issues", [])],
            checks_run=[str(c) for c in data.get("checks_run", [])],
            blocked_reason=str(data.get("blocked_reason", "")).strip(),
        )

    def blocking_issues(self, fail_on: list[str]) -> list[ReviewIssue]:
        allowed = {s.upper() for s in fail_on}
        return [i for i in self.issues if i.severity.upper() in allowed]

    def severity_counts(self) -> dict[str, int]:
        counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
        for issue in self.issues:
            sev = issue.severity.upper()
            if sev in counts:
                counts[sev] += 1
        return counts

    def fingerprint(self, fail_on: list[str]) -> list[str]:
        items = []
        for i in self.blocking_issues(fail_on):
            norm_title = " ".join(i.title.lower().split())
            items.append(f"{i.severity}|{i.file}|{norm_title}")
        return sorted(items)


@dataclass
class RoundRecord:
    round_num: int
    started_at: str
    head_sha_before: str
    base_sha: str = ""
    finished_at: str = ""
    review_verdict: str = ""
    review_tier: str = ""
    review_summary: str = ""
    severity_counts: dict[str, int] = field(default_factory=dict)
    blocking_fingerprint: list[str] = field(default_factory=list)
    review_result_path: str = ""
    review_report_path: str = ""
    d1_review_dir: str = ""
    fixer_tool: str = ""
    fixer_session_id: str = ""
    head_sha_after: str = ""
    fix_summary: str = ""
    outcome: str = ""  # PASSED | FIXED | BLOCKED | OSCILLATION | MAX_ROUNDS | ERROR | STOPPED
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RoundRecord":
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in data.items() if k in valid})


@dataclass
class MrRunState:
    mr_iid: int
    title: str = ""
    source_branch: str = ""
    target_branch: str = "master"
    web_url: str = ""
    author: str = ""
    description: str = ""
    local_worktree: str = ""
    d1_review_dir: str = ""
    fixer_tool: str = "agy"
    fixer_session_id: str = ""
    status: str = "QUEUED"  # QUEUED | RUNNING | PASSED | BLOCKED | MAX_ROUNDS | FAILED | STOPPED
    phase: str = "INIT"  # INIT | SYNCING | REVIEWING | FIXING | DONE
    current_round: int = 0
    max_rounds: int = 5
    current_sha: str = ""
    last_verdict: str = ""
    last_counts: dict[str, int] = field(default_factory=lambda: {"P0": 0, "P1": 0, "P2": 0, "P3": 0})
    stop_reason: str = ""
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    nodes: list[dict[str, Any]] = field(default_factory=default_pipeline_nodes)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    queued_messages: list[str] = field(default_factory=list)
    deferred_issues: list[dict[str, Any]] = field(default_factory=list)
    last_full_high_sha: str = ""
    extra_full_audits_used: int = 0
    merged: bool = False
    merged_at: str = ""
    rounds: list[RoundRecord] = field(default_factory=list)

    def reset_nodes_for_round(self, keep_init_done: bool = False) -> None:
        self.nodes = default_pipeline_nodes()
        if keep_init_done:
            now = utc_now_iso()
            for node in self.nodes:
                if node["id"] in ("FETCH_META", "PREPARE_LOCAL"):
                    node["status"] = "done"
                    node["updated_at"] = now

    def set_node(self, node_id: str, status: str, detail: str = "") -> None:
        if not self.nodes:
            self.nodes = default_pipeline_nodes()
        now = utc_now_iso()
        for node in self.nodes:
            if node["id"] == node_id:
                node["status"] = status
                if detail:
                    node["detail"] = detail
                node["updated_at"] = now
                return

    def append_timeline(
        self,
        *,
        role: str,
        kind: str,
        title: str,
        body: str = "",
        round_num: int = 0,
        sha: str = "",
        sha_after: str = "",
        verdict: str = "",
        counts: dict[str, int] | None = None,
        issues: list[dict[str, Any]] | None = None,
        checks_run: list[str] | None = None,
        log_ref: dict[str, Any] | None = None,
        duration_seconds: float | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": new_event_id(),
            "ts": utc_now_iso(),
            "role": role,
            "kind": kind,
            "round_num": round_num,
            "title": title,
            "body": body,
            "sha": sha,
            "sha_after": sha_after,
            "verdict": verdict,
            "counts": counts or {},
            "issues": issues or [],
            "checks_run": checks_run or [],
            "log_ref": log_ref or {},
            "duration_seconds": duration_seconds,
        }
        self.timeline.append(entry)
        return entry

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self, runs_dir: Path) -> Path:
        self.updated_at = utc_now_iso()
        path = runs_dir / f"mr-{self.mr_iid}" / "state.json"
        atomic_write_json(path, self.to_dict())
        return path

    @classmethod
    def load(cls, runs_dir: Path, mr_iid: int) -> "MrRunState | None":
        path = runs_dir / f"mr-{mr_iid}" / "state.json"
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        rounds = [RoundRecord.from_dict(r) for r in data.pop("rounds", [])]
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid}
        st = cls(**filtered, rounds=rounds)
        if not st.nodes:
            st.nodes = default_pipeline_nodes()
        return st
