from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mr_loop.cli import parse_mr_spec, parse_session_bindings
from mr_loop.config import LoopConfig
from mr_loop.local_fixer import (
    FixOutcome,
    LocalBlockedError,
    _extract_codex_jsonl,
    _extract_json_from_stdout,
    build_fixer_command,
    resolve_local_worktree,
)
from mr_loop.models import REVIEW_JSON_SCHEMA, MrMeta, MrRunState, ReviewIssue, ReviewResult
from mr_loop.orchestrator import MrTarget, run_mr_loop
from mr_loop.reviewer import (
    LocalReviewClient,
    SSHReviewClient,
    SyncResult,
    build_review_prompt,
    create_review_client,
    extract_review_paths_from_description,
)


def _assert_openai_strict_schema(node: dict) -> None:
    if node.get("type") == "object":
        assert node.get("additionalProperties") is False, f"missing additionalProperties=False: {node}"
        props = set(node.get("properties", {}).keys())
        req = set(node.get("required", []))
        assert props == req, f"required mismatch: props={props}, req={req}"
        for child in node.get("properties", {}).values():
            _assert_openai_strict_schema(child)
    elif node.get("type") == "array":
        _assert_openai_strict_schema(node["items"])


class TestSchemaAndParsing(unittest.TestCase):
    def test_review_schema_is_openai_strict(self) -> None:
        _assert_openai_strict_schema(REVIEW_JSON_SCHEMA)

    def test_parse_mr_spec(self) -> None:
        self.assertEqual(parse_mr_spec("1515").iid, 1515)
        self.assertEqual(parse_mr_spec("!1516").iid, 1516)
        self.assertEqual(
            parse_mr_spec("https://gitlab.example.com/group/project/-/merge_requests/1517").iid,
            1517,
        )
        t = parse_mr_spec("1518=/tmp/wt-1518")
        self.assertEqual(t.iid, 1518)
        self.assertEqual(t.explicit_worktree, "/tmp/wt-1518")

    def test_parse_session_bindings(self) -> None:
        m = parse_session_bindings(["1515=conv-aaa", "!1516=conv-bbb"])
        self.assertEqual(m, {1515: "conv-aaa", 1516: "conv-bbb"})

    def test_build_fixer_command_agy_claude_codex(self) -> None:
        cfg = LoopConfig(fixer="agy", reuse_fix_session=True)
        cmd1 = build_fixer_command(cfg, "fix it", session_id=None)
        self.assertIn("--print=fix it", cmd1)
        self.assertNotIn("--conversation", cmd1)

        cmd2 = build_fixer_command(cfg, "fix again", session_id="conv-123")
        self.assertIn("--conversation", cmd2)
        self.assertIn("conv-123", cmd2)
        self.assertIn("--print=fix again", cmd2)

        cfg_claude = LoopConfig(fixer="claude", reuse_fix_session=True)
        ccmd = build_fixer_command(cfg_claude, "fix it", session_id="sess-999")
        self.assertEqual(ccmd[0], "claude")
        self.assertIn("--resume", ccmd)
        self.assertIn("sess-999", ccmd)

        cfg_codex = LoopConfig(fixer="codex", reuse_fix_session=True, fixer_effort="medium")
        xcmd1 = build_fixer_command(cfg_codex, "fix it", session_id=None)
        self.assertEqual(xcmd1[:2], ["codex", "exec"])
        self.assertIn("--json", xcmd1)
        xcmd2 = build_fixer_command(cfg_codex, "fix again", session_id="thr-001")
        self.assertEqual(xcmd2[:3], ["codex", "exec", "resume"])
        self.assertIn("thr-001", xcmd2)

    def test_extract_codex_jsonl(self) -> None:
        sample = (
            '{"type":"thread.started","thread_id":"01a2-thread"}\n'
            '{"type":"item.completed","item":{"type":"agent_message","text":"已修复并推送"}}\n'
        )
        tid, msg = _extract_codex_jsonl(sample)
        self.assertEqual(tid, "01a2-thread")
        self.assertEqual(msg, "已修复并推送")

    def test_build_review_prompt_full_vs_incremental(self) -> None:
        meta = MrMeta(iid=123, title="rate limit", source_branch="perf/rl", target_branch="master", head_sha="2" * 40)
        p1 = build_review_prompt(meta, 1, "/srv/repo", "1" * 40, "0" * 40, ["P0", "P1", "P2"])
        self.assertIn("全量代码审查", p1)
        self.assertIn("禁止全盘", p1)
        self.assertIn("高频漏检核查清单", p1)
        self.assertIn("READ COMMITTED", p1)
        self.assertIn(f"{'0' * 40}..{'1' * 40}", p1)

        prev_issue = ReviewIssue("R1-01", "P2", "a.py", 12, "边界空值", "detail", "fix")
        p2 = build_review_prompt(
            meta,
            2,
            "/srv/repo",
            "2" * 40,
            "0" * 40,
            ["P0", "P1", "P2"],
            prev_reviewed_sha="1" * 40,
            prev_issues=[prev_issue],
        )
        self.assertIn("定向复审", p2)
        self.assertIn(f"{'1' * 40}..{'2' * 40}", p2)
        self.assertIn("边界空值", p2)
        self.assertIn("禁止全盘", p2)

        p_final = build_review_prompt(
            meta,
            2,
            "/srv/repo",
            "2" * 40,
            "0" * 40,
            ["P0", "P1", "P2"],
            prev_reviewed_sha="1" * 40,
            review_kind="final_full",
        )
        self.assertIn("最终全量终审", p_final)
        self.assertIn(f"{'0' * 40}..{'2' * 40}", p_final)
        self.assertIn("定向实证复现", p_final)
        self.assertIn("高频漏检核查清单", p_final)
        self.assertIn("utf8mb4_0900_ai_ci", p_final)
        self.assertIn("禁止全盘", p_final)

    def test_extract_review_paths_from_description(self) -> None:
        root = "/srv/workspace"
        desc = (
            "- review 代码目录：`/srv/workspace/reviews/demo-fix/repo`\n"
            "- review 根目录：`/srv/workspace/reviews/demo-fix`\n"
        )
        root_dir, repo_dir = extract_review_paths_from_description(desc, root)
        self.assertEqual(root_dir, "/srv/workspace/reviews/demo-fix")
        self.assertEqual(repo_dir, "/srv/workspace/reviews/demo-fix/repo")

        # Record-file reference fallback
        desc2 = "- 详细记录：`host:/srv/workspace/reviews/hide-pdf/review-record.md`"
        r2, repo2 = extract_review_paths_from_description(desc2, root)
        self.assertEqual(r2, "/srv/workspace/reviews/hide-pdf")
        self.assertEqual(repo2, "/srv/workspace/reviews/hide-pdf/repo")

        # Reject traversal / paths outside allowed_root
        self.assertEqual(extract_review_paths_from_description("review 代码目录：`/etc/passwd`", root), ("", ""))
        self.assertEqual(
            extract_review_paths_from_description("review 代码目录：`/srv/workspace/../etc`", root),
            ("", ""),
        )

    def test_config_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.json"
            p.write_text(json.dumps({"remote_host": "my-host", "remote_repo_dir": "/srv/repo"}), encoding="utf-8")
            cfg = LoopConfig.load(p)
            self.assertEqual(cfg.review_mode, "ssh")
            self.assertEqual(cfg.remote_host, "my-host")
            self.assertEqual(cfg.remote_repo_dir, "/srv/repo")
            self.assertIsInstance(create_review_client(cfg), SSHReviewClient)

            cfg_local = LoopConfig(review_mode="local")
            self.assertIsInstance(create_review_client(cfg_local), LocalReviewClient)

    def test_extract_json_from_noisy_stdout(self) -> None:
        noisy = 'warning line\n{"conversation_id": "abc-1", "response": "done"}\n'
        obj = _extract_json_from_stdout(noisy)
        self.assertEqual(obj["conversation_id"], "abc-1")


