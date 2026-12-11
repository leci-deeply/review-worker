# mr-review-loop

多 MR 自动代码审查与修复工作台（CLI + 零依赖 Web 界面）。

把重复的「独立 `codex` 审查 → 回开发对话改代码并推送 → 新开干净 `codex` 复审」做成自动闭环：同时支持**单机运行**（一台电脑或一台服务器完成全部审查和修复）和**跨机 SSH 运行**（本机修复 ↔ 远端服务器独立审查）。

## 核心特性

- **零外部依赖**：仅使用 Python 3.10+ 标准库与原生 HTML/CSS/JS，克隆即用。
- **硬隔离上下文**：
  - **审查端（Codex）**：每轮均启动全新无历史上下文的 `codex exec --ephemeral --output-schema`，输出结构化 JSON（`PASS | FAIL | BLOCKED` + `P0–P3` 问题清单）。
  - **修复端（Claude Code / Codex / AGY）**：不同 MR 使用独立 Git worktree 与独立会话；同一 MR 默认复用专属修复会话（可在设置关闭）。
- **两阶段审查（中间快速增量 + 终审全量门禁）**：
  - 首轮全量审查 `base..HEAD`，后续修复轮用全新 Codex 会话按 `review_effort`（默认 `medium`）定向复审 `上轮 SHA..最新 SHA` 增量修改，缩短每轮等待。
  - 通过前默认强制执行一次 `high` 强度的**最终全量终审**（`final_full_audit_enabled: true`），重扫完整 `base..HEAD` 并结合最小复现脚本核查跨事务/回调状态一致性、多步发布回滚原子性、SQL 与代码大小写语义及前端极端视口/刷新等高频漏检项；终审通过后再二次核验 GitLab 最新提交 SHA 一致才置为 `PASSED`。
- **可视化 Web 工作台（`mr-loop serve`）**：
  - 顶部单入口直接输入一个或多个 GitLab MR 链接/编号启动，或按需从 GitLab 列表勾选。
  - 左右分栏：左侧为 6 节点状态流 + 接力对话卡片 + 底部常驻输入框（随时插话、拍板、排队留言、一键带入未修问题）；右侧按需查看 Codex 与调度日志。
- **安全护栏与可选通知**：
  - 脏工作区拦截、分支分叉拒绝强推、连续 2 轮同问题熔断、轮次上限暂停；绝不新建分支/新 MR、不自动合并、不自动部署。
  - 可选接入飞书通知（通过 `lark-cli` 在 MR 结束态时提醒）。

## 快速开始（单机模式：一台电脑或一台服务器）

### 1. 前置条件
- Python 3.10+、`git`
- 已登录的 `codex` CLI（用于独立审查，也可兼作修复工具）
- 修复端 CLI：`claude`、`codex` 或 `agy` 任选其一
- GitLab Personal Access Token（具备 `read_api` 权限；也可不配 Token，退化为 `git ls-remote` 获取 MR SHA）

### 2. 安装与配置

```bash
git clone <your-repo-url> mr-review-loop
cd mr-review-loop

# 复制单机配置模板（config.json 已在 .gitignore 中，不会误提交）
cp config.example.json config.json
```

编辑 `config.json`，填入你的仓库路径与 GitLab 项目：

```json
{
  "review_mode": "local",
  "local_repo": "/path/to/your/repo",
  "gitlab_host": "gitlab.example.com",
  "gitlab_project": "group/project",
  "fixer": "claude",
  "review_effort": "medium",
  "final_full_audit_enabled": true,
  "final_audit_effort": "high",
  "fixer_effort": "medium"
}
```

设置 GitLab Token（或在 `config.json` 指定 `gitlab_token_path`）：

```bash
export GITLAB_TOKEN="glpat-..."
```

可选安装为全局命令：

```bash
pip install -e .
# 或直接软链：ln -sf "$(pwd)/bin/mr-loop" ~/.local/bin/mr-loop
```

### 3. 启动 Web 工作台

```bash
mr-loop serve --host 127.0.0.1 --port 18890 --open
```

如果在无桌面环境的 Linux 服务器上运行，本机用 SSH 端口转发打开：

```bash
ssh -N -L 127.0.0.1:18890:127.0.0.1:18890 user@your-server
# 然后在本机浏览器打开 http://127.0.0.1:18890/
```

## 跨机 SSH 模式（本机修复 ↔ 远端服务器审查）

参考 `config.remote-ssh.example.json`，将 `review_mode` 设为 `"ssh"` 并配置 `remote_host`、`remote_workdir`、`remote_repo_dir`、`remote_reviews_root`、`remote_codex_bin` 等字段即可。

如果 MR 描述中写明了远端已有审查目录（例如 `review 代码目录：/srv/workspace/reviews/<name>/repo`），工具会在校验目录干净后优先复用该目录，并把本工具生成的临时文件存放在 `<review_root>/.mr-loop/` 下，不覆盖已有记录。

跨机 SSH 审查默认采用**远端后台脱离终端运行 + 本机短连接轮询自动重连**：切换 VPN 或网络闪断导致 SSH `exit 255` 时，远端 Codex 会在服务器后台继续执行，本机网络恢复后自动重连并取回结果，不中断整条审查任务。

## CLI 常用命令

```bash
# 查看 GitLab opened MR
mr-loop list --limit 20

# 无模型预检（校验本地工作区与审查目录 SHA 对齐）
mr-loop run 123 124 --dry-run

# 批量并行跑闭环（支持 --bg 后台运行）
mr-loop run 123 124 -j 3 --fixer claude
mr-loop run 123 124 -j 3 --bg

# 绑定已有修复会话 ID
mr-loop run 123 --session 123=<session_id>

# 状态 / 实时看板 / 汇总报告 / 续跑 / 安全停止
mr-loop status
mr-loop watch
mr-loop report 123
mr-loop resume 123 --max-rounds 8
mr-loop stop 123
```

## 飞书通知（可选）

在 `config.json` 开启 `"feishu_notify_enabled": true`，并配置 `feishu_cli`（已登录的 `lark-cli` 路径）与 `feishu_recipient`（或环境变量 `FEISHU_USER_ID`）。每条 MR 在结束态（`PASSED` / `BLOCKED` / `MAX_ROUNDS` / `FAILED`）时发送一次通知；也可在页面右上角「⚙ 默认设置」点击「发飞书测试」验证。

## 目录结构

```text
mr_loop/
  config.py        # 配置加载（支持 local 与 ssh 两种审查模式）
  models.py        # 状态模型、6 节点定义与 OpenAI Strict JSON Schema
  reviewer.py      # LocalReviewClient（单机）与 SSHReviewClient（跨机）
  local_fixer.py   # Git worktree 安全护栏与 agy / claude / codex 修复器
  orchestrator.py  # 多 MR 并发闭环状态机与熔断逻辑
  feishu.py        # 可选飞书通知（lark-cli）
  server.py        # 零依赖 HTTP + SSE 服务
  cli.py           # 命令行入口
  web/             # 原生 HTML / CSS / JS 可视化工作台
tests/
  test_mr_loop.py  # 单元测试
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
