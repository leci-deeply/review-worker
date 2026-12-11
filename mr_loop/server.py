from __future__ import annotations

import copy
import json
import mimetypes
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import DEFAULT_CONFIG_PATH, LoopConfig
from .feishu import send_feishu_text
from .models import MrMeta, MrRunState, atomic_write_json, default_pipeline_nodes, utc_now_iso
from .orchestrator import MrTarget, run_mr_loop
from .reviewer import ReviewerError, create_review_client

WEB_DIR = Path(__file__).resolve().parent / "web"
_MR_URL_RE = re.compile(r"/merge_requests/([1-9][0-9]*)(?:[/?#].*)?$")


def parse_mr_inputs(raw_items: list[Any]) -> list[int]:
    iids: list[int] = []
    seen: set[int] = set()
    for item in raw_items:
        text = str(item or "").strip()
        if not text:
            continue
        for token in re.split(r"[\s,;，；]+", text):
            tok = token.strip()
            if not tok:
                continue
            iid: int | None = None
            if tok.startswith("!"):
                tok = tok[1:]
            if tok.isdigit():
                iid = int(tok)
            else:
                m = _MR_URL_RE.search(tok)
                if m:
                    iid = int(m.group(1))
            if iid and iid not in seen:
                seen.add(iid)
                iids.append(iid)
    return iids