class TestLocalWorktreeAndSingleMachineSync(unittest.TestCase):
    def test_dirty_worktree_blocked_and_local_review_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            origin = tmp_path / "origin.git"
            local_repo = tmp_path / "local"
            wt_dir = tmp_path / "wt-feat"
            state_dir = tmp_path / "state"

            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(origin), str(local_repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(local_repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(local_repo), "config", "user.name", "T"], check=True)
            (local_repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(local_repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(local_repo), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(local_repo), "push", "origin", "HEAD:master"], check=True, capture_output=True)

            subprocess.run(
                ["git", "-C", str(local_repo), "worktree", "add", "-b", "feat/demo", str(wt_dir)],
                check=True,
                capture_output=True,
            )
            (wt_dir / "a.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt_dir), "add", "."], check=True)
            subprocess.run(["git", "-C", str(wt_dir), "commit", "-m", "feat"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(wt_dir), "push", "origin", "HEAD:feat/demo"], check=True, capture_output=True)
            sha = subprocess.check_output(["git", "-C", str(wt_dir), "rev-parse", "HEAD"], text=True).strip()

            # Simulate narrow single-branch remote.origin.fetch
            subprocess.run(
                ["git", "-C", str(local_repo), "config", "--replace-all", "remote.origin.fetch", "+refs/heads/master:refs/remotes/origin/master"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(local_repo), "update-ref", "-d", "refs/remotes/origin/feat/demo"],
                check=False,
            )

            cfg = LoopConfig(review_mode="local", local_repo=str(local_repo), state_dir=str(state_dir))
            meta = MrMeta(iid=99, title="demo", source_branch="feat/demo", target_branch="master", head_sha=sha)

            # Single-machine local review worktree sync works without SSH
            sync = LocalReviewClient(cfg).sync_review_worktree(meta, expected_sha=sha)
            self.assertEqual(sync.head_sha, sha)
            self.assertTrue(Path(sync.repo_dir).is_dir())
            self.assertNotEqual(Path(sync.repo_dir).resolve(), wt_dir.resolve())

            # Clean dev worktree resolves cleanly
            resolved = resolve_local_worktree(cfg, meta, expected_sha=sha)
            self.assertEqual(resolved.resolve(), wt_dir.resolve())

            # Dirty worktree must block
            (wt_dir / "untracked.tmp").write_text("dirty\n", encoding="utf-8")
            with self.assertRaises(LocalBlockedError):
                resolve_local_worktree(cfg, meta, expected_sha=sha)


class TestOrchestratorLoop(unittest.TestCase):
    def _make_meta(self) -> MrMeta:
        return MrMeta(
            iid=101,
            title="Test MR",
            source_branch="feat/test",
            target_branch="master",
            head_sha="1" * 40,
            web_url="https://gitlab.example.com/group/project/-/merge_requests/101",
            state="opened",
        )

    def test_fix_round_then_pass_reuses_fixer_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = LoopConfig(
                review_mode="local",
                state_dir=tmp,
                max_rounds=4,
                fixer="agy",
                reuse_fix_session=True,
                r1_full_high_enabled=False,
                final_full_audit_enabled=False,
                arbiter_enabled=False,
                feishu_notify_enabled=False,
            )
            meta = self._make_meta()
            sha1, sha2, base_sha = "1" * 40, "2" * 40, "0" * 40
            meta_after = MrMeta(
                iid=meta.iid,
                title=meta.title,
                source_branch=meta.source_branch,
                target_branch=meta.target_branch,
                head_sha=sha2,
                web_url=meta.web_url,
                state="opened",
            )

            syncs = [
                SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha1, base_sha, sha1),
                SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha2, base_sha, sha2),
            ]
            reviews = [
                (
                    ReviewResult(
                        verdict="FAIL",
                        reviewed_sha=sha1,
                        summary="发现 1 个 P1 问题",
                        issues=[
                            ReviewIssue("R1-01", "P1", "app.py", 42, "空指针异常", "未判空", "增加判空")
                        ],
                    ),
                    "raw1",
                    "/rev/mr-101/round-1-result.json",
                ),
                (
                    ReviewResult(verdict="PASS", reviewed_sha=sha2, summary="复审通过", issues=[]),
                    "raw2",
                    "/rev/mr-101/round-2-result.json",
                ),
            ]

            seen_sessions: list[str | None] = []

            def fake_fixer(_cfg, _meta, _rnd, _wt, _sha, _res, *, session_id=None, **_kw):
                seen_sessions.append(session_id)
                return (
                    FixOutcome("agy", "conv-xyz-1", sha1, sha2, True, "fixed", "fix raw"),
                    "prompt",
                )

            with (
                patch("mr_loop.reviewer.LocalReviewClient.fetch_mr_meta", side_effect=[meta, meta_after]),
                patch("mr_loop.orchestrator.resolve_local_worktree", return_value=Path(tmp)),
                patch("mr_loop.reviewer.LocalReviewClient.sync_review_worktree", side_effect=syncs),
                patch("mr_loop.reviewer.LocalReviewClient.run_cx_review", side_effect=reviews),
                patch("mr_loop.reviewer.LocalReviewClient.write_review_markdown"),
                patch("mr_loop.orchestrator.run_local_fixer", side_effect=fake_fixer),
            ):
                st = run_mr_loop(cfg, MrTarget(iid=101))

            self.assertEqual(st.status, "PASSED")
            self.assertEqual(st.current_round, 2)
            self.assertEqual(st.current_sha, sha2)
            self.assertEqual(st.fixer_session_id, "conv-xyz-1")
            self.assertEqual(seen_sessions, [None])
            loaded = MrRunState.load(cfg.runs_path, 101)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.status, "PASSED")
            self.assertTrue((cfg.runs_path / "mr-101" / "summary.md").is_file())

    def test_final_full_audit_catches_missed_defect_then_passes(self) -> None:
        from mr_loop.server import WorkbenchManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg = LoopConfig(
                review_mode="local",
                state_dir=tmp,
                max_rounds=5,
                fixer="agy",
                review_effort="medium",
                r1_full_high_enabled=False,
                final_full_audit_enabled=True,
                final_audit_effort="high",
                max_extra_full_audits=2,
                arbiter_enabled=False,
                feishu_notify_enabled=False,
            )
            sha1, sha2, sha3, base_sha = "1" * 40, "2" * 40, "3" * 40, "0" * 40
            meta1 = self._make_meta()
            meta3 = MrMeta(
                iid=meta1.iid,
                title=meta1.title,
                source_branch=meta1.source_branch,
                target_branch=meta1.target_branch,
                head_sha=sha3,
                web_url=meta1.web_url,
                state="opened",
            )

            syncs = [
                SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha1, base_sha, sha1),
                SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha2, base_sha, sha2),
                SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha3, base_sha, sha3),
            ]
            review_calls: list[tuple[str, str, str]] = []
            review_responses = [
                # R1 full (medium): FAIL
                (
                    ReviewResult("FAIL", sha1, "R1 发现问题", [ReviewIssue("R1-01", "P1", "a.py", 10, "首轮缺陷", "d", "s")]),
                    "raw-r1",
                    "/r1.json",
                ),
                # R2 incremental (medium): PASS -> triggers R2 final_full
                (ReviewResult("PASS", sha2, "R2 增量通过", []), "raw-r2-inc", "/r2.json"),
                # R2 final_full (high): catches a missed defect from earlier code!
                (
                    ReviewResult("FAIL", sha2, "终审发现漏网 P1", [ReviewIssue("F2-01", "P1", "k8s.py", 88, "回滚漏恢复部署", "d", "s")]),
                    "raw-r2-final-log",
                    "/r2-final.json",
                ),
                # R3 incremental (medium): PASS -> triggers R3 final_full
                (ReviewResult("PASS", sha3, "R3 增量通过", []), "raw-r3-inc", "/r3.json"),
                # R3 final_full (high): PASS!
                (ReviewResult("PASS", sha3, "最终全量终审通过", []), "raw-r3-final-log", "/r3-final.json"),
            ]

            def fake_review(_meta, _rnd, _sync, *, review_kind="full", effort_override="", artifact_tag="", **_kw):
                review_calls.append((review_kind, effort_override, artifact_tag))
                return review_responses[len(review_calls) - 1]

            fix_shas = [(sha1, sha2), (sha2, sha3)]
            fix_idx = {"i": 0}

            def fake_fixer(_cfg, _meta, _rnd, _wt, _sha, _res, **_kw):
                before, after = fix_shas[fix_idx["i"]]
                fix_idx["i"] += 1
                return (FixOutcome("agy", "conv-1", before, after, True, f"fixed->{after[:6]}", "fixlog"), "prompt")

            with (
                patch("mr_loop.reviewer.LocalReviewClient.fetch_mr_meta", side_effect=[meta1, meta3]),
                patch("mr_loop.orchestrator.resolve_local_worktree", return_value=Path(tmp)),
                patch("mr_loop.reviewer.LocalReviewClient.sync_review_worktree", side_effect=syncs),
                patch("mr_loop.reviewer.LocalReviewClient.run_cx_review", side_effect=fake_review),
                patch("mr_loop.reviewer.LocalReviewClient.write_review_markdown"),
                patch("mr_loop.orchestrator.run_local_fixer", side_effect=fake_fixer),
            ):
                st = run_mr_loop(cfg, MrTarget(iid=101))

            self.assertEqual(st.status, "PASSED")
            self.assertEqual(st.current_round, 3)
            self.assertEqual(st.current_sha, sha3)
            self.assertEqual(
                review_calls,
                [
                    ("full", "medium", ""),
                    ("incremental", "medium", ""),
                    ("final_full", "high", "final"),
                    ("incremental", "medium", ""),
                ],
            )
            self.assertIn("独立审查通过", st.stop_reason)
            mgr = WorkbenchManager(cfg)
            self.assertEqual(mgr.read_mr_log(101, kind="final_review", round_num=2), "raw-r2-final-log")

    def test_stale_gitlab_head_prevents_passing_outdated_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = LoopConfig(
                review_mode="local",
                state_dir=tmp,
                max_rounds=3,
                r1_full_high_enabled=False,
                final_full_audit_enabled=False,
                arbiter_enabled=False,
                feishu_notify_enabled=False,
            )
            sha1, sha2, base_sha = "1" * 40, "2" * 40, "0" * 40
            meta1 = self._make_meta()
            meta2 = MrMeta(
                iid=meta1.iid,
                title=meta1.title,
                source_branch=meta1.source_branch,
                target_branch=meta1.target_branch,
                head_sha=sha2,
                web_url=meta1.web_url,
                state="opened",
            )
            syncs = [
                SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha1, base_sha, sha1),
                SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha2, base_sha, sha2),
            ]
            reviews = [
                (ReviewResult("PASS", sha1, "旧提交通过", []), "raw1", "/r1.json"),
                (ReviewResult("PASS", sha2, "新提交通过", []), "raw2", "/r2.json"),
            ]

            with (
                # Initial fetch -> sha1; post-R1 check -> sha2 (stale!); post-R2 check -> sha2 (matches!)
                patch("mr_loop.reviewer.LocalReviewClient.fetch_mr_meta", side_effect=[meta1, meta2, meta2]),
                patch("mr_loop.orchestrator.resolve_local_worktree", return_value=Path(tmp)),
                patch("mr_loop.reviewer.LocalReviewClient.sync_review_worktree", side_effect=syncs),
                patch("mr_loop.reviewer.LocalReviewClient.run_cx_review", side_effect=reviews),
                patch("mr_loop.reviewer.LocalReviewClient.write_review_markdown"),
            ):
                st = run_mr_loop(cfg, MrTarget(iid=101))

            self.assertEqual(st.status, "PASSED")
            self.assertEqual(st.current_round, 2)
            self.assertEqual(st.current_sha, sha2)
            self.assertEqual(st.rounds[0].outcome, "STALE_HEAD")
            self.assertEqual(st.rounds[1].outcome, "PASSED")

    def test_oscillation_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = LoopConfig(
                review_mode="local",
                state_dir=tmp,
                max_rounds=5,
                r1_full_high_enabled=False,
                arbiter_enabled=False,
                feishu_notify_enabled=False,
            )
            meta = self._make_meta()
            sha1, sha2, base_sha = "1" * 40, "2" * 40, "0" * 40
            same_issue = ReviewIssue("R-1", "P1", "a.py", 10, "重复问题", "detail", "fix")

            syncs = [
                SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha1, base_sha, sha1),
                SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha2, base_sha, sha2),
            ]
            reviews = [
                (ReviewResult("FAIL", sha1, "r1", [same_issue]), "raw1", "/r1.json"),
                (ReviewResult("FAIL", sha2, "r2", [same_issue]), "raw2", "/r2.json"),
            ]

            def fake_fixer(_cfg, _meta, _rnd, _wt, _sha, _res, *, session_id=None, **_kw):
                return (FixOutcome("agy", "conv-1", sha1, sha2, True, "tried", "log"), "prompt")

            with (
                patch("mr_loop.reviewer.LocalReviewClient.fetch_mr_meta", return_value=meta),
                patch("mr_loop.orchestrator.resolve_local_worktree", return_value=Path(tmp)),
                patch("mr_loop.reviewer.LocalReviewClient.sync_review_worktree", side_effect=syncs),
                patch("mr_loop.reviewer.LocalReviewClient.run_cx_review", side_effect=reviews),
                patch("mr_loop.reviewer.LocalReviewClient.write_review_markdown"),
                patch("mr_loop.orchestrator.run_local_fixer", side_effect=fake_fixer),
            ):
                st = run_mr_loop(cfg, MrTarget(iid=101))

            self.assertEqual(st.status, "BLOCKED")
            self.assertIn("熔断", st.stop_reason)
            self.assertEqual(st.rounds[-1].outcome, "OSCILLATION")

    def test_direct_user_message_qa_and_commit_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = LoopConfig(
                review_mode="local",
                state_dir=tmp,
                max_rounds=5,
                r1_full_high_enabled=False,
                final_full_audit_enabled=False,
                arbiter_enabled=False,
                feishu_notify_enabled=False,
            )
            meta = self._make_meta()
            sha1, sha2, base_sha = "1" * 40, "2" * 40, "0" * 40
            meta_after = MrMeta(
                iid=meta.iid,
                title=meta.title,
                source_branch=meta.source_branch,
                target_branch=meta.target_branch,
                head_sha=sha2,
                web_url=meta.web_url,
                state="opened",
            )

            def fake_qa(_cfg, _meta, _rnd, _wt, _sha, _res, *, direct_user_message=None, **_kw):
                self.assertEqual(direct_user_message, "为什么用 Redis？")
                return (FixOutcome("agy", "conv-qa", sha1, sha1, False, "跨实例共享", "log"), "prompt")

            with (
                patch("mr_loop.reviewer.LocalReviewClient.fetch_mr_meta", return_value=meta),
                patch("mr_loop.orchestrator.resolve_local_worktree", return_value=Path(tmp)),
                patch("mr_loop.reviewer.LocalReviewClient.sync_review_worktree") as mock_sync,
                patch("mr_loop.orchestrator.run_local_fixer", side_effect=fake_qa),
            ):
                st = run_mr_loop(cfg, MrTarget(iid=101), user_message="为什么用 Redis？")

            mock_sync.assert_not_called()
            self.assertEqual(st.fixer_session_id, "conv-qa")

            def fake_edit(_cfg, _meta, _rnd, _wt, _sha, _res, **_kw):
                return (FixOutcome("agy", "conv-edit", sha1, sha2, True, "已修改并推送", "log"), "prompt")

            with (
                patch("mr_loop.reviewer.LocalReviewClient.fetch_mr_meta", side_effect=[meta, meta_after]),
                patch("mr_loop.orchestrator.resolve_local_worktree", return_value=Path(tmp)),
                patch(
                    "mr_loop.reviewer.LocalReviewClient.sync_review_worktree",
                    return_value=SyncResult("/rev/mr-101", "/rev/mr-101", "/rev/mr-101/repo", sha2, base_sha, sha2),
                ),
                patch(
                    "mr_loop.reviewer.LocalReviewClient.run_cx_review",
                    return_value=(ReviewResult("PASS", sha2, "通过", []), "raw", "/r1.json"),
                ),
                patch("mr_loop.reviewer.LocalReviewClient.write_review_markdown"),
                patch("mr_loop.orchestrator.run_local_fixer", side_effect=fake_edit),
            ):
                st2 = run_mr_loop(cfg, MrTarget(iid=101), user_message="改一下文案")

            self.assertEqual(st2.status, "PASSED")
            self.assertEqual(st2.current_sha, sha2)


