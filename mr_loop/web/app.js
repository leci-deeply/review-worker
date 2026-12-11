(() => {
  const state = {
    tasks: [],
    selectedIid: null,
    selectedDetail: null,
    lastFeedSig: "",
    filter: "all",
    search: "",
    fixer: "agy",
    settings: { fixer: "agy", max_workers: 3, max_rounds: 5 },
    logPaneOpen: true,
    logKind: "codex", // codex | orchestrator | custom
    customLogSpec: null,
    pickerItems: [],
    pickerSelected: new Set(),
    sse: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(v) {
    return String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 2600);
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `请求失败 (${res.status})`);
    return data;
  }

  function statusInfo(status) {
    switch (status) {
      case "QUEUED":
        return { label: "排队中", cls: "badge-running" };
      case "RUNNING":
        return { label: "运行中", cls: "badge-running" };
      case "PASSED":
        return { label: "已通过", cls: "badge-passed" };
      case "BLOCKED":
        return { label: "需介入", cls: "badge-blocked" };
      case "MAX_ROUNDS":
        return { label: "达轮次上限", cls: "badge-blocked" };
      case "FAILED":
        return { label: "异常", cls: "badge-failed" };
      default:
        return { label: "已停止", cls: "badge-idle" };
    }
  }

  function currentStepText(item) {
    if (item.status === "QUEUED") return "等待并发槽位";
    if (item.status === "RUNNING") {
      const active = (item.nodes || []).find((n) => n.status === "running");
      const r = item.current_round ? `R${item.current_round}/${item.max_rounds} ` : "";
      return active ? `${r}${active.label}` : `${r}执行中`;
    }
    if (item.status === "PASSED") return `R${item.current_round || 1} · 0 P0/P1/P2`;
    if (item.stop_reason) return item.stop_reason.slice(0, 28);
    return item.source_branch || "待启动";
  }

  function formatTime(iso) {
    if (!iso) return "";
    const m = iso.match(/T(\d{2}:\d{2}:\d{2})/);
    return m ? m[1] : iso;
  }

  function renderSeverityBadges(counts, compact = false) {
    if (!counts) return "";
    const p0 = counts.P0 || 0;
    const p1 = counts.P1 || 0;
    const p2 = counts.P2 || 0;
    const p3 = counts.P3 || 0;
    if (compact && p0 + p1 + p2 === 0) return `<span class="sev sev-zero">0 阻断</span>`;
    const out = [];
    if (!compact || p0) out.push(`<span class="sev sev-P0">P0:${p0}</span>`);
    if (!compact || p1) out.push(`<span class="sev sev-P1">P1:${p1}</span>`);
    if (!compact || p2) out.push(`<span class="sev sev-P2">P2:${p2}</span>`);
    if (p3) out.push(`<span class="sev sev-P3">P3:${p3}</span>`);
    return out.join(" ");
  }

  function matchesFilter(item, f) {
    if (f === "merged") return !!item.merged;
    if (item.merged) return false;
    if (f === "all") return true;
    if (f === "running") return item.is_active || ["RUNNING", "QUEUED"].includes(item.status);
    if (f === "attention") return ["BLOCKED", "MAX_ROUNDS", "FAILED"].includes(item.status);
    if (f === "passed") return item.status === "PASSED";
    return true;
  }

  function renderSidebar() {
    let cAll = 0, cRun = 0, cAtt = 0, cPass = 0, cMerged = 0;
    for (const t of state.tasks) {
      if (t.merged) {
        cMerged++;
        continue;
      }
      cAll++;
      if (t.is_active || ["RUNNING", "QUEUED"].includes(t.status)) cRun++;
      else if (["BLOCKED", "MAX_ROUNDS", "FAILED"].includes(t.status)) cAtt++;
      else if (t.status === "PASSED") cPass++;
    }
    $("cnt-all").textContent = cAll;
    $("cnt-running").textContent = cRun;
    $("cnt-attention").textContent = cAtt;
    $("cnt-passed").textContent = cPass;
    $("cnt-merged").textContent = cMerged;

    const q = state.search.trim().toLowerCase();
    const list = state.tasks.filter((t) => {
      if (!matchesFilter(t, state.filter)) return false;
      if (!q) return true;
      return `${t.mr_iid} !${t.mr_iid} ${t.title || ""} ${t.source_branch || ""}`.toLowerCase().includes(q);
    });

    const container = $("task-list");
    if (!list.length) {
      const emptyMsg =
        state.filter === "merged"
          ? "暂无已合并归档的 MR"
          : state.tasks.length
            ? "当前筛选下无任务"
            : "暂无任务，请在上方输入 MR 链接。";
      container.innerHTML = `<p class="list-empty">${emptyMsg}</p>`;
      return;
    }

    container.innerHTML = list
      .map((t) => {
        const si = t.merged ? { label: "已合并", cls: "badge-passed" } : statusInfo(t.status);
        const sel = t.mr_iid === state.selectedIid ? "selected" : "";
        const isActive = t.is_active || ["RUNNING", "QUEUED"].includes(t.status);
        const mergeBtn = isActive
          ? ""
          : `<button type="button" class="task-merge-btn ${t.merged ? "is-merged" : ""}" data-toggle-merged="${t.mr_iid}" data-next-merged="${t.merged ? "0" : "1"}" title="${t.merged ? "移回待处理列表" : "标记已合并（从当前列表隐藏）"}" aria-label="${t.merged ? "移回待处理列表" : "标记已合并"}">${t.merged ? "↩" : "✓"}</button>`;
        return `
          <div class="task-card ${sel}" role="button" tabindex="0" data-select-iid="${t.mr_iid}">
            <div class="task-card-top">
              <span class="task-id">!${t.mr_iid}</span>
              <div class="task-card-actions">
                <span class="badge ${si.cls}">${si.label}</span>
                ${mergeBtn}
              </div>
            </div>
            <div class="task-title">${esc(t.title || `MR !${t.mr_iid}`)}</div>
            <div class="task-foot">
              <span>${esc(currentStepText(t))}</span>
              <span class="mono">${esc((t.current_sha || "").slice(0, 7))}</span>
            </div>
          </div>`;
      })
      .join("");
  }

  function renderNodes(nodes) {
    const icons = { pending: "○", running: "●", done: "✓", blocked: "!", failed: "✕" };
    $("pipeline-nodes").innerHTML = (nodes || [])
      .map(
        (n) => `
      <li class="node-item ${esc(n.status || "pending")}">
        <div class="node-top"><span>${icons[n.status] || "○"}</span><span>${esc(n.label)}</span></div>
        <div class="node-sub">${esc(n.detail || (n.status === "pending" ? "待执行" : ""))}</div>
      </li>`
      )
      .join("");
  }

  function renderFeedItem(evt) {
    const shaBadge = evt.sha_after
      ? `<span class="meta-item mono">${esc(evt.sha.slice(0, 8))} → ${esc(evt.sha_after.slice(0, 8))}</span>`
      : evt.sha
        ? `<span class="meta-item mono">${esc(evt.sha.slice(0, 8))}</span>`
        : "";
    const durBadge = evt.duration_seconds ? `<span class="meta-item">${evt.duration_seconds}s</span>` : "";

    let extra = "";
    if (evt.kind === "review") {
      const vBadge =
        evt.verdict === "PASS"
          ? `<span class="badge badge-passed">通过</span>`
          : evt.verdict === "BLOCKED"
            ? `<span class="badge badge-blocked">受阻</span>`
            : `<span class="badge badge-failed">发现问题</span>`;
      const counts = renderSeverityBadges(evt.counts, false);

      let issuesHtml = "";
      if (evt.issues && evt.issues.length) {
        issuesHtml = `<div class="issue-list">${evt.issues
          .map((is) => {
            const loc = is.line > 0 ? `${is.file}:${is.line}` : is.file;
            const human = is.needs_human_decision ? `<span class="badge badge-blocked">需拍板</span>` : "";
            return `
              <div class="issue-row">
                <div class="issue-row-head">
                  <span class="sev sev-${esc(is.severity)}">${esc(is.severity)}</span>
                  <span class="issue-row-title">${esc(is.id ? `${is.id} · ` : "")}${esc(is.title)}</span>
                  <span class="issue-row-loc">${esc(loc)}</span>
                  ${human}
                </div>
                <p class="issue-row-text">${esc(is.detail)}</p>
                ${is.suggestion ? `<p class="issue-row-suggest">建议：${esc(is.suggestion)}</p>` : ""}
              </div>`;
          })
          .join("")}</div>`;
      }

      const logKind = (evt.log_ref && evt.log_ref.kind) || "review";
      const logLabel = logKind === "final_review" ? `R${evt.log_ref.round} 最终全量终审日志` : `R${evt.log_ref.round} Codex 审查日志`;
      const logBtn = evt.log_ref && evt.log_ref.round
        ? `<div class="inline-log">
            <button type="button" class="btn-link" data-load-log='${esc(JSON.stringify({ kind: logKind, round: evt.log_ref.round, label: logLabel }))}'>在右侧查看 ${esc(logLabel)}</button>
          </div>`
        : "";

      return `
        <article class="feed-card role-cx kind-review">
          <div class="feed-head">
            <div class="feed-title-wrap">
              <span class="feed-title">${esc(evt.title)}</span>
              ${vBadge}
              ${counts}
              ${shaBadge}
            </div>
            <span class="feed-time">${esc(formatTime(evt.ts))}</span>
          </div>
          <div class="feed-body">${esc(evt.body || "")}</div>
          ${issuesHtml}
          ${logBtn}
        </article>`;
    }

    if (evt.kind === "arbiter") {
      const vBadge =
        evt.verdict === "PASS"
          ? `<span class="badge badge-passed">可收敛放行</span>`
          : evt.verdict === "BLOCKED"
            ? `<span class="badge badge-blocked">需人工拍板</span>`
            : `<span class="badge badge-running">已分诊转修</span>`;
      let decHtml = "";
      if (evt.issues && evt.issues.length) {
        decHtml = `<div class="issue-list">${evt.issues
          .map((is) => {
            const loc = is.line > 0 ? `${is.file}:${is.line}` : is.file;
            const act = String(is.arbiter_action || "FIX").toUpperCase();
            const actBadge =
              act === "DEFER"
                ? `<span class="badge badge-idle">降级备案</span>`
                : act === "ESCALATE"
                  ? `<span class="badge badge-blocked">交人拍板</span>`
                  : `<span class="badge badge-failed">必修</span>`;
            const recallBtn =
              act === "DEFER"
                ? `<button type="button" class="btn-link" data-recall-deferred='${esc(JSON.stringify({ id: is.id || "", file: is.file || "", title: is.title || "" }))}'>退回必修</button>`
                : "";
            return `
              <div class="issue-row">
                <div class="issue-row-head">
                  ${actBadge}
                  <span class="sev sev-${esc(is.severity || "P2")}">${esc(is.severity || "P2")}</span>
                  <span class="issue-row-title">${esc(is.id ? `${is.id} · ` : "")}${esc(is.title)}</span>
                  <span class="issue-row-loc">${esc(loc || "")}</span>
                  ${recallBtn}
                </div>
                <p class="issue-row-text">${esc(is.detail || "")}</p>
              </div>`;
          })
          .join("")}</div>`;
      }
      const logBtn = evt.log_ref && evt.log_ref.round
        ? `<div class="inline-log">
            <button type="button" class="btn-link" data-load-log='${esc(JSON.stringify({ kind: evt.log_ref.kind || "arbiter", round: evt.log_ref.round, label: `R${evt.log_ref.round} 裁决 AI 日志` }))}'>在右侧查看裁决日志</button>
          </div>`
        : "";
      return `
        <article class="feed-card role-arbiter kind-arbiter">
          <div class="feed-head">
            <div class="feed-title-wrap">
              <span class="feed-title">${esc(evt.title)}</span>
              ${vBadge}
              ${shaBadge}
              ${durBadge}
            </div>
            <span class="feed-time">${esc(formatTime(evt.ts))}</span>
          </div>
          <div class="feed-body">${esc(evt.body || "")}</div>
          ${decHtml}
          ${logBtn}
        </article>`;
    }

    if (evt.kind === "fix") {
      const logSpec = evt.log_ref && evt.log_ref.path
        ? JSON.stringify({ path: evt.log_ref.path, label: "本机修复日志" })
        : evt.log_ref && evt.log_ref.round
          ? JSON.stringify({ kind: "fix", round: evt.log_ref.round, label: `R${evt.log_ref.round} 本机修复日志` })
          : "";
      const logBtn = logSpec
        ? `<div class="inline-log">
            <button type="button" class="btn-link" data-load-log='${esc(logSpec)}'>在右侧查看修复日志</button>
          </div>`
        : "";
      return `
        <article class="feed-card role-fixer kind-fix">
          <div class="feed-head">
            <div class="feed-title-wrap">
              <span class="feed-title">${esc(evt.title)}</span>
              ${shaBadge}
              ${durBadge}
            </div>
            <span class="feed-time">${esc(formatTime(evt.ts))}</span>
          </div>
          <div class="feed-body">${esc(evt.body || "")}</div>
          ${logBtn}
        </article>`;
    }

    return `
      <article class="feed-card role-${esc(evt.role || "system")} kind-${esc(evt.kind || "status")}">
        <div class="feed-head">
          <div class="feed-title-wrap">
            <span class="feed-title">${esc(evt.title)}</span>
            ${shaBadge}
          </div>
          <span class="feed-time">${esc(formatTime(evt.ts))}</span>
        </div>
        <div class="feed-body">${esc(evt.body || "")}</div>
      </article>`;
  }

  function getLatestUnresolvedReview(d) {
    if (!d || d.status === "PASSED" || !Array.isArray(d.timeline) || !d.timeline.length) return null;
    const blockingSevs = new Set((state.settings.fail_on || ["P0", "P1", "P2"]).map((s) => s.toUpperCase()));
    for (let i = d.timeline.length - 1; i >= 0; i--) {
      const evt = d.timeline[i];
      if (evt.kind === "fix" && evt.sha_after) {
        // Already committed a fix after any earlier review
        return null;
      }
      if (evt.kind === "review") {
        const blocking = (evt.issues || []).filter((is) => blockingSevs.has(String(is.severity || "").toUpperCase()));
        if (blocking.length > 0) {
          return { evt, blocking };
        }
        return null;
      }
    }
    return null;
  }

  function buildQuickFixPrompt(d, reviewInfo) {
    const { evt, blocking } = reviewInfo;
    const rnd = evt.round_num ? `第 ${evt.round_num} 轮` : "最新一轮";
    const lines = [
      `请继续修复${rnd}独立审查确认的 ${blocking.length} 个阻断问题，补充回归测试并提交推送到原 MR 分支：`,
    ];
    blocking.forEach((is, idx) => {
      const loc = is.line > 0 ? `${is.file}:${is.line}` : is.file;
      lines.push(`${idx + 1}. [${is.severity}] ${loc} ${is.title}`);
      if (is.detail) lines.push(`   详情：${is.detail}`);
      if (is.suggestion) lines.push(`   建议：${is.suggestion}`);
    });
    return lines.join("\n");
  }

  function renderStage() {
    const d = state.selectedDetail;
    if (!d) {
      $("empty-note").hidden = false;
      $("detail-view").hidden = true;
      return;
    }

    $("empty-note").hidden = true;
    $("detail-view").hidden = false;

    const si = d.merged ? { label: "已合并", cls: "badge-passed" } : statusInfo(d.status);
    const isActive = d.is_active || ["RUNNING", "QUEUED"].includes(d.status);

    const statusEl = $("detail-status");
    statusEl.textContent = si.label;
    statusEl.className = `badge ${si.cls}`;

    const mergeBtn = $("btn-toggle-merged");
    mergeBtn.hidden = isActive;
    mergeBtn.textContent = d.merged ? "↩ 取消已合并" : "✓ 已合并";
    mergeBtn.title = d.merged ? "移回待处理列表" : "标记为已合并并从当前列表移出";

    const iidEl = $("detail-iid");
    iidEl.textContent = `!${d.mr_iid}`;
    iidEl.href = d.web_url || "#";

    $("detail-title").textContent = d.title || `MR !${d.mr_iid}`;
    $("detail-branch").textContent = d.source_branch ? `${d.source_branch} → ${d.target_branch || "master"}` : "分支待同步";
    $("detail-sha").textContent = d.current_sha ? d.current_sha.slice(0, 10) : "-";
    $("detail-round").textContent = d.current_round ? `R${d.current_round}/${d.max_rounds}` : `上限 ${d.max_rounds} 轮`;

    const sessEl = $("detail-session");
    if (d.fixer_session_id) {
      sessEl.hidden = false;
      sessEl.textContent = `${d.fixer_tool || "agy"}:${d.fixer_session_id.slice(0, 8)}`;
    } else {
      sessEl.hidden = true;
    }

    const cntEl = $("detail-counts");
    if (d.current_round > 0) {
      cntEl.hidden = false;
      cntEl.innerHTML = renderSeverityBadges(d.last_counts, false);
    } else {
      cntEl.hidden = true;
    }

    $("btn-run-loop").hidden = isActive;
    $("btn-run-loop").textContent = d.current_round > 0 ? "重审最新提交" : "启动审查";
    $("btn-stop-loop").hidden = !isActive;

    renderNodes(d.nodes);

    $("composer-input").placeholder = isActive
      ? "运行中可留言排队，当前节点结束后自动带入下一轮修复"
      : `发给 ${state.fixer}：补充修改、口径拍板或追问代码（有新提交自动触发新一轮复审）`;

    const unresolved = !isActive ? getLatestUnresolvedReview(d) : null;
    const fillBtn = $("btn-carry-fill");
    const runBtn = $("btn-carry-run");
    if (unresolved) {
      const cnt = unresolved.blocking.length;
      fillBtn.hidden = false;
      runBtn.hidden = false;
      fillBtn.textContent = `带入问题 (${cnt})`;
      runBtn.textContent = `一键修复并复审 (${cnt})`;
    } else {
      fillBtn.hidden = true;
      runBtn.hidden = true;
    }

    const feed = $("relay-feed");
    const feedSig = `${d.mr_iid}|${(d.timeline || []).length}|${isActive ? "1" : "0"}|${isActive ? currentStepText(d) : d.status}`;
    if (feedSig !== state.lastFeedSig) {
      state.lastFeedSig = feedSig;
      const nearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80;

      let html = (d.timeline || []).map(renderFeedItem).join("");
      if (isActive) {
        html += `
          <div class="running-notice">
            <span>正在执行：${esc(currentStepText(d))}</span>
            <button type="button" class="btn-link" data-open-log="1">查看日志</button>
          </div>`;
      } else if (!html) {
        html = `
          <article class="feed-card">
            <div class="feed-head"><span class="feed-title">MR !${d.mr_iid} 已就绪</span></div>
            <div class="feed-body">${esc((d.description || "点击右上角「启动审查」开始独立 Codex 审查闭环，或在下方直接输入指令。").slice(0, 1000))}</div>
          </article>`;
      }
      feed.innerHTML = html;
      if (nearBottom) feed.scrollTop = feed.scrollHeight;
    }
  }

  function setFixer(fixer) {
    state.fixer = fixer;
    document.querySelectorAll("#fixer-pills .fixer-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.fixer === fixer);
    });
    if (state.selectedDetail) renderStage();
  }

  async function loadTasks() {
    try {
      const data = await api("/api/mrs");
      state.tasks = data.items || [];
      if (data.settings) {
        state.settings = data.settings;
        setFixer(data.settings.fixer || "agy");
      }
      renderSidebar();
      if (state.selectedIid) {
        await selectTask(state.selectedIid);
      } else if (state.tasks.length) {
        const firstActive = state.tasks.find((t) => !t.merged) || state.tasks[0];
        await selectTask(firstActive.mr_iid);
      } else {
        renderStage();
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  async function selectTask(iid) {
    state.selectedIid = iid;
    state.lastFeedSig = "";
    state.customLogSpec = null;
    $("sidebar").classList.remove("open");
    renderSidebar();
    try {
      state.selectedDetail = await api(`/api/mrs/${iid}`);
      renderStage();
      if (state.logPaneOpen) await refreshCodexPane();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function launchByText(rawText, { dryRun = false, errorEl, submitBtn }) {
    errorEl.hidden = true;
    const trimmed = rawText.trim();
    if (!trimmed) {
      errorEl.textContent = "请输入至少一个 GitLab MR 链接或编号。";
      errorEl.hidden = false;
      return false;
    }
    const prevLabel = submitBtn.textContent;
    submitBtn.disabled = true;
    submitBtn.textContent = "启动中…";
    try {
      const res = await api("/api/mrs/start", {
        method: "POST",
        body: JSON.stringify({
          input: trimmed,
          fixer: state.fixer,
          dry_run: dryRun,
          add_rounds: 3,
          resume_existing: true,
        }),
      });
      const first = (res.started && res.started[0]) || (res.skipped_already_running && res.skipped_already_running[0]);
      await loadTasks();
      if (first) await selectTask(first);
      showToast(res.started && res.started.length ? `已启动 ${res.started.map((x) => `!${x}`).join(" ")}` : "该 MR 已在运行中");
      return true;
    } catch (err) {
      errorEl.textContent = err.message;
      errorEl.hidden = false;
      return false;
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = prevLabel;
    }
  }

  function updateLogTabsUI() {
    document.querySelectorAll("#codex-log-tabs .codex-tab").forEach((b) => {
      const on = !state.customLogSpec && b.dataset.logKind === state.logKind;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", String(on));
    });
    $("codex-pane-title").textContent = state.customLogSpec
      ? state.customLogSpec.label || "历史日志"
      : state.logKind === "codex"
        ? "Codex 日志"
        : "调度日志";
  }

  async function refreshCodexPane() {
    if (!state.selectedIid) return;
    updateLogTabsUI();
    const pre = $("codex-log-pre");
    try {
      const qs = new URLSearchParams();
      if (state.customLogSpec) {
        if (state.customLogSpec.kind) qs.set("kind", state.customLogSpec.kind);
        if (state.customLogSpec.round) qs.set("round", String(state.customLogSpec.round));
        if (state.customLogSpec.path) qs.set("path", state.customLogSpec.path);
      } else {
        qs.set("kind", state.logKind);
      }
      const data = await api(`/api/mrs/${state.selectedIid}/logs?${qs.toString()}`);
      let text = data.content || "";
      if (!text && !state.customLogSpec && state.logKind === "codex") {
        // Fallback to orchestrator log while waiting for first codex output
        const fb = await api(`/api/mrs/${state.selectedIid}/logs?kind=orchestrator`);
        text = fb.content ? `[等待 Codex 输出，以下为调度流水]\n${fb.content}` : "等待 Codex 日志输出…";
      }
      pre.textContent = text || "暂无日志";
      pre.scrollTop = pre.scrollHeight;
    } catch (err) {
      pre.textContent = `日志读取失败：${err.message}`;
    }
  }

  function toggleLogPane(force = null) {
    state.logPaneOpen = force === null ? !state.logPaneOpen : force;
    $("codex-pane").hidden = !state.logPaneOpen;
    $("workspace-split").classList.toggle("log-collapsed", !state.logPaneOpen);
    $("btn-toggle-log").textContent = state.logPaneOpen ? "隐藏日志" : "展开日志";
    if (state.logPaneOpen) refreshCodexPane();
  }

  function connectSSE() {
    if (state.sse) state.sse.close();
    const es = new EventSource("/api/events");
    state.sse = es;
    es.addEventListener("hello", () => {
      $("sse-dot").className = "conn-dot online";
      $("sse-status").textContent = "已连接";
    });
    es.onerror = () => {
      $("sse-dot").className = "conn-dot offline";
      $("sse-status").textContent = "连接中断，重连中";
    };
    es.addEventListener("state", (e) => {
      const payload = JSON.parse(e.data);
      const summary = { ...payload };
      delete summary.timeline;
      delete summary.rounds;
      const idx = state.tasks.findIndex((t) => t.mr_iid === payload.mr_iid);
      if (idx >= 0) state.tasks[idx] = { ...state.tasks[idx], ...summary };
      else state.tasks.unshift(summary);
      renderSidebar();
      if (state.selectedIid === payload.mr_iid) {
        state.selectedDetail = payload;
        renderStage();
      }
    });
  }

  // Top launch form (single unified entry)
  $("launch-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("mr-link-input");
    const ok = await launchByText(input.value, {
      errorEl: $("launch-error"),
      submitBtn: $("btn-launch-start"),
    });
    if (ok) input.value = "";
  });
  $("btn-launch-dry").addEventListener("click", async () => {
    const input = $("mr-link-input");
    const ok = await launchByText(input.value, {
      dryRun: true,
      errorEl: $("launch-error"),
      submitBtn: $("btn-launch-dry"),
    });
    if (ok) input.value = "";
  });

  // Sidebar interactions
  $("btn-menu").addEventListener("click", () => $("sidebar").classList.toggle("open"));
  $("status-filters").addEventListener("click", (e) => {
    const btn = e.target.closest(".tab-btn");
    if (!btn) return;
    document.querySelectorAll("#status-filters .tab-btn").forEach((b) => {
      const on = b === btn;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", String(on));
    });
    state.filter = btn.dataset.filter;
    renderSidebar();
  });
  $("task-search").addEventListener("input", (e) => {
    state.search = e.target.value;
    renderSidebar();
  });
  async function toggleMerged(iid, nextMerged) {
    try {
      const updated = await api(`/api/mrs/${iid}/merged`, {
        method: "POST",
        body: JSON.stringify({ merged: nextMerged }),
      });
      const idx = state.tasks.findIndex((t) => t.mr_iid === iid);
      if (idx >= 0) state.tasks[idx] = { ...state.tasks[idx], merged: !!updated.merged, merged_at: updated.merged_at || "" };
      if (state.selectedIid === iid && state.selectedDetail) {
        state.selectedDetail = { ...state.selectedDetail, merged: !!updated.merged, merged_at: updated.merged_at || "" };
      }
      renderSidebar();
      if (nextMerged && state.filter !== "merged" && state.selectedIid === iid) {
        const nextVisible = state.tasks.find((t) => matchesFilter(t, state.filter));
        if (nextVisible) {
          await selectTask(nextVisible.mr_iid);
        } else {
          state.selectedIid = null;
          state.selectedDetail = null;
          renderStage();
        }
      } else {
        renderStage();
      }
      showToast(nextMerged ? `已将 !${iid} 移入「已合并」` : `已将 !${iid} 移回列表`);
    } catch (err) {
      showToast(err.message);
    }
  }

  $("task-list").addEventListener("click", (e) => {
    const mergeBtn = e.target.closest("[data-toggle-merged]");
    if (mergeBtn) {
      e.stopPropagation();
      toggleMerged(Number(mergeBtn.dataset.toggleMerged), mergeBtn.dataset.nextMerged === "1");
      return;
    }
    const card = e.target.closest("[data-select-iid]");
    if (card) selectTask(Number(card.dataset.selectIid));
  });
  $("task-list").addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    if (e.target.closest("[data-toggle-merged]")) return;
    const card = e.target.closest("[data-select-iid]");
    if (card) {
      e.preventDefault();
      selectTask(Number(card.dataset.selectIid));
    }
  });

  // Detail actions
  $("btn-toggle-merged").addEventListener("click", () => {
    if (!state.selectedIid || !state.selectedDetail) return;
    toggleMerged(state.selectedIid, !state.selectedDetail.merged);
  });
  $("btn-run-loop").addEventListener("click", async () => {
    if (!state.selectedIid) return;
    const btn = $("btn-run-loop");
    btn.disabled = true;
    try {
      await api(`/api/mrs/${state.selectedIid}/review`, {
        method: "POST",
        body: JSON.stringify({ fixer: state.fixer, add_rounds: 3 }),
      });
      showToast(`已启动 !${state.selectedIid} 审查闭环`);
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  $("btn-stop-loop").addEventListener("click", async () => {
    if (!state.selectedIid) return;
    try {
      await api(`/api/mrs/${state.selectedIid}/stop`, { method: "POST", body: "{}" });
      showToast(`已请求停止 !${state.selectedIid}`);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("btn-copy-cli").addEventListener("click", async () => {
    const d = state.selectedDetail;
    if (!d) return;
    const wt = d.local_worktree || state.settings.local_repo || ".";
    const tool = d.fixer_tool || state.fixer || "agy";
    let cmd = `cd ${wt} && `;
    if (tool === "claude") cmd += d.fixer_session_id ? `claude --resume ${d.fixer_session_id}` : "claude";
    else if (tool === "codex") cmd += d.fixer_session_id ? `codex resume ${d.fixer_session_id}` : "codex";
    else if (tool === "cz") cmd += d.fixer_session_id ? `cz --resume ${d.fixer_session_id}` : "cz";
    else cmd += d.fixer_session_id ? `agy --conversation ${d.fixer_session_id}` : "agy";
    try {
      await navigator.clipboard.writeText(cmd);
      showToast(`已复制：${cmd}`);
    } catch {
      window.prompt("复制以下命令到终端：", cmd);
    }
  });

  $("btn-toggle-log").addEventListener("click", () => toggleLogPane());
  $("btn-log-refresh").addEventListener("click", () => refreshCodexPane());
  $("codex-log-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest(".codex-tab");
    if (!btn) return;
    state.customLogSpec = null;
    state.logKind = btn.dataset.logKind;
    refreshCodexPane();
  });

  // Feed delegated clicks
  $("relay-feed").addEventListener("click", async (e) => {
    if (e.target.closest("[data-open-log]")) {
      toggleLogPane(true);
      return;
    }
    const logBtn = e.target.closest("[data-load-log]");
    if (logBtn && state.selectedIid) {
      state.customLogSpec = JSON.parse(logBtn.dataset.loadLog);
      toggleLogPane(true);
      return;
    }
    const recallBtn = e.target.closest("[data-recall-deferred]");
    if (recallBtn && state.selectedIid) {
      const spec = JSON.parse(recallBtn.dataset.recallDeferred);
      recallBtn.disabled = true;
      try {
        const res = await api(`/api/mrs/${state.selectedIid}/recall-deferred`, {
          method: "POST",
          body: JSON.stringify({ ...spec, fixer: state.fixer }),
        });
        showToast(res.mode === "queued" ? "已退回必修并加入排队" : `已退回必修并发送给 ${state.fixer}`);
      } catch (err) {
        showToast(err.message);
      } finally {
        recallBtn.disabled = false;
      }
    }
  });

  // Composer
  $("fixer-pills").addEventListener("click", (e) => {
    const btn = e.target.closest(".fixer-btn");
    if (btn) setFixer(btn.dataset.fixer);
  });

  async function sendComposer() {
    if (!state.selectedIid) return;
    const errEl = $("composer-error");
    errEl.hidden = true;
    const input = $("composer-input");
    const text = input.value.trim();
    if (!text) return;
    const btn = $("btn-composer-send");
    btn.disabled = true;
    try {
      const res = await api(`/api/mrs/${state.selectedIid}/message`, {
        method: "POST",
        body: JSON.stringify({ message: text, fixer: state.fixer }),
      });
      input.value = "";
      showToast(res.mode === "queued" ? "已排队，当前节点结束后带入" : `已发给本机 ${state.fixer}`);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    } finally {
      btn.disabled = false;
    }
  }

  $("btn-carry-fill").addEventListener("click", () => {
    const d = state.selectedDetail;
    const unresolved = getLatestUnresolvedReview(d);
    if (!unresolved) return;
    const input = $("composer-input");
    input.value = buildQuickFixPrompt(d, unresolved);
    input.focus();
    input.scrollTop = input.scrollHeight;
    showToast(`已带入 ${unresolved.blocking.length} 个未修问题，可直接编辑或回车发送`);
  });

  $("btn-carry-run").addEventListener("click", async () => {
    const d = state.selectedDetail;
    const unresolved = getLatestUnresolvedReview(d);
    if (!unresolved || !state.selectedIid) return;
    const btn = $("btn-carry-run");
    const errEl = $("composer-error");
    errEl.hidden = true;
    btn.disabled = true;
    const prevLabel = btn.textContent;
    btn.textContent = "发送中…";
    try {
      const text = buildQuickFixPrompt(d, unresolved);
      await api(`/api/mrs/${state.selectedIid}/message`, {
        method: "POST",
        body: JSON.stringify({ message: text, fixer: state.fixer }),
      });
      showToast(`已带入 ${unresolved.blocking.length} 个问题发给本机 ${state.fixer} 修复并复审`);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    } finally {
      btn.disabled = false;
      btn.textContent = prevLabel;
    }
  });

  $("composer-form").addEventListener("submit", (e) => {
    e.preventDefault();
    sendComposer();
  });
  $("composer-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendComposer();
    }
  });

  // GitLab Picker Dialog (on-demand)
  const gitlabDlg = $("gitlab-dialog");
  function renderPickerList() {
    const q = $("picker-search").value.trim().toLowerCase();
    const rows = state.pickerItems.filter((it) => {
      if (!q) return true;
      return `${it.mr_iid} !${it.mr_iid} ${it.title || ""} ${it.source_branch || ""}`.toLowerCase().includes(q);
    });
    const listEl = $("picker-list");
    if (!rows.length) {
      listEl.innerHTML = `<p class="list-empty">没有符合条件的 opened MR</p>`;
    } else {
      listEl.innerHTML = rows
        .map((it) => {
          const checked = state.pickerSelected.has(it.mr_iid) ? "checked" : "";
          const disabled = it.is_active ? "disabled" : "";
          const badge = it.is_active ? `<span class="badge badge-running">运行中</span>` : "";
          return `
            <label class="picker-row">
              <input type="checkbox" data-pick-iid="${it.mr_iid}" ${checked} ${disabled}>
              <div class="picker-row-body">
                <div class="picker-row-top">
                  <span>!${it.mr_iid}</span>
                  <span class="meta-item">${esc(it.author || "-")}</span>
                  ${badge}
                </div>
                <div class="picker-row-title">${esc(it.title)}</div>
                <div class="picker-row-branch mono">${esc(it.source_branch)} → ${esc(it.target_branch)}</div>
              </div>
            </label>`;
        })
        .join("");
    }
    const n = state.pickerSelected.size;
    $("picker-selected-info").textContent = `已选 ${n} 条`;
    $("btn-gitlab-confirm").disabled = n === 0;
  }

  async function loadGitlabPicker() {
    const errEl = $("picker-error");
    errEl.hidden = true;
    const btn = $("btn-picker-refresh");
    btn.disabled = true;
    btn.textContent = "加载中…";
    try {
      const author = $("picker-author").value;
      const data = await api(`/api/gitlab/mrs?author=${encodeURIComponent(author)}&refresh=1`);
      state.pickerItems = data.items || [];
      if (data.error) {
        errEl.textContent = data.error;
        errEl.hidden = false;
      }
      renderPickerList();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    } finally {
      btn.disabled = false;
      btn.textContent = "刷新";
    }
  }

  $("btn-pick-gitlab").addEventListener("click", () => {
    state.pickerSelected.clear();
    $("picker-author").value = state.settings.default_author || "";
    gitlabDlg.showModal();
    loadGitlabPicker();
  });
  $("btn-gitlab-close").addEventListener("click", () => gitlabDlg.close());
  $("btn-gitlab-cancel").addEventListener("click", () => gitlabDlg.close());
  $("btn-picker-refresh").addEventListener("click", () => loadGitlabPicker());
  $("picker-author").addEventListener("change", () => loadGitlabPicker());
  $("picker-search").addEventListener("input", () => renderPickerList());
  $("picker-list").addEventListener("change", (e) => {
    const cb = e.target.closest("[data-pick-iid]");
    if (!cb) return;
    const iid = Number(cb.dataset.pickIid);
    if (cb.checked) state.pickerSelected.add(iid);
    else state.pickerSelected.delete(iid);
    renderPickerList();
  });
  $("btn-gitlab-confirm").addEventListener("click", async () => {
    const iids = Array.from(state.pickerSelected);
    if (!iids.length) return;
    const btn = $("btn-gitlab-confirm");
    btn.disabled = true;
    try {
      const res = await api("/api/mrs/start", {
        method: "POST",
        body: JSON.stringify({ iids, fixer: state.fixer, add_rounds: 3, resume_existing: true }),
      });
      gitlabDlg.close();
      await loadTasks();
      if (res.started && res.started[0]) await selectTask(res.started[0]);
      showToast(`已启动 ${iids.map((x) => `!${x}`).join(" ")}`);
    } catch (err) {
      $("picker-error").textContent = err.message;
      $("picker-error").hidden = false;
    } finally {
      btn.disabled = false;
    }
  });

  // Settings Dialog
  const settingsDlg = $("settings-dialog");
  $("btn-settings").addEventListener("click", async () => {
    $("settings-error").hidden = true;
    try {
      const s = await api("/api/settings");
      state.settings = s;
      const f = $("settings-form");
      f.review_mode.value = s.review_mode || "local";
      f.default_author.value = s.default_author || "";
      f.fixer.value = s.fixer || "agy";
      f.fixer_effort.value = s.fixer_effort || "medium";
      f.max_workers.value = s.max_workers || 3;
      f.max_rounds.value = s.max_rounds || 5;
      f.review_sandbox.value = s.review_sandbox || "workspace-write";
      f.review_effort.value = s.review_effort || "medium";
      f.arbiter_tool.value = s.arbiter_tool || "agy";
      f.max_extra_full_audits.value = s.max_extra_full_audits ?? 1;
      f.arbiter_enabled.checked = s.arbiter_enabled !== false;
      f.r1_full_high_enabled.checked = s.r1_full_high_enabled !== false;
      f.final_full_audit_enabled.checked = s.final_full_audit_enabled !== false;
      f.reuse_fix_session.checked = s.reuse_fix_session !== false;
      f.unsafe_skip_permissions.checked = !!s.unsafe_skip_permissions;
      f.feishu_notify_enabled.checked = s.feishu_notify_enabled !== false;
      settingsDlg.showModal();
    } catch (err) {
      showToast(err.message);
    }
  });
  $("btn-settings-close").addEventListener("click", () => settingsDlg.close());
  $("btn-settings-cancel").addEventListener("click", () => settingsDlg.close());
  $("btn-test-feishu").addEventListener("click", async () => {
    const btn = $("btn-test-feishu");
    const errEl = $("settings-error");
    errEl.hidden = true;
    btn.disabled = true;
    btn.textContent = "发送中…";
    try {
      await api("/api/settings/test-feishu", { method: "POST", body: "{}" });
      showToast("飞书测试通知已发送，请查看飞书消息");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    } finally {
      btn.disabled = false;
      btn.textContent = "发飞书测试";
    }
  });
  $("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    const errEl = $("settings-error");
    errEl.hidden = true;
    try {
      const updated = await api("/api/settings", {
        method: "POST",
        body: JSON.stringify({
          review_mode: f.review_mode.value,
          default_author: f.default_author.value.trim(),
          fixer: f.fixer.value,
          fixer_effort: f.fixer_effort.value,
          max_workers: Number(f.max_workers.value),
          max_rounds: Number(f.max_rounds.value),
          review_sandbox: f.review_sandbox.value,
          review_effort: f.review_effort.value,
          arbiter_tool: f.arbiter_tool.value,
          max_extra_full_audits: Number(f.max_extra_full_audits.value),
          arbiter_enabled: f.arbiter_enabled.checked,
          r1_full_high_enabled: f.r1_full_high_enabled.checked,
          final_full_audit_enabled: f.final_full_audit_enabled.checked,
          reuse_fix_session: f.reuse_fix_session.checked,
          unsafe_skip_permissions: f.unsafe_skip_permissions.checked,
          feishu_notify_enabled: f.feishu_notify_enabled.checked,
        }),
      });
      state.settings = updated;
      setFixer(updated.fixer);
      settingsDlg.close();
      showToast("设置已保存");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    }
  });

  connectSSE();
  loadTasks();
})();
