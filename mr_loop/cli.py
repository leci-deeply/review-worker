from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path

from .config import LoopConfig
from .models import MrRunState
from .orchestrator import BatchState, MrTarget, run_batch
from .reviewer import create_review_client
from .server import create_server

_MR_URL_RE = re.compile(r"/merge_requests/([1-9][0-9]*)(?:[/?#].*)?$")


def parse_mr_spec(spec: str) -> MrTarget:
    raw = spec.strip()
    explicit_wt: str | None = None
    if "=" in raw and not raw.startswith("http"):
        left, right = raw.split("=", 1)
        raw = left.strip()
        explicit_wt = right.strip() or None

    if raw.startswith("!"):
        raw = raw[1:]
    if raw.isdigit():
        return MrTarget(iid=int(raw), explicit_worktree=explicit_wt)

    m = _MR_URL_RE.search(raw)
    if m:
        return MrTarget(iid=int(m.group(1)), explicit_worktree=explicit_wt)

    raise argparse.ArgumentTypeError(
        f"无法解析 MR 参数 `{spec}`，支持格式：1515、!1515、MR 链接 或 1515=/本地worktree路径"
    )


def parse_session_bindings(items: list[str] | None) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"--session 参数格式应为 <MR号>=<会话ID>，收到: {item}")
        left, right = item.split("=", 1)
        iid = parse_mr_spec(left).iid
        mapping[iid] = right.strip()
    return mapping


def format_status_table(states: list[MrRunState]) -> str:
    if not states:
        return "暂无运行记录。"
    headers = ["MR", "Branch", "SHA", "Round", "Phase", "Status", "P0/1/2/3", "Fixer/Session", "Note"]
    rows: list[list[str]] = []
    for s in sorted(states, key=lambda x: x.mr_iid):
        c = s.last_counts or {}
        cnt = f"{c.get('P0', 0)}/{c.get('P1', 0)}/{c.get('P2', 0)}/{c.get('P3', 0)}"
        branch = s.source_branch or "-"
        if len(branch) > 28:
            branch = branch[:25] + "..."
        sha = s.current_sha[:8] if s.current_sha else "-"
        rnd = f"R{s.current_round}/{s.max_rounds}" if s.current_round else f"0/{s.max_rounds}"
        sess = f"{s.fixer_tool}:{s.fixer_session_id[:8]}" if s.fixer_session_id else s.fixer_tool
        note = (s.stop_reason or s.title or "").replace("\n", " ")
        if len(note) > 42:
            note = note[:39] + "..."
        rows.append([f"!{s.mr_iid}", branch, sha, rnd, s.phase, s.status, cnt, sess, note])

    widths = [len(h) for h in headers]
    for r in rows:
        for i, col in enumerate(r):
            widths[i] = max(widths[i], len(col))

    def fmt_row(cols: list[str]) -> str:
        return "  ".join(col.ljust(widths[i]) for i, col in enumerate(cols))

    out = [fmt_row(headers), "  ".join("-" * w for w in widths)]
    out.extend(fmt_row(r) for r in rows)
    return "\n".join(out)


def _apply_common_overrides(cfg: LoopConfig, args: argparse.Namespace) -> LoopConfig:
    if getattr(args, "review_mode", None):
        cfg.review_mode = args.review_mode
    if getattr(args, "fixer", None):
        cfg.fixer = args.fixer
    if getattr(args, "workers", None):
        cfg.max_workers = args.workers
    if getattr(args, "max_rounds", None):
        cfg.max_rounds = args.max_rounds
    if getattr(args, "fail_on", None):
        cfg.fail_on = [s.strip().upper() for s in args.fail_on.split(",") if s.strip()]
    if getattr(args, "fresh_fix", False):
        cfg.reuse_fix_session = False
    if getattr(args, "review_model", None):
        cfg.review_model = args.review_model
    if getattr(args, "fixer_model", None):
        cfg.fixer_model = args.fixer_model
    if getattr(args, "fixer_effort", None):
        cfg.fixer_effort = args.fixer_effort
    if getattr(args, "review_sandbox", None):
        cfg.review_sandbox = args.review_sandbox
    if getattr(args, "review_prompt_file", None):
        cfg.review_extra_instructions = Path(args.review_prompt_file).read_text(encoding="utf-8")
    if getattr(args, "unsafe_skip_permissions", False):
        cfg.unsafe_skip_permissions = True
    if getattr(args, "local_repo", None):
        cfg.local_repo = args.local_repo
    if getattr(args, "state_dir", None):
        cfg.state_dir = args.state_dir
    return cfg