class TestWebServerAndFeishu(unittest.TestCase):
    def test_workbench_manager_and_feishu_format(self) -> None:
        from mr_loop.feishu import format_mr_notification
        from mr_loop.server import WEB_DIR, WorkbenchManager, parse_mr_inputs

        self.assertTrue((WEB_DIR / "index.html").is_file())
        self.assertTrue((WEB_DIR / "style.css").is_file())
        self.assertTrue((WEB_DIR / "app.js").is_file())

        self.assertEqual(
            parse_mr_inputs([
                "https://gitlab.example.com/group/project/-/merge_requests/101 !102\n103",
            ]),
            [101, 102, 103],
        )

        with tempfile.TemporaryDirectory() as tmp:
            cfg = LoopConfig(review_mode="local", state_dir=tmp)
            mgr = WorkbenchManager(cfg)
            self.assertEqual(mgr.list_unified_mrs()["items"], [])

            sample = [MrMeta(iid=101, title="demo", source_branch="feat/a", target_branch="master", head_sha="a" * 40)]
            with patch("mr_loop.reviewer.LocalReviewClient.list_open_mrs", return_value=sample):
                picker = mgr.list_gitlab_picker(author="alice", refresh=True)
            self.assertEqual(len(picker["items"]), 1)
            self.assertEqual(picker["items"][0]["mr_iid"], 101)

            # Mark MR as merged archives it out of active counts into merged count
            st_demo = MrRunState(mr_iid=101, title="demo", status="PASSED")
            st_demo.save(cfg.runs_path)
            self.assertEqual(mgr.list_unified_mrs()["counts"]["total"], 1)
            self.assertEqual(mgr.list_unified_mrs()["counts"]["merged"], 0)
            mgr.set_mr_merged(101, True)
            after_merge = mgr.list_unified_mrs()
            self.assertEqual(after_merge["counts"]["total"], 0)
            self.assertEqual(after_merge["counts"]["merged"], 1)
            mgr.set_mr_merged(101, False)
            self.assertEqual(mgr.list_unified_mrs()["counts"]["total"], 1)
            self.assertEqual(mgr.list_unified_mrs()["counts"]["merged"], 0)

        st_pass = MrRunState(
            mr_iid=101,
            title="Hide PDF preview",
            source_branch="feat/hide-pdf",
            web_url="https://gitlab.example.com/group/project/-/merge_requests/101",
            status="PASSED",
            current_round=2,
            max_rounds=5,
            current_sha="61134b3326" + "0" * 30,
            last_counts={"P0": 0, "P1": 0, "P2": 0, "P3": 0},
        )
        self.assertIn("【MR 审查通过】!101", format_mr_notification(st_pass))