class EventBroker:
    """Thread-safe pub/sub broker for Server-Sent Events (SSE)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[queue.Queue[tuple[str, dict[str, Any]]]] = []

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=256)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait((event_type, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((event_type, payload))
                except queue.Empty:
                    pass


class WorkbenchManager:
    """Coordinates live GitLab MR discovery, concurrent MR loops, and user messages."""

    def __init__(self, config: LoopConfig) -> None:
        self.config = config
        self.broker = EventBroker()
        self._lock = threading.RLock()
        self._active_mrs: set[int] = set()
        self._queued_msgs: dict[int, list[str]] = {}
        self._gitlab_cache: dict[int, MrMeta] = {}
        self._gitlab_cache_ts: float = 0.0
        self._gitlab_last_error: str = ""
        self._gitlab_author_filter: str = config.default_author
        self._pool = ThreadPoolExecutor(max_workers=max(1, min(config.max_workers, 8)))
        self._reconcile_stale_running_states()

    def _reconcile_stale_running_states(self) -> None:
        """If previous server crashed while MRs were RUNNING/QUEUED, mark them STOPPED."""
        if not self.config.runs_path.is_dir():
            return
        for state_file in self.config.runs_path.glob("mr-*/state.json"):
            iid_str = state_file.parent.name.removeprefix("mr-")
            if not iid_str.isdigit():
                continue
            st = MrRunState.load(self.config.runs_path, int(iid_str))
            if st and st.status in ("RUNNING", "QUEUED"):
                st.status = "STOPPED"
                st.phase = "DONE"
                st.stop_reason = "上次服务重启前未完成，已自动置为停止（可随时续跑）"
                st.save(self.config.runs_path)

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            return {
                "review_mode": self.config.review_mode,
                "fixer": self.config.fixer,
                "fixer_effort": self.config.fixer_effort,
                "max_workers": self.config.max_workers,
                "max_rounds": self.config.max_rounds,
                "reuse_fix_session": self.config.reuse_fix_session,
                "unsafe_skip_permissions": self.config.unsafe_skip_permissions,
                "review_sandbox": self.config.review_sandbox,
                "review_effort": self.config.review_effort,
                "r1_full_high_enabled": self.config.r1_full_high_enabled,
                "final_full_audit_enabled": self.config.final_full_audit_enabled,
                "final_audit_effort": self.config.final_audit_effort,
                "max_extra_full_audits": self.config.max_extra_full_audits,
                "arbiter_enabled": self.config.arbiter_enabled,
                "arbiter_tool": self.config.arbiter_tool,
                "feishu_notify_enabled": self.config.feishu_notify_enabled,
                "fail_on": self.config.fail_on,
                "local_repo": self.config.local_repo,
                "remote_host": self.config.remote_host,
                "reviewer_label": self.config.reviewer_label,
                "default_author": self._gitlab_author_filter,
            }

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "review_mode" in patch and patch["review_mode"] in ("local", "ssh"):
                self.config.review_mode = patch["review_mode"]
            if "fixer" in patch and patch["fixer"] in ("agy", "claude", "codex", "cz"):
                self.config.fixer = patch["fixer"]
            if "fixer_effort" in patch and patch["fixer_effort"] in ("", "low", "medium", "high"):
                self.config.fixer_effort = patch["fixer_effort"]
            if "max_rounds" in patch:
                self.config.max_rounds = max(1, min(int(patch["max_rounds"]), 15))
            if "max_workers" in patch:
                new_workers = max(1, min(int(patch["max_workers"]), 8))
                if new_workers != self.config.max_workers:
                    self.config.max_workers = new_workers
                    self._pool = ThreadPoolExecutor(max_workers=new_workers)
            if "reuse_fix_session" in patch:
                self.config.reuse_fix_session = bool(patch["reuse_fix_session"])
            if "unsafe_skip_permissions" in patch:
                self.config.unsafe_skip_permissions = bool(patch["unsafe_skip_permissions"])
            if "review_sandbox" in patch and patch["review_sandbox"] in ("read-only", "workspace-write"):
                self.config.review_sandbox = patch["review_sandbox"]
            if "review_effort" in patch and patch["review_effort"] in ("low", "medium", "high"):
                self.config.review_effort = patch["review_effort"]
            if "r1_full_high_enabled" in patch:
                self.config.r1_full_high_enabled = bool(patch["r1_full_high_enabled"])
            if "final_full_audit_enabled" in patch:
                self.config.final_full_audit_enabled = bool(patch["final_full_audit_enabled"])
            if "final_audit_effort" in patch and patch["final_audit_effort"] in ("low", "medium", "high"):
                self.config.final_audit_effort = patch["final_audit_effort"]
            if "max_extra_full_audits" in patch:
                self.config.max_extra_full_audits = max(0, min(int(patch["max_extra_full_audits"]), 3))
            if "arbiter_enabled" in patch:
                self.config.arbiter_enabled = bool(patch["arbiter_enabled"])
            if "arbiter_tool" in patch and patch["arbiter_tool"] in ("agy", "claude", "codex"):
                self.config.arbiter_tool = patch["arbiter_tool"]
            if "feishu_notify_enabled" in patch:
                self.config.feishu_notify_enabled = bool(patch["feishu_notify_enabled"])
            if "default_author" in patch:
                self._gitlab_author_filter = str(patch["default_author"] or "").strip()
                self.config.default_author = self._gitlab_author_filter
            atomic_write_json(DEFAULT_CONFIG_PATH, self.config.to_dict())
            settings = self.get_settings()
        self.broker.publish("settings", settings)
        return settings

    def refresh_gitlab_mrs(self, *, author: str = "", limit: int = 40, force: bool = False) -> tuple[list[MrMeta], str]:
        now = time.monotonic()
        with self._lock:
            if not force and self._gitlab_cache and (now - self._gitlab_cache_ts) < 60 and author == self._gitlab_author_filter:
                return list(self._gitlab_cache.values()), self._gitlab_last_error
        try:
            client = create_review_client(self.config)
            mrs = client.list_open_mrs(author=author, limit=limit)
            with self._lock:
                self._gitlab_cache = {m.iid: m for m in mrs}
                self._gitlab_cache_ts = time.monotonic()
                self._gitlab_last_error = ""
                self._gitlab_author_filter = author
            return mrs, ""
        except Exception as exc:
            err = str(exc)
            with self._lock:
                self._gitlab_last_error = err
                return list(self._gitlab_cache.values()), err

    def _load_all_saved_states(self) -> dict[int, MrRunState]:
        result: dict[int, MrRunState] = {}
        if not self.config.runs_path.is_dir():
            return result
        for state_file in self.config.runs_path.glob("mr-*/state.json"):
            iid_str = state_file.parent.name.removeprefix("mr-")
            if iid_str.isdigit():
                st = MrRunState.load(self.config.runs_path, int(iid_str))
                if st:
                    result[st.mr_iid] = st
        return result

    def list_unified_mrs(self, *, refresh: bool = False, author: str = "", include_gitlab: bool = False) -> dict[str, Any]:
        gitlab_mrs: list[MrMeta] = []
        gitlab_err = ""
        if include_gitlab:
            gitlab_mrs, gitlab_err = self.refresh_gitlab_mrs(author=author, force=refresh)
        saved = self._load_all_saved_states()

        by_iid: dict[int, dict[str, Any]] = {}
        for m in gitlab_mrs:
            by_iid[m.iid] = {
                "mr_iid": m.iid,
                "title": m.title,
                "source_branch": m.source_branch,
                "target_branch": m.target_branch,
                "web_url": m.web_url,
                "author": m.author,
                "description": m.description,
                "current_sha": m.head_sha,
                "status": "UNSTARTED",
                "phase": "IDLE",
                "current_round": 0,
                "max_rounds": self.config.max_rounds,
                "fixer_tool": self.config.fixer,
                "fixer_session_id": "",
                "local_worktree": "",
                "d1_review_dir": "",
                "last_verdict": "",
                "last_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
                "stop_reason": "",
                "nodes": default_pipeline_nodes(),
                "queued_messages": [],
                "updated_at": "",
                "from_gitlab": True,
            }

        with self._lock:
            active_copy = set(self._active_mrs)
            queued_copy = {k: list(v) for k, v in self._queued_msgs.items()}

        for iid, st in saved.items():
            d = st.to_dict()
            d.pop("timeline", None)
            d.pop("rounds", None)
            d["from_gitlab"] = iid in by_iid
            d["is_active"] = iid in active_copy
            d["queued_messages"] = queued_copy.get(iid, st.queued_messages)
            if iid in by_iid:
                if not d.get("title"):
                    d["title"] = by_iid[iid]["title"]
                if not d.get("author"):
                    d["author"] = by_iid[iid]["author"]
                if not d.get("description"):
                    d["description"] = by_iid[iid]["description"]
                d["gitlab_head_sha"] = by_iid[iid]["current_sha"]
            by_iid[iid] = d

        for iid, item in by_iid.items():
            item.setdefault("is_active", iid in active_copy)

        items = sorted(
            by_iid.values(),
            key=lambda x: (1 if x.get("is_active") else 0, x.get("updated_at") or "", x["mr_iid"]),
            reverse=True,
        )
        counts = {"total": 0, "running": 0, "passed": 0, "attention": 0, "unstarted": 0, "merged": 0}
        for it in items:
            if it.get("merged"):
                counts["merged"] += 1
                continue
            counts["total"] += 1
            s = it["status"]
            if s in ("RUNNING", "QUEUED"):
                counts["running"] += 1
            elif s == "PASSED":
                counts["passed"] += 1
            elif s in ("BLOCKED", "MAX_ROUNDS", "FAILED"):
                counts["attention"] += 1
            else:
                counts["unstarted"] += 1

        return {
            "items": items,
            "counts": counts,
            "gitlab_error": gitlab_err,
            "settings": self.get_settings(),
        }

    def list_gitlab_picker(self, *, author: str = "", limit: int = 30, refresh: bool = True) -> dict[str, Any]:
        mrs, err = self.refresh_gitlab_mrs(author=author, limit=limit, force=refresh)
        saved = self._load_all_saved_states()
        with self._lock:
            active_copy = set(self._active_mrs)
        rows = []
        for m in mrs:
            st = saved.get(m.iid)
            rows.append({
                "mr_iid": m.iid,
                "title": m.title,
                "source_branch": m.source_branch,
                "target_branch": m.target_branch,
                "author": m.author,
                "web_url": m.web_url,
                "head_sha": m.head_sha,
                "status": st.status if st else "UNSTARTED",
                "is_active": m.iid in active_copy,
            })
        return {"items": rows, "error": err}

    def add_mr_record(self, iid: int) -> dict[str, Any]:
        """Add an MR to the tracked sidebar without immediately running LLM review."""
        existing = MrRunState.load(self.config.runs_path, iid)
        if existing:
            return existing.to_dict()
        meta: MrMeta | None = None
        with self._lock:
            meta = self._gitlab_cache.get(iid)
        if not meta:
            meta = create_review_client(self.config).fetch_mr_meta(iid)
            with self._lock:
                self._gitlab_cache[iid] = meta
        st = MrRunState(
            mr_iid=iid,
            title=meta.title,
            source_branch=meta.source_branch,
            target_branch=meta.target_branch,
            web_url=meta.web_url,
            author=meta.author,
            description=meta.description,
            current_sha=meta.head_sha,
            fixer_tool=self.config.fixer,
            status="STOPPED",
            phase="IDLE",
            max_rounds=self.config.max_rounds,
        )
        st.save(self.config.runs_path)
        self._on_loop_event(iid, "state", st.to_dict())
        return st.to_dict()

    def get_mr_detail(self, iid: int) -> dict[str, Any]:
        st = MrRunState.load(self.config.runs_path, iid)
        with self._lock:
            cached = self._gitlab_cache.get(iid)
            is_active = iid in self._active_mrs
            queued = list(self._queued_msgs.get(iid, []))

        if st:
            data = st.to_dict()
            data["is_active"] = is_active
            data["queued_messages"] = queued or st.queued_messages
            if cached:
                data.setdefault("author", cached.author)
                if not data.get("description"):
                    data["description"] = cached.description
                data["gitlab_head_sha"] = cached.head_sha
            return data

        if not cached:
            # Try fetching single MR on demand
            try:
                cached = create_review_client(self.config).fetch_mr_meta(iid)
                with self._lock:
                    self._gitlab_cache[iid] = cached
            except ReviewerError:
                cached = None

        return {
            "mr_iid": iid,
            "title": cached.title if cached else f"MR !{iid}",
            "source_branch": cached.source_branch if cached else "",
            "target_branch": cached.target_branch if cached else "master",
            "web_url": cached.web_url if cached else f"https://{self.config.gitlab_host}/{self.config.gitlab_project}/-/merge_requests/{iid}",
            "author": cached.author if cached else "",
            "description": cached.description if cached else "",
            "current_sha": cached.head_sha if cached else "",
            "status": "UNSTARTED",
            "phase": "IDLE",
            "current_round": 0,
            "max_rounds": self.config.max_rounds,
            "fixer_tool": self.config.fixer,
            "fixer_session_id": "",
            "local_worktree": "",
            "d1_review_dir": "",
            "last_verdict": "",
            "last_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
            "stop_reason": "",
            "nodes": default_pipeline_nodes(),
            "timeline": [],
            "queued_messages": [],
            "rounds": [],
            "is_active": False,
        }

    def read_mr_log(self, iid: int, *, kind: str = "orchestrator", round_num: int = 0, rel_path: str = "") -> str:
        mr_dir = (self.config.runs_path / f"mr-{iid}").resolve()
        if rel_path:
            target = Path(rel_path).resolve()
            if not target.is_relative_to(mr_dir):
                raise ValueError("非法日志路径")
        elif kind == "codex":
            live_file = mr_dir / "codex-live.log"
            if live_file.is_file():
                target = live_file
            elif round_num > 0:
                target = mr_dir / f"round-{round_num}" / "review_raw.log"
            else:
                round_logs = sorted(mr_dir.glob("round-*/review_raw.log"))
                target = round_logs[-1] if round_logs else (mr_dir / "orchestrator.log")
        elif kind == "orchestrator":
            target = mr_dir / "orchestrator.log"
        elif kind == "review" and round_num > 0:
            target = mr_dir / f"round-{round_num}" / "review_raw.log"
        elif kind == "final_review" and round_num > 0:
            target = mr_dir / f"round-{round_num}" / "final_review_raw.log"
        elif kind == "arbiter" and round_num > 0:
            target = mr_dir / f"round-{round_num}" / "arbiter_raw.log"
        elif kind == "final_arbiter" and round_num > 0:
            target = mr_dir / f"round-{round_num}" / "final_arbiter_raw.log"
        elif kind == "fix" and round_num > 0:
            target = mr_dir / f"round-{round_num}" / "fix_raw.log"
        else:
            target = mr_dir / "orchestrator.log"

        if not target.is_file():
            return ""
        text = target.read_text(encoding="utf-8", errors="replace")
        # Keep payload snappy in browser (last 120 KB)
        if len(text) > 120_000:
            text = "...(较早日志已截断，完整文件位于 " + str(target) + ")\n" + text[-120_000:]
        return text

    def _drain_queued(self, iid: int) -> list[str]:
        with self._lock:
            msgs = self._queued_msgs.pop(iid, [])
        return msgs

    def _on_loop_event(self, iid: int, event_type: str, payload: dict[str, Any]) -> None:
        if event_type == "state":
            with self._lock:
                payload["is_active"] = iid in self._active_mrs
                payload["queued_messages"] = list(self._queued_msgs.get(iid, []))
        self.broker.publish(event_type, payload)

    def start_mrs(
        self,
        iids: list[int],
        *,
        fixer: str | None = None,
        max_rounds: int | None = None,
        add_rounds: int = 0,
        dry_run: bool = False,
        resume_existing: bool = True,
        session_map: dict[int, str] | None = None,
        user_message: str | None = None,
    ) -> dict[str, Any]:
        started: list[int] = []
        skipped: list[int] = []

        for iid in iids:
            with self._lock:
                if iid in self._active_mrs:
                    skipped.append(iid)
                    continue
                self._active_mrs.add(iid)
                run_cfg = copy.deepcopy(self.config)
                if fixer and fixer in ("agy", "claude", "codex", "cz"):
                    run_cfg.fixer = fixer
                if max_rounds:
                    run_cfg.max_rounds = max(1, min(int(max_rounds), 15))
                cached = self._gitlab_cache.get(iid)

            # Persist immediate QUEUED state so UI reflects instantly
            existing = MrRunState.load(self.config.runs_path, iid)
            if existing and (resume_existing or user_message is not None):
                st = existing
                st.status = "QUEUED"
                st.phase = "INIT"
                st.stop_reason = ""
                st.fixer_tool = run_cfg.fixer
                st.merged = False
                st.merged_at = ""
            else:
                st = MrRunState(
                    mr_iid=iid,
                    title=cached.title if cached else f"MR !{iid}",
                    source_branch=cached.source_branch if cached else "",
                    target_branch=cached.target_branch if cached else "master",
                    web_url=cached.web_url if cached else "",
                    author=cached.author if cached else "",
                    description=cached.description if cached else "",
                    current_sha=cached.head_sha if cached else "",
                    fixer_tool=run_cfg.fixer,
                    fixer_session_id=(session_map or {}).get(iid, ""),
                    status="QUEUED",
                    phase="INIT",
                    max_rounds=run_cfg.max_rounds,
                )
            st.save(self.config.runs_path)
            self._on_loop_event(iid, "state", st.to_dict())

            target = MrTarget(
                iid=iid,
                initial_session_id=(session_map or {}).get(iid),
            )

            def _worker(
                mr_iid: int = iid,
                cfg: LoopConfig = run_cfg,
                tgt: MrTarget = target,
                resume: bool = resume_existing,
                dry: bool = dry_run,
                msg: str | None = user_message,
                extra_rounds: int = add_rounds,
            ) -> None:
                try:
                    run_mr_loop(
                        cfg,
                        tgt,
                        resume_existing=resume,
                        dry_run=dry,
                        user_message=msg,
                        add_rounds=extra_rounds,
                        on_event=self._on_loop_event,
                        drain_queued_messages=self._drain_queued,
                    )
                finally:
                    with self._lock:
                        self._active_mrs.discard(mr_iid)
                    final_st = MrRunState.load(self.config.runs_path, mr_iid)
                    if final_st:
                        self._on_loop_event(mr_iid, "state", final_st.to_dict())

            self._pool.submit(_worker)
            started.append(iid)

        return {"started": started, "skipped_already_running": skipped}

    def send_user_message(self, iid: int, message: str, *, fixer: str | None = None) -> dict[str, Any]:
        text = message.strip()
        if not text:
            raise ValueError("消息不能为空")

        with self._lock:
            is_active = iid in self._active_mrs
            if is_active:
                self._queued_msgs.setdefault(iid, []).append(text)
                st = MrRunState.load(self.config.runs_path, iid)
                if st:
                    st.queued_messages = list(self._queued_msgs[iid])
                    st.append_timeline(
                        role="user",
                        kind="user_message_queued",
                        title="已排队留言（当前节点结束后自动带入）",
                        body=text,
                        round_num=st.current_round,
                    )
                    st.save(self.config.runs_path)
                    self._on_loop_event(iid, "state", st.to_dict())
                return {"mode": "queued", "mr_iid": iid}

        res = self.start_mrs(
            [iid],
            fixer=fixer,
            resume_existing=True,
            add_rounds=3,
            user_message=text,
        )
        return {"mode": "started", "mr_iid": iid, **res}

    def recall_deferred_issue(
        self,
        iid: int,
        *,
        issue_id: str = "",
        file: str = "",
        title: str = "",
        fixer: str | None = None,
    ) -> dict[str, Any]:
        """Remove a previously deferred issue and send it back to local fixer immediately."""
        st = MrRunState.load(self.config.runs_path, iid)
        if not st:
            raise ValueError(f"未找到 MR !{iid} 的状态记录")

        recalled: dict[str, Any] | None = None
        remaining: list[dict[str, Any]] = []
        for item in st.deferred_issues:
            matched = (
                (issue_id and str(item.get("id", "")) == issue_id)
                or (file and title and str(item.get("file", "")) == file and str(item.get("title", "")) == title)
            )
            if matched and recalled is None:
                recalled = item
            else:
                remaining.append(item)

        if recalled is not None:
            st.deferred_issues = remaining
            st.save(self.config.runs_path)
            self._on_loop_event(iid, "state", st.to_dict())

        loc = ""
        if recalled:
            loc = f"{recalled.get('file', '')}:{recalled.get('line', 0)}" if recalled.get("line") else str(recalled.get("file", ""))
            msg = (
                f"人工推翻了裁决降级，请修复以下问题并补充回归测试后提交推送：\n"
                f"- [{recalled.get('severity', 'P2')}] {loc} {recalled.get('title', '')}\n"
                f"  详情：{recalled.get('detail', '')}\n"
                f"  建议：{recalled.get('suggestion', '')}"
            )
        else:
            msg = f"请修复此前被降级的问题：{file} {title}".strip()

        return self.send_user_message(iid, msg, fixer=fixer)

    def set_mr_merged(self, iid: int, merged: bool) -> dict[str, Any]:
        """Mark or unmark an MR as merged (archived out of the active sidebar list)."""
        with self._lock:
            if merged and iid in self._active_mrs:
                raise ValueError("该 MR 正在运行中，请先停止或等待结束后再标记已合并")
        st = MrRunState.load(self.config.runs_path, iid)
        if not st:
            raise ValueError(f"未找到 MR !{iid} 的状态记录")
        st.merged = bool(merged)
        st.merged_at = utc_now_iso() if st.merged else ""
        st.save(self.config.runs_path)
        payload = st.to_dict()
        self._on_loop_event(iid, "state", payload)
        return payload

    def stop_mr(self, iid: int) -> dict[str, Any]:
        stop_file = self.config.runs_path / f"mr-{iid}" / "STOP"
        stop_file.parent.mkdir(parents=True, exist_ok=True)
        stop_file.write_text(f"stop {utc_now_iso()}\n", encoding="utf-8")
        st = MrRunState.load(self.config.runs_path, iid)
        if st:
            st.append_timeline(
                role="system",
                kind="status",
                title="已请求安全停止",
                body="将在当前节点落盘后安全停下（已提交的代码与会话均保留）",
                round_num=st.current_round,
            )
            st.save(self.config.runs_path)
            self._on_loop_event(iid, "state", st.to_dict())
        return {"mr_iid": iid, "stop_requested": True}


def make_handler(manager: WorkbenchManager) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep server stdout quiet except real errors
            pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _serve_static(self, rel_name: str) -> None:
            target = (WEB_DIR / rel_name).resolve()
            if not target.is_relative_to(WEB_DIR.resolve()) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(target))
            raw = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _handle_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = manager.broker.subscribe()
            try:
                self.wfile.write(b"event: hello\ndata: {\"ok\":true}\n\n")
                self.wfile.flush()
                while True:
                    try:
                        evt_type, payload = q.get(timeout=15)
                        body = f"event: {evt_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        self.wfile.write(body.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                manager.broker.unsubscribe(q)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
                return
            if path in ("/style.css", "/app.js"):
                self._serve_static(path.lstrip("/"))
                return
            if path == "/api/events":
                self._handle_sse()
                return
            if path == "/api/health":
                self._send_json({"ok": True, "ts": utc_now_iso()})
                return
            if path == "/api/settings":
                self._send_json(manager.get_settings())
                return
            if path == "/api/mrs":
                refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                include_gitlab = qs.get("include_gitlab", ["0"])[0] in ("1", "true", "yes")
                author = qs.get("author", [manager._gitlab_author_filter])[0]
                self._send_json(manager.list_unified_mrs(refresh=refresh, author=author, include_gitlab=include_gitlab))
                return
            if path == "/api/gitlab/mrs":
                author = qs.get("author", [manager.config.default_author])[0]
                limit = int(qs.get("limit", ["30"])[0] or "30")
                refresh = qs.get("refresh", ["1"])[0] in ("1", "true", "yes")
                self._send_json(manager.list_gitlab_picker(author=author, limit=limit, refresh=refresh))
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "mrs" and parts[2].isdigit():
                self._send_json(manager.get_mr_detail(int(parts[2])))
                return
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "mrs" and parts[2].isdigit() and parts[3] == "logs":
                iid = int(parts[2])
                kind = qs.get("kind", ["orchestrator"])[0]
                rnd = int(qs.get("round", ["0"])[0] or "0")
                rel_path = qs.get("path", [""])[0]
                try:
                    content = manager.read_mr_log(iid, kind=kind, round_num=rnd, rel_path=rel_path)
                    self._send_json({"mr_iid": iid, "kind": kind, "round": rnd, "content": content})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            parts = [p for p in path.split("/") if p]
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json({"error": f"无效 JSON: {exc}"}, status=400)
                return

            if path == "/api/settings":
                self._send_json(manager.update_settings(body))
                return
            if path == "/api/settings/test-feishu":
                res = send_feishu_text(
                    manager.config,
                    f"【MR 审查工作台】飞书通知通道测试成功。\n工作台：{manager.config.feishu_workbench_url}\n时间：{utc_now_iso()}",
                    force=True,
                )
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/mrs/add":
                raw_inputs = body.get("inputs") or body.get("iids") or ([body.get("input")] if body.get("input") else [])
                iids = parse_mr_inputs(raw_inputs)
                if not iids:
                    self._send_json({"error": "请输入有效的 GitLab MR 链接或编号"}, status=400)
                    return
                added = []
                errors = []
                for iid in iids:
                    try:
                        added.append(manager.add_mr_record(iid))
                    except Exception as exc:
                        errors.append(f"!{iid}: {exc}")
                if not added and errors:
                    self._send_json({"error": "；".join(errors)}, status=400)
                    return
                self._send_json({"added": added, "errors": errors})
                return

            if path == "/api/mrs/start":
                raw_inputs = body.get("inputs") or body.get("iids") or ([body.get("input")] if body.get("input") else [])
                iids = parse_mr_inputs(raw_inputs)
                if not iids:
                    self._send_json({"error": "请输入有效的 GitLab MR 链接或编号"}, status=400)
                    return
                session_map = {
                    int(k): str(v)
                    for k, v in (body.get("sessions") or {}).items()
                    if str(k).isdigit() and str(v).strip()
                }
                res = manager.start_mrs(
                    iids,
                    fixer=body.get("fixer"),
                    max_rounds=body.get("max_rounds"),
                    add_rounds=int(body.get("add_rounds") or 0),
                    dry_run=bool(body.get("dry_run", False)),
                    resume_existing=bool(body.get("resume_existing", True)),
                    session_map=session_map or None,
                )
                self._send_json(res)
                return

            if len(parts) == 4 and parts[0] == "api" and parts[1] == "mrs" and parts[2].isdigit():
                iid = int(parts[2])
                action = parts[3]
                if action == "message":
                    try:
                        res = manager.send_user_message(
                            iid,
                            str(body.get("message") or ""),
                            fixer=body.get("fixer"),
                        )
                        self._send_json(res)
                    except ValueError as exc:
                        self._send_json({"error": str(exc)}, status=400)
                    return
                if action == "stop":
                    self._send_json(manager.stop_mr(iid))
                    return
                if action == "merged":
                    try:
                        res = manager.set_mr_merged(iid, bool(body.get("merged", True)))
                        self._send_json(res)
                    except ValueError as exc:
                        self._send_json({"error": str(exc)}, status=400)
                    return
                if action == "recall-deferred":
                    try:
                        res = manager.recall_deferred_issue(
                            iid,
                            issue_id=str(body.get("id") or ""),
                            file=str(body.get("file") or ""),
                            title=str(body.get("title") or ""),
                            fixer=body.get("fixer"),
                        )
                        self._send_json(res)
                    except ValueError as exc:
                        self._send_json({"error": str(exc)}, status=400)
                    return
                if action == "review":
                    res = manager.start_mrs(
                        [iid],
                        fixer=body.get("fixer"),
                        add_rounds=int(body.get("add_rounds") or 3),
                        resume_existing=True,
                        dry_run=bool(body.get("dry_run", False)),
                    )
                    self._send_json(res)
                    return

            self.send_error(HTTPStatus.NOT_FOUND)

    return Handler


def create_server(config: LoopConfig, *, host: str = "127.0.0.1", port: int = 18890) -> tuple[ThreadingHTTPServer, WorkbenchManager]:
    manager = WorkbenchManager(config)
    httpd = ThreadingHTTPServer((host, port), make_handler(manager))
    httpd.daemon_threads = True
    return httpd, manager