def _spawn_background(argv: list[str], cfg: LoopConfig, batch_id: str) -> int:
    cfg.batches_path.mkdir(parents=True, exist_ok=True)
    log_path = cfg.batches_path / f"{batch_id}.log"
    child_args = [a for a in argv if a not in ("--bg", "--background")]
    child_args.extend(["--batch-id", batch_id])

    env = os.environ.copy()
    env["MR_LOOP_BG_LOG"] = str(log_path)

    entry_script = Path(__file__).resolve().parent.parent / "bin" / "mr-loop"
    with open(log_path, "ab") as log_file:
        proc = subprocess.Popen(
            [sys.executable, str(entry_script), *child_args],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    print(f"已在后台启动批次 `{batch_id}` (PID={proc.pid})")
    print(f"- 日志文件: {log_path}")
    print(f"- 查看进度: mr-loop status {batch_id}")
    print(f"- 实时看板: mr-loop watch {batch_id}")
    print(f"- 停止批次: mr-loop stop {batch_id}")
    return 0


def cmd_run(args: argparse.Namespace, raw_argv: list[str]) -> int:
    cfg = _apply_common_overrides(LoopConfig.load(), args)
    batch_id = args.batch_id or f"batch-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    if args.bg:
        return _spawn_background(raw_argv, cfg, batch_id)

    sessions = parse_session_bindings(args.session)
    targets = [parse_mr_spec(s) for s in args.mrs]
    for t in targets:
        if t.iid in sessions:
            t.initial_session_id = sessions[t.iid]

    print(
        f"启动批次 `{batch_id}`: {len(targets)} 个 MR "
        f"(并发={min(cfg.max_workers, len(targets))}, fixer={cfg.fixer}, "
        f"reuse_session={cfg.reuse_fix_session}, max_rounds={cfg.max_rounds}, "
        f"fail_on={','.join(cfg.fail_on)})"
    )
    results = run_batch(
        cfg,
        targets,
        batch_id=batch_id,
        resume_existing=args.resume_existing,
        dry_run=args.dry_run,
        log_path=os.environ.get("MR_LOOP_BG_LOG", ""),
    )
    print("\n=== 批次结束汇总 ===")
    print(format_status_table(list(results.values())))
    for iid, st in sorted(results.items()):
        summary = cfg.runs_path / f"mr-{iid}" / "summary.md"
        print(f"  MR !{iid} [{st.status}] -> {summary}")
    return 0 if all(s.status == "PASSED" for s in results.values()) else 1


def cmd_list(args: argparse.Namespace) -> int:
    cfg = _apply_common_overrides(LoopConfig.load(), args)
    client = create_review_client(cfg)
    mrs = client.list_open_mrs(author=args.author or "", limit=args.limit)
    if not mrs:
        print("没有找到符合条件的 opened MR。")
        return 0
    print(f"GitLab opened MR（共 {len(mrs)} 条）：")
    for m in mrs:
        print(f"  !{m.iid:<5} [{m.author or '-':<12}] {m.source_branch} -> {m.target_branch}  {m.title}")
    return 0


def _load_states_for_selector(cfg: LoopConfig, selector: str | None) -> tuple[BatchState | None, list[MrRunState]]:
    if selector:
        batch_file = cfg.batches_path / f"{selector}.json"
        if batch_file.is_file():
            batch = BatchState.load(batch_file)
            states = []
            for iid in batch.mr_iids:
                st = MrRunState.load(cfg.runs_path, iid)
                if st:
                    states.append(st)
            return batch, states
        iid = parse_mr_spec(selector).iid
        st = MrRunState.load(cfg.runs_path, iid)
        return None, ([st] if st else [])

    # No selector: show all known runs
    states = []
    if cfg.runs_path.is_dir():
        for state_file in sorted(cfg.runs_path.glob("mr-*/state.json")):
            iid_str = state_file.parent.name.removeprefix("mr-")
            if iid_str.isdigit():
                st = MrRunState.load(cfg.runs_path, int(iid_str))
                if st:
                    states.append(st)
    return None, states


def cmd_status(args: argparse.Namespace) -> int:
    cfg = _apply_common_overrides(LoopConfig.load(), args)
    batch, states = _load_states_for_selector(cfg, args.target)
    if batch:
        print(
            f"批次: {batch.batch_id} | 状态: {batch.status} | PID: {batch.pid} | "
            f"开始: {batch.started_at}"
        )
        if batch.log_path:
            print(f"日志: {batch.log_path}")
    print(format_status_table(states))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    cfg = _apply_common_overrides(LoopConfig.load(), args)
    try:
        while True:
            batch, states = _load_states_for_selector(cfg, args.target)
            if sys.stdout.isatty():
                sys.stdout.write("\033[2J\033[H")
            header = f"MR Review Loop 实时看板 ({datetime.now().strftime('%H:%M:%S')})"
            if batch:
                header += f"  [{batch.batch_id}: {batch.status}]"
            print(header)
            print(format_status_table(states))
            if states and all(s.status not in ("QUEUED", "RUNNING") for s in states):
                if not batch or batch.status != "RUNNING":
                    print("\n所有 MR 已结束。")
                    return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def cmd_report(args: argparse.Namespace) -> int:
    cfg = _apply_common_overrides(LoopConfig.load(), args)
    iid = parse_mr_spec(args.mr).iid
    mr_dir = cfg.runs_path / f"mr-{iid}"
    if args.round:
        path = mr_dir / f"round-{args.round}" / "review_report.md"
    else:
        path = mr_dir / "summary.md"
    if not path.is_file():
        print(f"未找到报告文件: {path}", file=sys.stderr)
        return 1
    print(path.read_text(encoding="utf-8"))
    if not args.round:
        st = MrRunState.load(cfg.runs_path, iid)
        if st and st.rounds:
            last_md = Path(st.rounds[-1].review_report_path)
            if last_md.is_file():
                print("--- 最新一轮详细审查报告 ---\n")
                print(last_md.read_text(encoding="utf-8"))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = _apply_common_overrides(LoopConfig.load(), args)
    httpd, _manager = create_server(cfg, host=args.host, port=args.port)
    url = f"http://{args.host}:{args.port}/"
    mode_desc = f"ssh:{cfg.remote_host}" if cfg.review_mode == "ssh" else "local"
    print(f"mr-loop 可视化工作台已启动: {url}", flush=True)
    print(f"- 仓库: {cfg.local_repo} | 审查模式: {mode_desc} | 默认 fixer: {cfg.fixer}", flush=True)
    print("- 按 Ctrl+C 停止服务", flush=True)
    if args.open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止 mr-loop 工作台。")
    finally:
        httpd.server_close()
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    cfg = _apply_common_overrides(LoopConfig.load(), args)
    batch_file = cfg.batches_path / f"{args.target}.json"
    if batch_file.is_file():
        batch = BatchState.load(batch_file)
        for iid in batch.mr_iids:
            p = cfg.runs_path / f"mr-{iid}" / "STOP"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("stop\n", encoding="utf-8")
        try:
            os.kill(batch.pid, signal.SIGTERM)
            print(f"已向批次 {batch.batch_id} (PID={batch.pid}) 发送停止信号。")
        except ProcessLookupError:
            print(f"批次 {batch.batch_id} (PID={batch.pid}) 已不在运行，已写入停止标记。")
        return 0

    iid = parse_mr_spec(args.target).iid
    p = cfg.runs_path / f"mr-{iid}" / "STOP"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("stop\n", encoding="utf-8")
    print(f"已为 MR !{iid} 写入停止标记（将在当前阶段结束后安全停止）。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mr-loop",
        description="多 MR 自动循环调度器：独立 Codex 审查 <-> 专属修复会话（支持单机与远程 SSH）",
    )
    parser.add_argument("--local-repo", help="本地 Git 主仓库路径")
    parser.add_argument("--state-dir", help="状态与日志目录")
    parser.add_argument("--review-mode", choices=["local", "ssh"], help="审查运行模式（local 单机 / ssh 远端）")

    sub = parser.add_subparsers(dest="command", required=True)

    def add_run_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("mrs", nargs="+", help="MR 列表：支持 1515、!1515、MR URL 或 1515=/本地worktree路径")
        p.add_argument("-j", "--workers", type=int, help="并行处理 MR 数量（默认 3）")
        p.add_argument("--fixer", choices=["agy", "claude", "codex", "cz"], help="修复工具（agy/claude/codex）")
        p.add_argument("--max-rounds", type=int, help="单 MR 最大 review-fix 轮次（默认 5）")
        p.add_argument("--fail-on", help="阻断通过的严重级别，逗号分隔（默认 P0,P1,P2）")
        p.add_argument("--fresh-fix", action="store_true", help="禁用修复会话复用，每轮都新开修复会话")
        p.add_argument(
            "--session",
            action="append",
            help="绑定已有本机修复会话（可重复）：<MR号>=<conversation_id/session_id>",
        )
        p.add_argument("--review-model", help="覆盖 D1 cx review 使用的模型")
        p.add_argument("--fixer-model", help="覆盖本机 fixer 使用的模型")
        p.add_argument("--fixer-effort", help="覆盖本机 fixer 推理强度")
        p.add_argument(
            "--review-sandbox",
            choices=["read-only", "workspace-write"],
            help="D1 cx 审查沙箱模式（默认 read-only）",
        )
        p.add_argument("--review-prompt-file", help="附加自定义审查要点文件（Markdown/纯文本）")
        p.add_argument(
            "--unsafe-skip-permissions",
            action="store_true",
            help="给本机 agy/claude 传递 --dangerously-skip-permissions（全自动无确认）",
        )
        p.add_argument("--bg", "--background", dest="bg", action="store_true", help="后台运行整个批次")
        p.add_argument("--dry-run", action="store_true", help="只做 MR 元数据、本机 worktree 与 D1 同步预检，不调 LLM")
        p.add_argument("--batch-id", help=argparse.SUPPRESS)

    p_run = sub.add_parser("run", help="启动一个或多个 MR 的自动 Review-Fix 闭环")
    add_run_flags(p_run)
    p_run.set_defaults(resume_existing=False, func=cmd_run)

    p_resume = sub.add_parser("resume", help="继续暂停/受阻/达上限的 MR（自动复用原修复会话）")
    add_run_flags(p_resume)
    p_resume.set_defaults(resume_existing=True, func=cmd_run)

    p_list = sub.add_parser("list", help="列出 GitLab 当前 opened MR")
    p_list.add_argument("--author", help="按作者用户名过滤")
    p_list.add_argument("--limit", type=int, default=20, help="返回条数（默认 20）")
    p_list.set_defaults(func=cmd_list)

    p_status = sub.add_parser("status", help="查看所有 MR 或指定批次/MR 的当前状态表")
    p_status.add_argument("target", nargs="?", help="可选：batch_id 或 MR 编号")
    p_status.set_defaults(func=cmd_status)

    p_watch = sub.add_parser("watch", help="实时刷新看板直到所有 MR 结束")
    p_watch.add_argument("target", nargs="?", help="可选：batch_id 或 MR 编号")
    p_watch.add_argument("--interval", type=float, default=3.0, help="刷新间隔秒数（默认 3）")
    p_watch.set_defaults(func=cmd_watch)

    p_report = sub.add_parser("report", help="查看指定 MR 的汇总报告或某轮详细审查报告")
    p_report.add_argument("mr", help="MR 编号或链接")
    p_report.add_argument("--round", type=int, help="查看指定轮次的详细 review 报告")
    p_report.set_defaults(func=cmd_report)

    p_serve = sub.add_parser("serve", help="启动本机可视化 MR 接力工作台（Web 页面）")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=18890, help="监听端口（默认 18890）")
    p_serve.add_argument("--open", dest="open_browser", action="store_true", help="启动后自动打开浏览器")
    p_serve.add_argument("--fixer", choices=["agy", "claude", "codex", "cz"], help="覆盖默认修复工具")
    p_serve.set_defaults(func=cmd_serve)

    p_stop = sub.add_parser("stop", help="安全停止运行中的批次或单个 MR")
    p_stop.add_argument("target", help="batch_id 或 MR 编号")
    p_stop.set_defaults(func=cmd_stop)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if args.command in ("run", "resume"):
        return args.func(args, raw_argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