class TestSSHDetachedAutoReconnect(unittest.TestCase):
    def test_ssh_review_survives_vpn_disconnect_and_reconnects(self) -> None:
        cfg = LoopConfig(
            review_mode="ssh",
            remote_host="remote-box",
            remote_workdir="/srv/work",
            remote_repo_dir="/srv/work/repo",
            remote_reviews_root="/srv/work/reviews",
            review_timeout=60,
        )
        client = SSHReviewClient(cfg)
        client._POLL_INTERVAL_SECONDS = 0.0
        client._RETRY_BACKOFFS = (0.0, 0.0)

        meta = MrMeta(iid=202, title="SSH resilience", source_branch="feat/x", target_branch="master", head_sha="a" * 40)
        sync = SyncResult("/srv/work/reviews/mr-202", "/srv/work/reviews/mr-202", "/srv/work/reviews/mr-202/repo", "a" * 40, "0" * 40, "a" * 40)
        result_json = json.dumps(
            {
                "verdict": "PASS",
                "reviewed_sha": "a" * 40,
                "summary": "断网重连后正常拿到终审结果",
                "issues": [],
                "checks_run": ["unit"],
                "blocked_reason": "",
            },
            ensure_ascii=False,
        )

        # Simulate:
        # 1. Launch fails once with 255 (VPN blip), succeeds on retry (idempotent)
        # 2. Poll 1 returns partial chunk + alive=True
        # 3. Poll 2 fails with exit 255 (VPN switched!)
        # 4. Poll 3 raises TimeoutExpired (still reconnecting)
        # 5. Poll 4 reconnects, delivers remaining line + exit_code=0
        # 6. `cat result.json` fails once with 255, succeeds on retry
        responses = [
            subprocess.CompletedProcess(["ssh"], 255, "", "Connection reset"),
            subprocess.CompletedProcess(["ssh"], 0, "STARTED 12345\n", ""),
            subprocess.CompletedProcess(
                ["ssh"],
                0,
                json.dumps({"alive": True, "exit_code": None, "offset": 10, "has_more": False, "chunk": "line1\npart"}),
                "",
            ),
            subprocess.CompletedProcess(["ssh"], 255, "", "Broken pipe"),
            subprocess.TimeoutExpired(["ssh"], 30),
            subprocess.CompletedProcess(
                ["ssh"],
                0,
                json.dumps({"alive": False, "exit_code": 0, "offset": 25, "has_more": False, "chunk": "-two\nline3\n"}),
                "",
            ),
            subprocess.CompletedProcess(["ssh"], 255, "", "Connection closed"),
            subprocess.CompletedProcess(["ssh"], 0, result_json, ""),
        ]
        call_idx = {"i": 0}

        def fake_run(*_args, **_kwargs):
            item = responses[call_idx["i"]]
            call_idx["i"] += 1
            if isinstance(item, Exception):
                raise item
            return item

        streamed: list[str] = []
        with patch("mr_loop.reviewer.subprocess.run", side_effect=fake_run):
            res, raw_log, _remote_path = client.run_cx_review(meta, 1, sync, on_output_line=streamed.append)

        self.assertEqual(res.verdict, "PASS")
        self.assertEqual(res.reviewed_sha, "a" * 40)
        self.assertIn("line1", streamed)
        self.assertIn("part-two", streamed)
        self.assertIn("line3", streamed)
        self.assertTrue(any("自动重连中" in line for line in streamed))
        self.assertTrue(any("已重新连上" in line for line in streamed))
        self.assertIn("exit=0", raw_log)
        self.assertEqual(call_idx["i"], len(responses))


class TestArbiterAndReviewPlanner(unittest.TestCase):
    def test_arbiter_hard_locks_p0_p1_and_guards_low_confidence_defer(self) -> None:
        from mr_loop.arbiter import DiffStats, run_arbiter_triage

        cfg = LoopConfig(arbiter_enabled=True, arbiter_tool="agy")
        meta = MrMeta(iid=303, title="Arbiter test", source_branch="feat/a", target_branch="master", head_sha="a" * 40)
        res = ReviewResult(
            verdict="FAIL",
            reviewed_sha="a" * 40,
            summary="1 P1 + 2 P2",
            issues=[
                ReviewIssue("I-1", "P1", "auth.py", 10, "权限漏判", "detail", "fix"),
                ReviewIssue("I-2", "P2", "backfill.py", 20, "不同 IPv6 源站复用已完成检查点", "detail", "fix"),
                ReviewIssue("I-3", "P2", "ui.tsx", 30, "罕见组合边缘态", "detail", "fix"),
            ],
        )

        # Arbiter tries to defer both P2s, one with high confidence + valid category, one with medium confidence
        fake_resp = json.dumps(
            {
                "summary": "降级 1 项过度防御，另 1 项置信度中等",
                "decisions": [
                    {
                        "id": "I-2",
                        "action": "DEFER",
                        "category": "over_defensive_edge",
                        "confidence": "high",
                        "reason": "与实际单源站部署无关的过度防御假设",
                    },
                    {
                        "id": "I-3",
                        "action": "DEFER",
                        "category": "over_defensive_edge",
                        "confidence": "medium",
                        "reason": "不太确定是否影响真实用户",
                    },
                ],
            },
            ensure_ascii=False,
        )

        with tempfile.TemporaryDirectory() as tmp:
            with patch("mr_loop.arbiter._invoke_arbiter_cli", return_value=(fake_resp, "raw-arb")):
                out = run_arbiter_triage(
                    cfg,
                    meta,
                    round_num=2,
                    head_sha="a" * 40,
                    review_result=res,
                    rounds=[],
                    prior_deferred=[],
                    diff_stats=DiffStats(available=False),
                    sandbox_cwd=Path(tmp),
                )

            # P1 is hard-locked to FIX
            self.assertEqual([i.id for i in out.fix_issues], ["I-1"])
            # High-confidence valid P2 is DEFER
            self.assertEqual([d["id"] for d in out.deferred_issues], ["I-2"])
            # Medium-confidence DEFER is caught by guardrail and escalated in R2+
            self.assertEqual([i.id for i in out.escalate_issues], ["I-3"])

            # Fail-safe on Arbiter CLI failure: keeps all issues as FIX
            with patch("mr_loop.arbiter._invoke_arbiter_cli", side_effect=RuntimeError("cli down")):
                out_err = run_arbiter_triage(
                    cfg,
                    meta,
                    round_num=2,
                    head_sha="a" * 40,
                    review_result=res,
                    rounds=[],
                    prior_deferred=[],
                    diff_stats=DiffStats(available=False),
                    sandbox_cwd=Path(tmp),
                )
            self.assertEqual({i.id for i in out_err.fix_issues}, {"I-1", "I-2", "I-3"})
            self.assertEqual(out_err.deferred_issues, [])

    def test_review_strategy_planner_and_supplementary_audit_cap(self) -> None:
        from mr_loop.arbiter import DiffStats, plan_review_strategy, should_run_supplementary_full_audit

        cfg = LoopConfig(r1_full_high_enabled=True, final_full_audit_enabled=True, final_audit_effort="high", max_extra_full_audits=1)

        # R1 normal MR -> L3_FULL_HIGH upfront
        with patch(
            "mr_loop.arbiter.compute_git_diff_stats",
            return_value=DiffStats(total_lines=180, file_count=4, files=["a.py", "b.py", "c.py", "d.py"], available=True),
        ):
            p1 = plan_review_strategy(cfg, worktree=Path("."), base_sha="0" * 40, head_sha="1" * 40, prev_reviewed_sha="", round_num=1)
        self.assertEqual(p1.tier, "L3_FULL_HIGH")
        self.assertEqual(p1.effort, "high")

        # R2 tiny non-high-risk fix -> L1_MICRO (low effort)
        with patch(
            "mr_loop.arbiter.compute_git_diff_stats",
            return_value=DiffStats(total_lines=25, file_count=1, files=["ui.tsx"], high_risk_files=[], available=True),
        ):
            p2 = plan_review_strategy(cfg, worktree=Path("."), base_sha="0" * 40, head_sha="2" * 40, prev_reviewed_sha="1" * 40, round_num=2)
        self.assertEqual(p2.tier, "L1_MICRO")
        self.assertEqual(p2.effort, "low")

        # After R1 already ran L3_FULL_HIGH, small cumulative repair (40 lines) -> NO duplicate full audit!
        with patch(
            "mr_loop.arbiter.compute_git_diff_stats",
            return_value=DiffStats(total_lines=40, file_count=2, files=["ui.tsx", "a.py"], available=True),
        ):
            need, _reason = should_run_supplementary_full_audit(
                cfg,
                worktree=Path("."),
                head_sha="2" * 40,
                current_plan=p2,
                last_full_high_sha="1" * 40,
                extra_full_audits_used=0,
            )
        self.assertFalse(need)

        # Large cumulative repair (320 lines) -> triggers 1 supplementary full audit, then capped
        with patch(
            "mr_loop.arbiter.compute_git_diff_stats",
            return_value=DiffStats(total_lines=320, file_count=6, files=["a.py"] * 6, available=True),
        ):
            need_big, _ = should_run_supplementary_full_audit(
                cfg, worktree=Path("."), head_sha="3" * 40, current_plan=p2, last_full_high_sha="1" * 40, extra_full_audits_used=0
            )
            need_capped, _ = should_run_supplementary_full_audit(
                cfg, worktree=Path("."), head_sha="4" * 40, current_plan=p2, last_full_high_sha="3" * 40, extra_full_audits_used=1
            )
        self.assertTrue(need_big)
        self.assertFalse(need_capped)

    def test_orchestrator_three_ai_flow_defers_edge_p2_and_passes(self) -> None:
        from mr_loop.arbiter import DiffStats
        from mr_loop.feishu import format_mr_notification
        from mr_loop.server import WorkbenchManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg = LoopConfig(
                review_mode="local",
                state_dir=tmp,
                max_rounds=5,
                fixer="agy",
                r1_full_high_enabled=True,
                final_full_audit_enabled=True,
                final_audit_effort="high",
                arbiter_enabled=True,
                arbiter_tool="agy",
                feishu_notify_enabled=False,
            )
            sha1, sha2, base_sha = "1" * 40, "2" * 40, "0" * 40
            meta1 = MrMeta(iid=404, title="Three AI Flow", source_branch="feat/3ai", target_branch="master", head_sha=sha1)
            meta2 = MrMeta(iid=404, title="Three AI Flow", source_branch="feat/3ai", target_branch="master", head_sha=sha2)
            syncs = [
                SyncResult("/rev/mr-404", "/rev/mr-404", "/rev/mr-404/repo", sha1, base_sha, sha1),
                SyncResult("/rev/mr-404", "/rev/mr-404", "/rev/mr-404/repo", sha2, base_sha, sha2),
            ]
            # R1 upfront high full audit finds 1 real P1 + 1 over-defensive P2
            reviews = [
                (
                    ReviewResult(
                        "FAIL",
                        sha1,
                        "R1 全量发现 1 P1 + 1 P2",
                        [
                            ReviewIssue("R1-01", "P1", "core.py", 12, "空指针崩溃", "detail", "fix"),
                            ReviewIssue("R1-02", "P2", "backfill.py", 88, "极端 IPv6 组合假设", "detail", "fix"),
                        ],
                    ),
                    "raw-r1",
                    "/r1.json",
                ),
                (ReviewResult("PASS", sha2, "R2 验收通过", []), "raw-r2", "/r2.json"),
            ]
            arbiter_resp = json.dumps(
                {
                    "summary": "保留 P1 必修，降级备案 1 项过度防御 P2",
                    "decisions": [
                        {
                            "id": "R1-02",
                            "action": "DEFER",
                            "category": "over_defensive_edge",
                            "confidence": "high",
                            "reason": "过度防御极端假设",
                        }
                    ],
                },
                ensure_ascii=False,
            )

            seen_fixer_issue_ids: list[str] = []

            def fake_fixer(_cfg, _meta, _rnd, _wt, _sha, rev_res, **_kw):
                seen_fixer_issue_ids.extend([i.id for i in rev_res.issues])
                return (FixOutcome("agy", "conv-404", sha1, sha2, True, "fixed P1", "fixlog"), "prompt")

            with (
                patch("mr_loop.reviewer.LocalReviewClient.fetch_mr_meta", side_effect=[meta1, meta2]),
                patch("mr_loop.orchestrator.resolve_local_worktree", return_value=Path(tmp)),
                patch("mr_loop.reviewer.LocalReviewClient.sync_review_worktree", side_effect=syncs),
                patch("mr_loop.reviewer.LocalReviewClient.run_cx_review", side_effect=reviews),
                patch("mr_loop.reviewer.LocalReviewClient.write_review_markdown"),
                patch("mr_loop.arbiter._invoke_arbiter_cli", return_value=(arbiter_resp, "arbiter-raw")),
                patch("mr_loop.arbiter.compute_git_diff_stats", side_effect=[
                    DiffStats(total_lines=200, file_count=4, files=["core.py"], available=True),  # R1
                    DiffStats(total_lines=20, file_count=1, files=["core.py"], available=True),   # R2 inc
                    DiffStats(total_lines=20, file_count=1, files=["core.py"], available=True),   # cum since R1
                ]),
                patch("mr_loop.orchestrator.run_local_fixer", side_effect=fake_fixer),
            ):
                st = run_mr_loop(cfg, MrTarget(iid=404))

            self.assertEqual(st.status, "PASSED")
            self.assertEqual(st.current_round, 2)
            self.assertEqual(seen_fixer_issue_ids, ["R1-01"])  # Deferred P2 was NOT sent to fixer!
            self.assertEqual(len(st.deferred_issues), 1)
            self.assertEqual(st.deferred_issues[0]["id"], "R1-02")
            self.assertIn("备案边缘项", format_mr_notification(st))

            # Recall deferred issue removes it and sends message
            mgr = WorkbenchManager(cfg)
            with patch.object(mgr, "send_user_message", return_value={"mode": "started"}) as mock_send:
                mgr.recall_deferred_issue(404, issue_id="R1-02")
            mock_send.assert_called_once()
            reloaded = MrRunState.load(cfg.runs_path, 404)
            self.assertEqual(reloaded.deferred_issues, [])

    def test_arbiter_cli_fast_agy_flags_structured_output_and_eof_retry(self) -> None:
        from mr_loop.arbiter import _invoke_arbiter_cli

        cfg = LoopConfig(arbiter_tool="agy", arbiter_effort="low")
        seen_cmds: list[list[str]] = []
        responses = [
            subprocess.CompletedProcess(
                ["agy"], 1, "", 'error: Eligibility check failed: Post "https://example": EOF'
            ),
            subprocess.CompletedProcess(
                ["agy"],
                0,
                json.dumps(
                    {
                        "conversation_id": "c-1",
                        "status": "SUCCESS",
                        "response": "ignored",
                        "structured_output": {
                            "summary": "快速裁决完成",
                            "decisions": [
                                {
                                    "id": "P2-1",
                                    "action": "FIX",
                                    "category": "core_bug",
                                    "confidence": "high",
                                    "reason": "真实缺陷",
                                }
                            ],
                        },
                    },
                    ensure_ascii=False,
                ),
                "",
            ),
        ]

        def fake_run(cmd, **_kw):
            seen_cmds.append(cmd)
            return responses[len(seen_cmds) - 1]

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch("mr_loop.arbiter.shutil.which", return_value="/usr/local/bin/agy"),
                patch("mr_loop.arbiter.time.sleep"),
                patch("mr_loop.arbiter.subprocess.run", side_effect=fake_run),
            ):
                text, _raw = _invoke_arbiter_cli(cfg, "judge prompt", Path(tmp))

        self.assertEqual(len(seen_cmds), 2)
        self.assertIn("--effort", seen_cmds[0])
        self.assertIn("low", seen_cmds[0])
        self.assertIn("--disable-slash-commands", seen_cmds[0])
        self.assertIn("--json-schema", seen_cmds[0])
        parsed = json.loads(text)
        self.assertEqual(parsed["summary"], "快速裁决完成")
        self.assertEqual(parsed["decisions"][0]["action"], "FIX")

    def test_local_fixer_retries_transient_eof_once(self) -> None:
        from mr_loop.local_fixer import run_local_fixer

        cfg = LoopConfig(fixer="agy", reuse_fix_session=True)
        meta = MrMeta(iid=505, title="EOF retry", source_branch="feat/r", target_branch="master", head_sha="1" * 40)
        res = ReviewResult("FAIL", "1" * 40, "1 P2", [ReviewIssue("R1-1", "P2", "a.py", 1, "t", "d", "s")])

        git_calls = [
            subprocess.CompletedProcess(["git"], 0, "1" * 40 + "\n", ""),  # head_before
            subprocess.CompletedProcess(["git"], 0, "1" * 40 + "\n", ""),  # cur_head on retry check
            subprocess.CompletedProcess(["git"], 0, "", ""),  # status --porcelain clean on retry check
            subprocess.CompletedProcess(["git"], 0, "feat/r\n", ""),  # branch --show-current
            subprocess.CompletedProcess(["git"], 0, "", ""),  # status --porcelain post-fix
            subprocess.CompletedProcess(["git"], 0, "2" * 40 + "\n", ""),  # head_after
            subprocess.CompletedProcess(["git"], 0, "", ""),  # fetch origin
            subprocess.CompletedProcess(["git"], 0, "2" * 40 + "\n", ""),  # rev-parse origin/feat/r
        ]
        agy_calls = [
            subprocess.CompletedProcess(["agy"], 1, "", 'error: Eligibility check failed: Post "...": EOF'),
            subprocess.CompletedProcess(["agy"], 0, json.dumps({"conversation_id": "conv-505", "response": "done"}), ""),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch("mr_loop.local_fixer._git", side_effect=git_calls),
                patch("mr_loop.local_fixer.time.sleep"),
                patch("mr_loop.local_fixer.subprocess.run", side_effect=agy_calls),
            ):
                outcome, _prompt = run_local_fixer(cfg, meta, 1, Path(tmp), "1" * 40, res)

        self.assertTrue(outcome.made_commit)
        self.assertEqual(outcome.head_sha_after, "2" * 40)
        self.assertEqual(outcome.session_id, "conv-505")


if __name__ == "__main__":
    unittest.main()
