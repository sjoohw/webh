/**
 * DVC/SRAM2 LLM for SPICE — Main Web UI application logic (zero external dependencies).
 * Features: Herdr-style Workspace & Session manager, Skill popup modal,
 * SSE streaming chat, 3-tier local tool relay with cancellation,
 * Seamless auto-connect, HTTP-safe Ctrl+V clipboard copy, and rich Markdown renderer.
 */
(() => {
  const relay = new window.HarnessRelay();
  const STORAGE_INSTALLED = "webh_harness_installed";
  const STORAGE_THEME = "webh_theme";
  const STORAGE_WORKSPACES = "webh_workspaces_v1";
  const STORAGE_USER_CONFIG = "webh_user_config_v1";

  const state = {
    config: { app_title: "DVC/SRAM2 LLM for SPICE", agent_scheme: "myagent", server_url: location.origin, llm_model: "" },
    userConfig: { knox_id: "", default_workspace: "", onboarded: false },
    workspaces: [],
    activeWorkspaceId: null,
    activeSessionId: null,
    messages: [],
    activeExplicitSkill: null,
    hubSkills: [],
    top5Skills: [],
    hubTags: [],
    hubSort: "popular",
    hubTagFilter: "",
    previewSkill: null,
    sending: false,
    abortController: null,
    slashIndex: 0,
    slashMatches: [],
    autoPollTimer: null,
    bannerDismissed: false,
  };

  const $ = (id) => document.getElementById(id);

  // ---- Inline SVG Icons ----
  const ICONS = {
    heart: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>`,
    heartSm: `<svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>`,
    arrowUpRight: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M7 17 17 7M7 7h10v10"/></svg>`,
    trash: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6"/></svg>`,
    chevron: `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg>`,
    plus: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/></svg>`,
    folder: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>`,
  };

  // ---- Utilities ----
  function uid(prefix) {
    return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
  }

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => el.classList.add("hidden"), 3200);
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // Reliable clipboard copy supporting Ctrl+V / Ctrl+Shift+V even on plain HTTP intranet URLs
  async function copyToClipboard(text) {
    const value = String(text || "");
    if (!value) return false;
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(value);
        return true;
      } catch (_) {
        // Fallback below
      }
    }
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    try { ta.setSelectionRange(0, value.length); } catch (_) {}
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {
      ok = false;
    }
    document.body.removeChild(ta);
    return ok;
  }

  function basenameOfPath(p) {
    const clean = String(p || "").trim().replace(/[\\/]+$/, "");
    if (!clean) return "Default";
    const parts = clean.split(/[\\/]/).filter(Boolean);
    return parts[parts.length - 1] || clean;
  }

  function formatShortTime(ts) {
    if (!ts) return "";
    const d = new Date(ts);
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function slugifyClient(text) {
    const cleaned = String(text || "")
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9가-힣._-]+/g, "-")
      .replace(/\.{2,}/g, ".")
      .replace(/-{2,}/g, "-")
      .replace(/^[-.]+|[-.]+$/g, "");
    return cleaned || "untitled-skill";
  }

  function yamlScalar(val) {
    const cleaned = String(val || "").replace(/[\r\n]+/g, " ").trim();
    if (/[:#'"\[\]{}]/.test(cleaned)) {
      return `"${cleaned.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`;
    }
    return cleaned;
  }

  function stripFrontmatter(md) {
    const text = String(md || "").replace(/^\ufeff/, "");
    const m = text.match(/^---\s*\r?\n[\s\S]*?\r?\n---\s*\r?\n?([\s\S]*)$/);
    return m ? m[1] : text;
  }

  function buildSkillMdClient({ slug, title, description, tags, author, content_md }) {
    const body = stripFrontmatter(content_md).trim();
    const tagsStr = (tags || []).map((t) => yamlScalar(t)).filter(Boolean).join(", ");
    return (
      `---\n` +
      `name: ${yamlScalar(slug)}\n` +
      `title: ${yamlScalar(title)}\n` +
      `description: ${yamlScalar(description)}\n` +
      `tags: [${tagsStr}]\n` +
      `author: ${yamlScalar(author || "local")}\n` +
      `version: 1.0\n` +
      `---\n\n` +
      `${body}\n`
    );
  }

  function apiHeaders(extra = {}) {
    const headers = { "Content-Type": "application/json", ...extra };
    if (relay.userId) headers["X-Agent-User"] = relay.userId;
    if (state.userConfig.knox_id) headers["X-Knox-Id"] = state.userConfig.knox_id;
    return headers;
  }

  // ---- Personal User Config (KNOX ID + Default Workspace) ----
  function loadUserConfigLocal() {
    try {
      const raw = localStorage.getItem(STORAGE_USER_CONFIG);
      if (raw) {
        const parsed = JSON.parse(raw);
        state.userConfig = {
          knox_id: String(parsed.knox_id || "").trim(),
          default_workspace: String(parsed.default_workspace || "").trim(),
          onboarded: Boolean(parsed.onboarded),
        };
      }
    } catch (_) {}
    updateSettingsButtonUI();
  }

  function saveUserConfigLocal() {
    try {
      localStorage.setItem(STORAGE_USER_CONFIG, JSON.stringify(state.userConfig));
    } catch (_) {}
    updateSettingsButtonUI();
  }

  function updateSettingsButtonUI() {
    const label = $("settingsBtnLabel");
    const dot = $("settingsAlertDot");
    if (!label || !dot) return;
    if (state.userConfig.knox_id) {
      label.textContent = state.userConfig.knox_id;
      dot.classList.add("hidden");
    } else {
      label.textContent = "설정";
      dot.classList.remove("hidden");
    }
  }

  function openSettingsModal(isFirstUse = false) {
    $("settingsModalTitle").textContent = isFirstUse
      ? "처음 사용 설정 안내 (Notice)"
      : "개인 설정 (Settings)";
    $("firstUseNoticeBox").classList.toggle("hidden", !isFirstUse);
    $("cfgKnoxId").value = state.userConfig.knox_id || "";
    $("cfgWorkspacePath").value =
      state.userConfig.default_workspace || $("workspaceInput").value.trim() || "";
    $("settingsInstallSection").classList.toggle("hidden", relay.connected);
    $("settingsConnectStatus").textContent = relay.connected
      ? `연결됨 (${relay.userId})`
      : "";
    $("cfgSyncHint").innerHTML = relay.connected
      ? `로컬 <code>${escapeHtml(relay.userConfig?.path || "~/.agent-harness/config.json")}</code>에 바로 저장됩니다.`
      : `로컬 에이전트 연결 시 <code>~/.agent-harness/config.json</code>에 자동 동기화됩니다.`;
    openModal("settingsModal");
    if (!state.userConfig.knox_id) {
      setTimeout(() => $("cfgKnoxId").focus(), 40);
    }
  }

  async function saveSettingsFromModal() {
    const knoxId = $("cfgKnoxId").value.trim();
    const defaultWs = $("cfgWorkspacePath").value.trim();
    if (!knoxId) {
      showToast("KNOX ID를 입력해 주세요.");
      $("cfgKnoxId").focus();
      return;
    }

    state.userConfig.knox_id = knoxId;
    state.userConfig.default_workspace = defaultWs;
    state.userConfig.onboarded = true;
    saveUserConfigLocal();

    if (defaultWs) {
      registerWorkspace(defaultWs, "", true);
    }

    if (relay.connected) {
      try {
        await relay.saveUserConfig({
          knox_id: knoxId,
          default_workspace: defaultWs,
        });
        showToast(`개인 설정(~/.agent-harness/config.json)에 KNOX ID '${knoxId}' 저장 완료`);
      } catch (e) {
        showToast(`브라우저 저장 완료 (로컬 config 저장 실패: ${e.message})`);
      }
    } else {
      showToast(`KNOX ID '${knoxId}' 저장됨 (로컬 연결 시 ~/.agent-harness/config.json에 자동 반영)`);
    }
    closeModal("settingsModal");
  }

  async function syncPersonalConfigWithHarness(remoteCfg) {
    const remoteKnox = String(remoteCfg?.knox_id || "").trim();
    const remoteWs = String(remoteCfg?.default_workspace || "").trim();
    const localKnox = state.userConfig.knox_id;
    const localWs = state.userConfig.default_workspace;

    if (localKnox && (localKnox !== remoteKnox || (localWs && localWs !== remoteWs))) {
      // Browser has KNOX ID entered before connect -> persist into ~/.agent-harness/config.json
      try {
        await relay.saveUserConfig({
          knox_id: localKnox,
          default_workspace: localWs || remoteWs,
        });
      } catch (_) {}
    } else if (!localKnox && remoteKnox) {
      // Pull existing KNOX ID from ~/.agent-harness/config.json into browser
      state.userConfig.knox_id = remoteKnox;
      if (remoteWs && !state.userConfig.default_workspace) {
        state.userConfig.default_workspace = remoteWs;
      }
      state.userConfig.onboarded = true;
      saveUserConfigLocal();
    }
  }

  // ---- Zero-Dependency Rich Markdown Renderer ----
  function renderInlineMd(raw) {
    let s = escapeHtml(raw);
    s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    return s;
  }

  function renderMarkdown(text) {
    const src = String(text || "").replace(/\r\n/g, "\n");
    const codeBlocks = [];
    const withPlaceholders = src.replace(/```([a-zA-Z0-9_+-]*)\n?([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      const safeLang = escapeHtml((lang || "text").trim());
      const safeCode = escapeHtml(code.replace(/\n$/, ""));
      codeBlocks.push(
        `<div class="code-block">` +
          `<div class="code-block-head"><span>${safeLang}</span><button type="button" class="copy-code-btn">복사</button></div>` +
          `<pre><code>${safeCode}</code></pre>` +
        `</div>`
      );
      return `\n@@CODEBLOCK_${idx}@@\n`;
    });

    const lines = withPlaceholders.split("\n");
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();

      if (!trimmed) {
        i++;
        continue;
      }

      const cbMatch = trimmed.match(/^@@CODEBLOCK_(\d+)@@$/);
      if (cbMatch) {
        out.push(codeBlocks[Number(cbMatch[1])]);
        i++;
        continue;
      }

      if (/^(?:---+|\*\*\*+)$/.test(trimmed)) {
        out.push("<hr />");
        i++;
        continue;
      }

      const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        const level = hMatch[1].length;
        out.push(`<h${level}>${renderInlineMd(hMatch[2])}</h${level}>`);
        i++;
        continue;
      }

      if (trimmed.startsWith(">")) {
        const bq = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          bq.push(renderInlineMd(lines[i].trim().replace(/^>\s?/, "")));
          i++;
        }
        out.push(`<blockquote>${bq.join("<br />")}</blockquote>`);
        continue;
      }

      if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
        const parseRow = (rowStr) =>
          rowStr.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
        const headers = parseRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
          bodyRows.push(parseRow(lines[i]));
          i++;
        }
        const thead = `<thead><tr>${headers.map((h) => `<th>${renderInlineMd(h)}</th>`).join("")}</tr></thead>`;
        const tbody = `<tbody>${bodyRows
          .map((r) => `<tr>${headers.map((_, idx) => `<td>${renderInlineMd(r[idx] || "")}</td>`).join("")}</tr>`)
          .join("")}</tbody>`;
        out.push(`<table>${thead}${tbody}</table>`);
        continue;
      }

      if (/^\s*[-*+]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          items.push(`<li>${renderInlineMd(lines[i].replace(/^\s*[-*+]\s+/, ""))}</li>`);
          i++;
        }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }

      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(`<li>${renderInlineMd(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
          i++;
        }
        out.push(`<ol>${items.join("")}</ol>`);
        continue;
      }

      const para = [];
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !/^@@CODEBLOCK_\d+@@$/.test(lines[i].trim()) &&
        !/^(#{1,4})\s+/.test(lines[i]) &&
        !/^\s*[-*+]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i]) &&
        !lines[i].trim().startsWith(">")
      ) {
        para.push(renderInlineMd(lines[i]));
        i++;
      }
      out.push(`<p>${para.join("<br />")}</p>`);
    }

    return out.join("");
  }

  function wireCopyCodeButtons(container) {
    container.querySelectorAll(".copy-code-btn").forEach((btn) => {
      if (btn.dataset.wired) return;
      btn.dataset.wired = "1";
      btn.onclick = async () => {
        const codeEl = btn.closest(".code-block")?.querySelector("pre code");
        if (!codeEl) return;
        const ok = await copyToClipboard(codeEl.textContent || "");
        if (ok) {
          btn.textContent = "복사됨";
          setTimeout(() => { btn.textContent = "복사"; }, 1400);
        } else {
          showToast("클립보드 복사에 실패했습니다.");
        }
      };
    });
  }

  // ---- Theme ----
  function applyTheme(theme) {
    const isDark = theme === "dark";
    document.documentElement.dataset.theme = isDark ? "dark" : "light";
    $("themeIconSun").classList.toggle("hidden", !isDark);
    $("themeIconMoon").classList.toggle("hidden", isDark);
    try { localStorage.setItem(STORAGE_THEME, isDark ? "dark" : "light"); } catch (_) {}
  }

  function initTheme() {
    let saved = "light";
    try { saved = localStorage.getItem(STORAGE_THEME) || "light"; } catch (_) {}
    applyTheme(saved);
  }

  // ---- Herdr-style Workspace & Session State Manager ----
  function createEmptySession(title = "새 세션") {
    return {
      id: uid("sess"),
      title,
      updatedAt: Date.now(),
      messages: [],
      uiTurns: [],
    };
  }

  function loadWorkspacesState() {
    try {
      const raw = localStorage.getItem(STORAGE_WORKSPACES);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed.workspaces)) {
          state.workspaces = parsed.workspaces.map((ws) => ({
            id: ws.id || uid("ws"),
            name: ws.name || basenameOfPath(ws.path),
            path: ws.path || "",
            expanded: ws.expanded !== false,
            sessions: Array.isArray(ws.sessions) && ws.sessions.length
              ? ws.sessions
              : [createEmptySession()],
          }));
          state.activeWorkspaceId = parsed.activeWorkspaceId || (state.workspaces[0]?.id ?? null);
          state.activeSessionId = parsed.activeSessionId || (getActiveWorkspace()?.sessions[0]?.id ?? null);
          return;
        }
      }
    } catch (_) {}
    state.workspaces = [];
    state.activeWorkspaceId = null;
    state.activeSessionId = null;
  }

  function saveWorkspacesState() {
    try {
      const payload = {
        workspaces: state.workspaces,
        activeWorkspaceId: state.activeWorkspaceId,
        activeSessionId: state.activeSessionId,
      };
      localStorage.setItem(STORAGE_WORKSPACES, JSON.stringify(payload));
    } catch (_) {
      // If quota exceeded, trim oldest tool trace payloads and retry once
      try {
        state.workspaces.forEach((ws) =>
          ws.sessions.forEach((s) =>
            (s.uiTurns || []).forEach((t) => {
              if (Array.isArray(t.traces)) {
                t.traces = t.traces.map((tr) => ({ ...tr, result: String(tr.result || "").slice(0, 300) }));
              }
            })
          )
        );
        localStorage.setItem(
          STORAGE_WORKSPACES,
          JSON.stringify({
            workspaces: state.workspaces,
            activeWorkspaceId: state.activeWorkspaceId,
            activeSessionId: state.activeSessionId,
          })
        );
      } catch (_) {}
    }
  }

  function getActiveWorkspace() {
    return state.workspaces.find((w) => w.id === state.activeWorkspaceId) || null;
  }

  function getActiveSession() {
    const ws = getActiveWorkspace();
    if (!ws) return null;
    return ws.sessions.find((s) => s.id === state.activeSessionId) || ws.sessions[0] || null;
  }

  function updateActiveSessionHeader() {
    const ws = getActiveWorkspace();
    const sess = getActiveSession();
    const tag = $("activeSessionTag");
    if (ws && sess) {
      tag.textContent = `${ws.name} / ${sess.title}`;
    } else {
      tag.textContent = "";
    }
  }

  function renderWorkspaceTree() {
    const tree = $("workspaceTree");
    $("workspaceCount").textContent = String(state.workspaces.length);

    if (!state.workspaces.length) {
      tree.innerHTML = `<div class="empty-hint">등록된 Workspace가 없습니다.<br/>상단 <strong>+ 등록</strong> 버튼으로 작업 경로를 추가하면 Workspace별 세션을 관리할 수 있습니다.</div>`;
      updateActiveSessionHeader();
      return;
    }

    tree.innerHTML = "";
    state.workspaces.forEach((ws) => {
      const group = document.createElement("div");
      const isActiveWs = ws.id === state.activeWorkspaceId;
      group.className = `ws-group ${isActiveWs ? "is-active" : ""} ${ws.expanded ? "is-expanded" : ""}`;

      const head = document.createElement("div");
      head.className = "ws-group-head";
      head.innerHTML = `
        <div class="ws-group-left" title="${escapeHtml(ws.path || ws.name)}">
          <span class="ws-chevron">${ICONS.chevron}</span>
          <div class="ws-info">
            <span class="ws-name">${escapeHtml(ws.name)}</span>
            <span class="ws-path">${escapeHtml(ws.path || "경로 미지정")}</span>
          </div>
        </div>
        <div class="ws-head-actions">
          <button type="button" class="btn-icon new-sess-btn" title="이 Workspace에 새 세션 추가">${ICONS.plus}</button>
          <button type="button" class="btn-icon del-ws-btn" title="Workspace 삭제">${ICONS.trash}</button>
        </div>
      `;

      head.querySelector(".ws-group-left").onclick = () => {
        ws.expanded = !ws.expanded;
        if (!isActiveWs && ws.sessions.length) {
          selectSession(ws.id, ws.sessions[0].id, true);
          return;
        }
        saveWorkspacesState();
        renderWorkspaceTree();
      };

      head.querySelector(".new-sess-btn").onclick = (e) => {
        e.stopPropagation();
        createSessionInWorkspace(ws.id, true);
      };

      head.querySelector(".del-ws-btn").onclick = (e) => {
        e.stopPropagation();
        deleteWorkspace(ws.id);
      };

      const ul = document.createElement("ul");
      ul.className = "ws-sessions";
      ws.sessions.forEach((sess) => {
        const li = document.createElement("li");
        const isActiveSess = isActiveWs && sess.id === state.activeSessionId;
        li.className = `session-item ${isActiveSess ? "is-active" : ""}`;
        const turnCount = (sess.uiTurns || []).filter((t) => t.role === "user").length;
        li.innerHTML = `
          <div class="session-main">
            <span class="session-title" title="${escapeHtml(sess.title)}">${escapeHtml(sess.title)}</span>
            <span class="session-meta">${turnCount}턴 · ${escapeHtml(formatShortTime(sess.updatedAt))}</span>
          </div>
          <button type="button" class="btn-icon session-del-btn" title="세션 삭제">${ICONS.trash}</button>
        `;
        li.querySelector(".session-main").onclick = () => selectSession(ws.id, sess.id, true);
        li.querySelector(".session-del-btn").onclick = (e) => {
          e.stopPropagation();
          deleteSession(ws.id, sess.id);
        };
        ul.appendChild(li);
      });

      group.appendChild(head);
      group.appendChild(ul);
      tree.appendChild(group);
    });

    updateActiveSessionHeader();
  }

  function renderSessionChatTranscript(session) {
    const container = $("chatMessages");
    container.querySelectorAll(".msg").forEach((m) => m.remove());
    const welcome = $("chatWelcome");
    const turns = session?.uiTurns || [];
    if (!turns.length) {
      if (welcome) welcome.classList.remove("hidden");
      return;
    }
    if (welcome) welcome.classList.add("hidden");

    turns.forEach((turn) => {
      if (turn.role === "user") {
        appendUserBubble(turn.text, false);
      } else {
        const view = createAssistantTurnView(false);
        (turn.traces || []).forEach((tr) => {
          view.addToolTrace(tr.scope, tr.tool, tr.arguments || {}, tr.result || "");
        });
        view.setFinalText(turn.text || "");
      }
    });
    scrollChatBottom();
  }

  async function selectSession(wsId, sessionId, syncHarness = true) {
    if (state.sending) {
      showToast("응답 생성 중에는 세션을 전환할 수 없습니다. 먼저 중단해 주세요.");
      return;
    }
    const ws = state.workspaces.find((w) => w.id === wsId);
    if (!ws) return;
    if (!ws.sessions.length) ws.sessions.push(createEmptySession());
    const sess = ws.sessions.find((s) => s.id === sessionId) || ws.sessions[0];

    state.activeWorkspaceId = ws.id;
    state.activeSessionId = sess.id;
    ws.expanded = true;
    state.messages = Array.isArray(sess.messages) ? sess.messages : (sess.messages = []);

    if (ws.path) {
      $("workspaceInput").value = ws.path;
    }

    saveWorkspacesState();
    renderWorkspaceTree();
    renderSessionChatTranscript(sess);
    switchTab("chat");

    if (syncHarness && relay.connected && ws.path && ws.path !== relay.workspacePath) {
      try {
        await relay.setWorkspace(ws.path);
        showToast(`Workspace 전환: ${ws.name}`);
      } catch (e) {
        showToast(`Workspace 전환 실패: ${e.message}`);
      }
    }
    syncWorkspaceDirtyUI();
  }

  function registerWorkspace(rawPath, rawName = "", activate = true) {
    const path = String(rawPath || "").trim();
    if (!path) return null;
    const existing = state.workspaces.find((w) => w.path === path);
    if (existing) {
      if (rawName && rawName.trim()) existing.name = rawName.trim();
      existing.expanded = true;
      saveWorkspacesState();
      if (activate) {
        selectSession(existing.id, existing.sessions[0]?.id, true);
      } else {
        renderWorkspaceTree();
      }
      return existing;
    }

    const firstSess = createEmptySession("새 세션");
    const ws = {
      id: uid("ws"),
      name: (rawName || "").trim() || basenameOfPath(path),
      path,
      expanded: true,
      sessions: [firstSess],
    };
    state.workspaces.unshift(ws);
    saveWorkspacesState();
    if (activate) {
      selectSession(ws.id, firstSess.id, true);
    } else {
      renderWorkspaceTree();
    }
    return ws;
  }

  function createSessionInWorkspace(wsId, switchImmediately = true) {
    if (state.sending) {
      showToast("응답 생성 중에는 새 세션을 만들 수 없습니다.");
      return;
    }
    const ws = state.workspaces.find((w) => w.id === wsId);
    if (!ws) return;
    const sess = createEmptySession("새 세션");
    ws.sessions.unshift(sess);
    ws.expanded = true;
    saveWorkspacesState();
    if (switchImmediately) {
      selectSession(ws.id, sess.id, true);
    } else {
      renderWorkspaceTree();
    }
  }

  function deleteSession(wsId, sessionId) {
    if (state.sending && state.activeSessionId === sessionId) {
      showToast("응답 생성 중인 세션은 삭제할 수 없습니다.");
      return;
    }
    const ws = state.workspaces.find((w) => w.id === wsId);
    if (!ws) return;
    ws.sessions = ws.sessions.filter((s) => s.id !== sessionId);
    if (!ws.sessions.length) {
      ws.sessions.push(createEmptySession("새 세션"));
    }
    saveWorkspacesState();
    if (state.activeWorkspaceId === wsId && state.activeSessionId === sessionId) {
      selectSession(wsId, ws.sessions[0].id, false);
    } else {
      renderWorkspaceTree();
    }
  }

  function deleteWorkspace(wsId) {
    const ws = state.workspaces.find((w) => w.id === wsId);
    if (!ws) return;
    if (!confirm(`Workspace '${ws.name}'과(와) 하위 세션 ${ws.sessions.length}개를 삭제할까요?`)) return;
    state.workspaces = state.workspaces.filter((w) => w.id !== wsId);
    if (state.activeWorkspaceId === wsId) {
      const next = state.workspaces[0];
      if (next) {
        selectSession(next.id, next.sessions[0]?.id, true);
        return;
      }
      state.activeWorkspaceId = null;
      state.activeSessionId = null;
      state.messages = [];
      renderSessionChatTranscript(null);
    }
    saveWorkspacesState();
    renderWorkspaceTree();
  }

  function ensureActiveSessionForChat() {
    let sess = getActiveSession();
    if (sess) return sess;
    const currentPath = $("workspaceInput").value.trim() || relay.workspacePath || "/workspace";
    const ws = registerWorkspace(currentPath, "", false);
    if (ws) {
      state.activeWorkspaceId = ws.id;
      state.activeSessionId = ws.sessions[0].id;
      state.messages = ws.sessions[0].messages;
      saveWorkspacesState();
      renderWorkspaceTree();
      return ws.sessions[0];
    }
    return null;
  }

  // ---- Config & Local Agent Status ----
  async function loadConfig() {
    const res = await fetch("/api/config");
    state.config = await res.json();
    const title = state.config.app_title || "DVC/SRAM2 LLM for SPICE";
    $("appTitle").textContent = title;
    document.title = title;
    const installCmd = `curl -s ${state.config.server_url}/install.sh | bash`;
    $("installCmdText").textContent = installCmd;
    $("bannerInstallCmd").textContent = installCmd;
    $("settingsInstallCmd").textContent = installCmd;
    $("modelMetaPill").textContent = state.config.llm_model ? `model: ${state.config.llm_model}` : "";
  }

  function syncWorkspaceDirtyUI() {
    const inputVal = $("workspaceInput").value.trim();
    const isDirty = relay.connected && inputVal !== "" && inputVal !== relay.workspacePath;
    $("workspaceBox").classList.toggle("is-dirty", isDirty);
  }

  function stopAutoPolling() {
    if (state.autoPollTimer) {
      clearInterval(state.autoPollTimer);
      state.autoPollTimer = null;
      $("toggleAutoPollBtn").textContent = "설치 감지 폴링 시작";
    }
  }

  function updateHarnessUI(info) {
    const badge = $("harnessBadge");
    const txt = $("harnessStatusText");
    badge.classList.remove("status-offline", "status-online", "status-connecting");

    if (info.connected) {
      badge.classList.add("status-online");
      const portLabel = info.port ? ` · :${info.port}` : "";
      txt.textContent = `${info.userId || "local"}${portLabel}`;
      try { localStorage.setItem(STORAGE_INSTALLED, "1"); } catch (_) {}

      // Auto-register connected workspace if none registered yet
      if (info.workspacePath) {
        if (!state.workspaces.length) {
          registerWorkspace(info.workspacePath, "", true);
        } else if (!$("workspaceInput").value.trim()) {
          $("workspaceInput").value = info.workspacePath;
        }
      }
      if (info.workspaceWarning) {
        showToast(`Workspace 경로 안내: ${info.workspaceWarning}`);
      }
      $("skAuthorLabel").textContent = info.userId || state.userConfig.knox_id || "unknown";
      $("installBanner").classList.add("hidden");
      $("settingsInstallSection").classList.add("hidden");
      $("settingsConnectStatus").textContent = `연결됨 (${info.userId || "local"})`;
      stopAutoPolling();
      closeModal("installModal");
      syncPersonalConfigWithHarness(info.userConfig);
      loadHubSkills();
      loadTop5();
    } else if (info.connecting) {
      badge.classList.add("status-connecting");
      txt.textContent = "LLM 연결 중...";
    } else {
      badge.classList.add("status-offline");
      txt.textContent = "LLM 미연결";
      $("skAuthorLabel").textContent = state.userConfig.knox_id || "미연결";
      $("settingsInstallSection").classList.remove("hidden");
      if (!state.bannerDismissed) {
        $("installBanner").classList.remove("hidden");
      }
    }
    syncWorkspaceDirtyUI();
    renderLocalSkills(info.localSkills || []);
  }

  relay.onStatusChange = updateHarnessUI;

  // ---- Local Skills (in Skill Popup Modal) ----
  function renderLocalSkills(skills) {
    const ul = $("localSkillsList");
    $("localSkillsCount").textContent = String(skills.length);
    $("skillBtnCount").textContent = String(skills.length);
    if (!relay.connected) {
      ul.innerHTML = `<li class="empty-hint">로컬 에이전트를 연결하면 <code>~/.agent-harness/skills</code> 목록이 표시됩니다.</li>`;
      return;
    }
    if (!skills.length) {
      ul.innerHTML = `<li class="empty-hint">설치된 로컬 스킬이 없습니다. Skill Hub에서 받거나 대화를 Skill화해 보세요.</li>`;
      return;
    }
    ul.innerHTML = "";
    skills.forEach((sk) => {
      const li = document.createElement("li");
      li.className = "compact-item";
      li.innerHTML = `
        <div class="compact-item-top">
          <div class="compact-title-wrap">
            <span class="compact-title mono-slug" title="${escapeHtml(sk.description || sk.title)}">/${escapeHtml(sk.slug)}</span>
          </div>
          <div class="compact-actions">
            <button class="btn-icon use-btn" title="채팅에 적용">${ICONS.arrowUpRight}</button>
            <button class="btn-icon del-btn" title="로컬 삭제">${ICONS.trash}</button>
          </div>
        </div>
        <div class="compact-sub"><span class="compact-sub-text">${escapeHtml(sk.title || sk.slug)}</span></div>
      `;
      li.querySelector(".compact-title").onclick = () => previewLocalSkill(sk.slug);
      li.querySelector(".use-btn").onclick = async () => {
        closeModal("skillPopupModal");
        await activateExplicitSkill(sk.slug);
      };
      li.querySelector(".del-btn").onclick = async () => {
        if (!confirm(`로컬 스킬 '/${sk.slug}'을 삭제할까요?`)) return;
        try {
          await relay.deleteLocalSkill(sk.slug);
          showToast("로컬 스킬을 삭제했습니다.");
        } catch (e) {
          showToast(e.message);
        }
      };
      ul.appendChild(li);
    });
  }

  async function previewLocalSkill(slug) {
    try {
      const res = await relay.readLocalSkill(slug);
      openPreviewModal({
        slug,
        title: res.title || slug,
        author: "로컬 설치됨",
        content_md: res.content_md || "",
        isLocal: true,
      });
    } catch (e) {
      showToast(e.message);
    }
  }

  async function activateExplicitSkill(slug) {
    try {
      const res = await relay.readLocalSkill(slug);
      state.activeExplicitSkill = { slug, title: res.title || slug, content_md: res.content_md };
      $("activeSkillLabel").textContent = `/${slug}`;
      $("activeSkillChip").classList.remove("hidden");
      switchTab("chat");
      $("chatInput").focus();
    } catch (e) {
      showToast(e.message);
    }
  }

  // ---- Top 5, Tags & Skill Hub ----
  async function loadTop5() {
    const res = await fetch("/api/skills/top5", { headers: apiHeaders() });
    const data = await res.json();
    state.top5Skills = data.items || [];
    const ul = $("top5List");
    if (!state.top5Skills.length) {
      ul.innerHTML = `<li class="empty-hint">등록된 공용 스킬이 아직 없습니다.</li>`;
      return;
    }
    ul.innerHTML = "";
    state.top5Skills.forEach((sk, idx) => {
      const li = document.createElement("li");
      li.className = "compact-item";
      const rank = String(idx + 1).padStart(2, "0");
      li.innerHTML = `
        <div class="compact-item-top">
          <div class="compact-title-wrap">
            <span class="rank-num">${rank}</span>
            <span class="compact-title" title="${escapeHtml(sk.title)}">${escapeHtml(sk.title)}</span>
          </div>
          <button class="btn btn-xs get-btn">받기</button>
        </div>
        <div class="compact-sub">
          <span class="compact-sub-text">@${escapeHtml(sk.author)}</span>
          <span class="like-meta">${ICONS.heartSm} ${sk.like_count}</span>
        </div>
      `;
      li.querySelector(".compact-title").onclick = () => openPreviewModal(sk);
      li.querySelector(".get-btn").onclick = () => installHubSkillToLocal(sk);
      ul.appendChild(li);
    });
  }

  async function loadHubTags() {
    try {
      const res = await fetch("/api/skills/tags");
      const data = await res.json();
      state.hubTags = data.items || [];
      renderHubTags();
    } catch (_) {}
  }

  function renderHubTags() {
    const bar = $("hubTagBar");
    if (!state.hubTags.length) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    bar.innerHTML = "";

    const allBtn = document.createElement("button");
    allBtn.className = `tag-pill ${state.hubTagFilter === "" ? "active" : ""}`;
    allBtn.textContent = "전체";
    allBtn.onclick = () => {
      state.hubTagFilter = "";
      renderHubTags();
      loadHubSkills();
    };
    bar.appendChild(allBtn);

    state.hubTags.forEach((item) => {
      const btn = document.createElement("button");
      btn.className = `tag-pill ${state.hubTagFilter === item.tag ? "active" : ""}`;
      btn.innerHTML = `#${escapeHtml(item.tag)} <span class="tag-pill-count">${item.count}</span>`;
      btn.onclick = () => {
        state.hubTagFilter = state.hubTagFilter === item.tag ? "" : item.tag;
        renderHubTags();
        loadHubSkills();
      };
      bar.appendChild(btn);
    });
  }

  async function loadHubSkills() {
    const q = $("hubSearchInput").value.trim();
    const params = new URLSearchParams({ sort: state.hubSort });
    if (q) params.set("q", q);
    if (state.hubTagFilter) params.set("tag", state.hubTagFilter);
    const res = await fetch(`/api/skills?${params.toString()}`, { headers: apiHeaders() });
    const data = await res.json();
    state.hubSkills = data.items || [];
    $("hubCountBadge").textContent = String(state.hubSkills.length);
    renderHubCards();
  }

  function renderHubCards() {
    const grid = $("hubCards");
    if (!state.hubSkills.length) {
      grid.innerHTML = `<div class="empty-hint">조건에 맞는 스킬이 없습니다. 대화를 Skill화하거나 <code>.md</code> 파일을 끌어다 올려보세요.</div>`;
      return;
    }
    grid.innerHTML = "";
    state.hubSkills.forEach((sk) => {
      const card = document.createElement("article");
      card.className = "skill-card";
      const initials = (sk.author || "?").slice(0, 2);
      const tagsHtml = (sk.tags || [])
        .map((t) => `<span class="tag" data-tag="${escapeHtml(t)}">#${escapeHtml(t)}</span>`)
        .join("");
      card.innerHTML = `
        <div class="skill-card-head">
          <div class="skill-card-titles">
            <h4>${escapeHtml(sk.title)}</h4>
            <span class="skill-slug-sub">/${escapeHtml(sk.slug)}</span>
          </div>
          <button class="like-btn ${sk.liked_by_me ? "liked" : ""}" title="좋아요 (계정당 1회 토글)">
            ${ICONS.heart}
            <span>${sk.like_count}</span>
          </button>
        </div>
        <p>${escapeHtml(sk.description)}</p>
        <div class="tag-row">${tagsHtml}</div>
        <div class="skill-card-foot">
          <div class="author-badge">
            <span class="author-avatar">${escapeHtml(initials)}</span>
            <span class="author-name">${escapeHtml(sk.author)}</span>
          </div>
          <div class="card-actions">
            <button class="btn btn-xs preview-btn">미리보기</button>
            <button class="btn btn-xs btn-primary install-btn">내 PC에 받기</button>
          </div>
        </div>
      `;
      card.querySelector(".like-btn").onclick = () => toggleLike(sk.id);
      card.querySelector(".preview-btn").onclick = () => openPreviewModal(sk);
      card.querySelector(".install-btn").onclick = () => installHubSkillToLocal(sk);
      card.querySelectorAll(".tag").forEach((tagEl) => {
        tagEl.onclick = () => {
          state.hubTagFilter = tagEl.dataset.tag.toLowerCase();
          renderHubTags();
          loadHubSkills();
        };
      });
      grid.appendChild(card);
    });
  }

  async function toggleLike(skillId) {
    if (!relay.userId) {
      showToast("좋아요는 로컬 에이전트 연결(OS 계정 식별) 후 이용할 수 있습니다.");
      openModal("installModal");
      return;
    }
    const res = await fetch(`/api/skills/${skillId}/like`, {
      method: "POST",
      headers: apiHeaders(),
      body: JSON.stringify({ user_id: relay.userId }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.detail || "좋아요 처리 실패");
      return;
    }
    await Promise.all([loadHubSkills(), loadTop5()]);
  }

  async function installHubSkillToLocal(sk) {
    if (relay.connected) {
      try {
        await relay.saveLocalSkill(sk.slug, sk.content_md);
        showToast(`'${sk.slug}.md'를 내 PC 로컬 스킬에 저장했습니다.`);
        return;
      } catch (e) {
        showToast(`로컬 저장 실패: ${e.message}`);
      }
    }
    downloadTextFile(`${sk.slug || "skill"}.md`, sk.content_md || "");
    showToast("LLM 미연결 상태여서 .md 파일로 다운로드했습니다.");
  }

  function downloadTextFile(filename, content) {
    const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }

  // ---- Chat & 3-tier SSE Streaming Relay Loop ----
  function hideWelcome() {
    const w = $("chatWelcome");
    if (w) w.classList.add("hidden");
  }

  function scrollChatBottom() {
    const el = $("chatMessages");
    el.scrollTop = el.scrollHeight;
  }

  function appendUserBubble(text, shouldScroll = true) {
    hideWelcome();
    const wrap = document.createElement("div");
    wrap.className = "msg msg-user";
    wrap.innerHTML = `<div class="msg-bubble">${escapeHtml(text)}</div>`;
    $("chatMessages").appendChild(wrap);
    if (shouldScroll) scrollChatBottom();
  }

  function createAssistantTurnView(shouldScroll = true) {
    hideWelcome();
    const wrap = document.createElement("div");
    wrap.className = "msg msg-assistant";
    wrap.innerHTML = `
      <div class="msg-meta"><span>AGENT</span></div>
      <div class="tool-trace-wrap"></div>
      <div class="msg-bubble">
        <div class="msg-status-line"><span class="spinner"></span><span class="status-label">응답 준비 중...</span></div>
        <div class="md-body"></div>
      </div>
    `;
    $("chatMessages").appendChild(wrap);
    if (shouldScroll) scrollChatBottom();

    const statusLine = wrap.querySelector(".msg-status-line");
    const statusLabel = wrap.querySelector(".status-label");
    const mdBody = wrap.querySelector(".md-body");
    const traceWrap = wrap.querySelector(".tool-trace-wrap");
    let streamedText = "";

    return {
      setStatus(label) {
        if (!label) {
          statusLine.classList.add("hidden");
        } else {
          statusLine.classList.remove("hidden");
          statusLabel.textContent = label;
        }
        scrollChatBottom();
      },
      appendDelta(chunk) {
        streamedText += chunk;
        mdBody.innerHTML = renderMarkdown(streamedText);
        wireCopyCodeButtons(mdBody);
        scrollChatBottom();
      },
      setFinalText(text) {
        streamedText = text || "";
        statusLine.classList.add("hidden");
        mdBody.innerHTML = renderMarkdown(streamedText || "(빈 응답)");
        wireCopyCodeButtons(mdBody);
        if (shouldScroll) scrollChatBottom();
      },
      addToolTrace(scope, toolName, args, resultText) {
        const details = document.createElement("details");
        details.className = "tool-log";
        let summaryExtra = "";
        try {
          const parsed = typeof resultText === "string" ? JSON.parse(resultText) : resultText;
          if (parsed && typeof parsed.exit_code === "number") {
            summaryExtra = ` · exit ${parsed.exit_code}${parsed.cancelled ? " (중단됨)" : parsed.timed_out ? " (타임아웃)" : ""}`;
          } else if (parsed && parsed.error) {
            summaryExtra = ` · error`;
          }
        } catch (_) {}

        const bodyObj = { arguments: args, result: resultText };
        details.innerHTML = `
          <summary>
            ${ICONS.chevron}
            <span class="tool-scope-badge ${scope}">${scope}</span>
            <span>${escapeHtml(toolName)}${escapeHtml(summaryExtra)}</span>
          </summary>
          <pre class="tool-log-body">${escapeHtml(JSON.stringify(bodyObj, null, 2))}</pre>
        `;
        traceWrap.appendChild(details);
        if (shouldScroll) scrollChatBottom();
      },
      resetStreamBuffer() {
        streamedText = "";
        mdBody.innerHTML = "";
      },
    };
  }

  async function consumeSSEStream(response, handlers) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let sepIdx;
      while ((sepIdx = buffer.indexOf("\n\n")) !== -1) {
        const rawBlock = buffer.slice(0, sepIdx);
        buffer = buffer.slice(sepIdx + 2);
        let eventName = "message";
        const dataLines = [];
        for (const line of rawBlock.split(/\r?\n/)) {
          if (line.startsWith("event:")) eventName = line.slice(6).trim();
          else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
        }
        if (!dataLines.length) continue;
        let payload = {};
        try { payload = JSON.parse(dataLines.join("\n")); } catch (_) {}
        if (handlers[eventName]) handlers[eventName](payload);
      }
    }
  }

  async function sendChatMessage(overrideText = null) {
    if (state.sending) return;
    const rawText = (overrideText !== null ? overrideText : $("chatInput").value).trim();
    if (!rawText) return;

    const session = ensureActiveSessionForChat();

    // Auto-sync dirty workspace path before sending
    const inputWorkspace = $("workspaceInput").value.trim();
    if (relay.connected && inputWorkspace && inputWorkspace !== relay.workspacePath) {
      try {
        await relay.setWorkspace(inputWorkspace);
      } catch (e) {
        showToast(`Workspace 적용 실패: ${e.message}`);
        return;
      }
    }

    let promptText = rawText;
    const slashMatch = rawText.match(/^\/([\p{L}\p{N}._-]+)\s*([\s\S]*)$/u);
    if (slashMatch && relay.connected && !state.activeExplicitSkill) {
      const candidate = relay.localSkills.find((s) => s.slug === slashMatch[1]);
      if (candidate) {
        await activateExplicitSkill(candidate.slug);
        promptText = slashMatch[2].trim() || `/${candidate.slug} 스킬을 적용해 주세요.`;
      }
    }

    $("chatInput").value = "";
    hideSlashMenu();
    appendUserBubble(rawText);
    state.messages.push({ role: "user", content: promptText });

    if (session) {
      session.uiTurns = session.uiTurns || [];
      session.uiTurns.push({ role: "user", text: rawText });
      if (session.title === "새 세션") {
        session.title = rawText.replace(/\s+/g, " ").slice(0, 28) + (rawText.length > 28 ? "…" : "");
      }
      session.updatedAt = Date.now();
      saveWorkspacesState();
      renderWorkspaceTree();
    }

    state.sending = true;
    $("sendBtn").disabled = true;
    $("stopBtn").classList.remove("hidden");

    const turnView = createAssistantTurnView();
    const collectedTraces = [];
    let finalAssistantText = "";
    let finished = false;

    try {
      let explicitForThisTurn = state.activeExplicitSkill;
      state.activeExplicitSkill = null;
      $("activeSkillChip").classList.add("hidden");

      const maxHops = 8;
      for (let hop = 0; hop < maxHops; hop++) {
        state.abortController = new AbortController();
        const resp = await fetch("/api/chat/stream", {
          method: "POST",
          headers: apiHeaders(),
          signal: state.abortController.signal,
          body: JSON.stringify({
            messages: state.messages,
            workspace_path: relay.workspacePath || inputWorkspace,
            user_id: relay.userId,
            knox_id: state.userConfig.knox_id || "",
            local_skills: relay.localSkills,
            explicit_skill: explicitForThisTurn,
            harness_connected: relay.connected,
          }),
        });
        explicitForThisTurn = null;

        if (!resp.ok) {
          const err = await resp.json().catch(() => ({}));
          finalAssistantText = `**오류:** ${err.detail || resp.statusText}`;
          turnView.setFinalText(finalAssistantText);
          finished = true;
          break;
        }

        let turnResult = null;
        let streamError = null;
        turnView.resetStreamBuffer();

        await consumeSSEStream(resp, {
          status: (p) => turnView.setStatus(p.label || "처리 중..."),
          delta: (p) => {
            if (p.content) turnView.appendDelta(p.content);
          },
          server_tool_result: (p) => {
            const tr = { scope: "server", tool: p.tool, arguments: p.arguments || {}, result: p.result || "" };
            collectedTraces.push(tr);
            turnView.addToolTrace(tr.scope, tr.tool, tr.arguments, tr.result);
          },
          tool_calls: (p) => {
            turnResult = { kind: "tool_calls", data: p };
          },
          done: (p) => {
            turnResult = { kind: "done", data: p };
          },
          error: (p) => {
            streamError = p.detail || "LLM 스트리밍 오류";
          },
        });

        if (streamError) {
          finalAssistantText = `**오류:** ${streamError}`;
          turnView.setFinalText(finalAssistantText);
          finished = true;
          break;
        }

        if (!turnResult) {
          finalAssistantText = "응답 스트림이 예기치 않게 종료되었습니다.";
          turnView.setFinalText(finalAssistantText);
          finished = true;
          break;
        }

        const { data } = turnResult;
        if (data.appended_messages) state.messages.push(...data.appended_messages);

        if (turnResult.kind === "tool_calls" && data.local_tool_calls && data.local_tool_calls.length) {
          for (const tc of data.local_tool_calls) {
            const fnName = tc.function?.name;
            let fnArgs = {};
            try { fnArgs = JSON.parse(tc.function?.arguments || "{}"); } catch (_) {}
            turnView.setStatus(`로컬 에이전트 실행 중 (${fnName})...`);
            let resultContent = "";
            try {
              const localRes = await relay.executeLocalTool(fnName, fnArgs);
              resultContent = JSON.stringify(localRes);
              if (fnName === "install_hub_skill") {
                showToast(`Hub 스킬 '${fnArgs.slug}'을 로컬에 설치했습니다.`);
              }
            } catch (err) {
              resultContent = JSON.stringify({ error: err.message });
            }
            const displayArgs = fnName === "install_hub_skill"
              ? { skill_id: fnArgs.skill_id, slug: fnArgs.slug, title: fnArgs.title }
              : fnArgs;
            const tr = { scope: "local", tool: fnName, arguments: displayArgs, result: resultContent.slice(0, 1200) };
            collectedTraces.push(tr);
            turnView.addToolTrace(tr.scope, tr.tool, tr.arguments, tr.result);
            state.messages.push({
              role: "tool",
              tool_call_id: tc.id,
              name: fnName,
              content: resultContent,
            });
          }
          continue;
        }

        finalAssistantText = data.assistant_message?.content || "(빈 응답)";
        turnView.setFinalText(finalAssistantText);
        finished = true;
        break;
      }

      if (!finished) {
        finalAssistantText = "연속 로컬 툴 호출 한도(8회)에 도달했습니다. 요청을 나누어 다시 시도해 주세요.";
        state.messages.push({ role: "assistant", content: finalAssistantText });
        turnView.setFinalText(finalAssistantText);
      }
    } catch (e) {
      if (e.name === "AbortError") {
        finalAssistantText = "사용자가 실행을 중단했습니다.";
        if (state.messages.length && state.messages[state.messages.length - 1].role === "tool") {
          state.messages.push({ role: "assistant", content: finalAssistantText });
        }
        turnView.setFinalText(finalAssistantText);
      } else {
        finalAssistantText = `**통신 오류:** ${e.message}`;
        turnView.setFinalText(finalAssistantText);
      }
    } finally {
      if (session) {
        session.uiTurns.push({ role: "assistant", text: finalAssistantText, traces: collectedTraces });
        session.updatedAt = Date.now();
        saveWorkspacesState();
        renderWorkspaceTree();
      }
      state.sending = false;
      state.abortController = null;
      $("sendBtn").disabled = false;
      $("stopBtn").classList.add("hidden");
    }
  }

  async function stopGeneration() {
    if (state.abortController) {
      state.abortController.abort();
    }
    if (relay.connected) {
      await relay.cancelRunningTool();
    }
  }

  // ---- Keyboard-Navigable Slash Autocomplete ----
  function renderSlashMenu() {
    const menu = $("slashMenu");
    if (!state.slashMatches.length) {
      hideSlashMenu();
      return;
    }
    menu.innerHTML = "";
    state.slashMatches.forEach((sk, idx) => {
      const div = document.createElement("div");
      div.className = `slash-item ${idx === state.slashIndex ? "active" : ""}`;
      div.setAttribute("role", "option");
      div.innerHTML = `<div class="slash-item-name">/${escapeHtml(sk.slug)}</div><div class="slash-item-desc">${escapeHtml(sk.description || sk.title)}</div>`;
      div.onclick = async () => {
        $("chatInput").value = "";
        hideSlashMenu();
        await activateExplicitSkill(sk.slug);
      };
      menu.appendChild(div);
    });
    menu.classList.remove("hidden");
  }

  function updateSlashMenu() {
    const val = $("chatInput").value;
    if (!val.startsWith("/") || /\s/.test(val) || !relay.localSkills.length) {
      hideSlashMenu();
      return;
    }
    const query = val.slice(1).toLowerCase();
    state.slashMatches = relay.localSkills.filter(
      (s) => s.slug.toLowerCase().includes(query) || (s.title || "").toLowerCase().includes(query)
    );
    state.slashIndex = 0;
    renderSlashMenu();
  }

  function hideSlashMenu() {
    state.slashMatches = [];
    state.slashIndex = 0;
    $("slashMenu").classList.add("hidden");
  }

  // ---- Skill Extraction & Upload Modal ----
  function openSkillEditor(data = {}, titleText = "스킬 편집 & 저장") {
    $("skillModalTitle").textContent = titleText;
    $("skTitle").value = data.title || "";
    $("skSlug").value = data.slug || "";
    $("skDesc").value = data.description || "";
    $("skTags").value = (data.tags || []).join(", ");
    $("skContent").value = data.content_md || "";
    $("skAuthorLabel").textContent = relay.userId || "미연결";
    openModal("skillModal");
  }

  async function extractChatToSkill() {
    if (!state.messages.length) {
      showToast("Skill화할 대화 내용이 없습니다.");
      return;
    }
    showToast("대화를 표준 SKILL.md로 정제하는 중...");
    try {
      const res = await fetch("/api/skills/extract", {
        method: "POST",
        headers: apiHeaders(),
        body: JSON.stringify({ messages: state.messages, user_id: relay.userId }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || "Skill 추출 실패");
      }
      const data = await res.json();
      openSkillEditor(data, "현재 대화 Skill화 (검토 및 저장)");
    } catch (e) {
      showToast(e.message);
    }
  }

  async function saveSkillFromModal() {
    const title = $("skTitle").value.trim();
    const rawSlug = $("skSlug").value.trim();
    const description = $("skDesc").value.trim();
    const tags = $("skTags").value.split(",").map((s) => s.trim()).filter(Boolean);
    const content_md = $("skContent").value.trim();
    const saveLocal = $("skSaveLocal").checked;
    const shareHub = $("skShareHub").checked;

    if (!title || !description || !content_md) {
      showToast("제목, 설명, 본문을 모두 입력해 주세요.");
      return;
    }
    if (!saveLocal && !shareHub) {
      showToast("로컬 저장 또는 공용 Skill Hub 공유 중 하나 이상을 선택해 주세요.");
      return;
    }

    const safeSlug = slugifyClient(rawSlug || title);

    if (shareHub) {
      if (!relay.userId) {
        showToast("공용 Skill Hub 업로드는 로컬 에이전트 연결(OS 계정 식별)이 필요합니다.");
        return;
      }
      const res = await fetch("/api/skills", {
        method: "POST",
        headers: apiHeaders(),
        body: JSON.stringify({ slug: safeSlug, title, description, tags, content_md, author: relay.userId }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        showToast(err.detail || "Hub 업로드 실패");
        return;
      }
      const created = await res.json();
      if (saveLocal && relay.connected) {
        try {
          await relay.saveLocalSkill(created.slug, created.content_md);
        } catch (e) {
          showToast(`Hub 공유 완료 (로컬 저장 실패: ${e.message})`);
        }
      }
      await Promise.all([loadHubSkills(), loadTop5(), loadHubTags()]);
      showToast("공용 Skill Hub에 공유했습니다.");
    } else if (saveLocal) {
      const fullLocalMd = buildSkillMdClient({
        slug: safeSlug,
        title,
        description,
        tags,
        author: relay.userId || "local",
        content_md,
      });
      if (!relay.connected) {
        downloadTextFile(`${safeSlug}.md`, fullLocalMd);
        showToast("LLM 미연결 상태여서 .md 파일로 다운로드했습니다.");
      } else {
        try {
          await relay.saveLocalSkill(safeSlug, fullLocalMd);
          showToast(`'${safeSlug}.md'를 내 PC 로컬 스킬에 저장했습니다.`);
        } catch (e) {
          showToast(`로컬 저장 실패: ${e.message}`);
          return;
        }
      }
    }
    closeModal("skillModal");
  }

  async function handleDroppedMdFile(file) {
    if (!file) return;
    const text = await file.text();
    try {
      const res = await fetch("/api/skills/parse-md", {
        method: "POST",
        headers: apiHeaders(),
        body: JSON.stringify({ filename: file.name, content_md: text }),
      });
      const data = await res.json();
      openSkillEditor(data, `파일 업로드 검토 (${file.name})`);
    } catch (_) {
      openSkillEditor({ slug: slugifyClient(file.name.replace(/\.md$/i, "")), content_md: text }, file.name);
    }
  }

  // ---- Preview & Modal Helpers ----
  function openPreviewModal(sk) {
    state.previewSkill = sk;
    $("previewTitle").textContent = sk.title || sk.slug;
    $("previewMeta").textContent = sk.isLocal
      ? `로컬 스킬 · /${sk.slug}`
      : `등록자 @${sk.author} · 좋아요 ${sk.like_count} · /${sk.slug}`;
    $("previewContent").textContent = sk.content_md || "";
    $("previewInstallLocalBtn").classList.toggle("hidden", Boolean(sk.isLocal));
    $("previewUseInChatBtn").classList.toggle("hidden", !sk.isLocal);
    openModal("previewModal");
  }

  function openModal(id) { $(id).classList.remove("hidden"); }
  function closeModal(id) {
    $(id).classList.add("hidden");
    if (id === "installModal") stopAutoPolling();
  }

  function switchTab(name) {
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const active = b.dataset.tab === name;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
    if (name === "hub") {
      loadHubSkills();
      loadHubTags();
    }
  }

  async function attemptSchemeConnect(statusTarget = null) {
    if (statusTarget) statusTarget.textContent = "로컬 에이전트 기동 및 연결 시도 중...";
    const ok = await relay.launchAndConnect(
      state.config.agent_scheme,
      state.config.server_url,
      $("workspaceInput").value.trim(),
      2
    );
    if (statusTarget) {
      statusTarget.textContent = ok
        ? "연결되었습니다!"
        : "응답이 없습니다. 터미널에서 1회 설치를 먼저 진행했는지 확인해 주세요.";
    }
    return ok;
  }

  // ---- Event Wiring ----
  document.querySelectorAll(".tab-btn").forEach((b) => (b.onclick = () => switchTab(b.dataset.tab)));
  document.querySelectorAll("[data-close]").forEach((b) => (b.onclick = () => closeModal(b.dataset.close)));
  document.querySelectorAll(".modal").forEach((m) => {
    m.addEventListener("click", (e) => {
      if (e.target === m) closeModal(m.id);
    });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      document.querySelectorAll(".modal:not(.hidden)").forEach((m) => closeModal(m.id));
    }
  });

  $("themeToggleBtn").onclick = () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme(next);
  };

  // Settings / First-Use Notice Modal
  $("openSettingsBtn").onclick = () => openSettingsModal(!state.userConfig.knox_id);
  $("saveSettingsBtn").onclick = saveSettingsFromModal;
  $("settingsLaterBtn").onclick = () => {
    state.userConfig.onboarded = true;
    saveUserConfigLocal();
  };
  $("cfgKnoxId").addEventListener("keydown", (e) => {
    if (e.key === "Enter") saveSettingsFromModal();
  });
  $("settingsCopyCmdBtn").onclick = async () => {
    const ok = await copyToClipboard($("settingsInstallCmd").textContent);
    showToast(ok ? "설치 명령어를 복사했습니다. (Ctrl+V 붙여넣기 가능)" : "클립보드 복사에 실패했습니다.");
  };
  $("settingsConnectBtn").onclick = () => attemptSchemeConnect($("settingsConnectStatus"));

  // Skill Popup Button
  $("openSkillPopupBtn").onclick = () => {
    openModal("skillPopupModal");
    loadTop5();
    if (relay.connected) relay.refreshLocalSkills();
  };
  $("goToHubFromPopupBtn").onclick = () => {
    closeModal("skillPopupModal");
    switchTab("hub");
  };

  // Add Workspace Form (Left Sidebar)
  $("toggleAddWsBtn").onclick = () => {
    const form = $("addWorkspaceForm");
    const willShow = form.classList.contains("hidden");
    form.classList.toggle("hidden", !willShow);
    if (willShow) {
      if (!$("newWsPathInput").value.trim() && $("workspaceInput").value.trim()) {
        $("newWsPathInput").value = $("workspaceInput").value.trim();
      }
      $("newWsPathInput").focus();
    }
  };
  $("cancelAddWsBtn").onclick = () => {
    $("addWorkspaceForm").classList.add("hidden");
    $("newWsPathInput").value = "";
    $("newWsNameInput").value = "";
  };
  $("addWorkspaceForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const path = $("newWsPathInput").value.trim();
    const name = $("newWsNameInput").value.trim();
    if (!path) return;
    registerWorkspace(path, name, true);
    $("addWorkspaceForm").classList.add("hidden");
    $("newWsPathInput").value = "";
    $("newWsNameInput").value = "";
    showToast(`Workspace '${name || basenameOfPath(path)}' 등록됨`);
  });

  $("harnessBadge").onclick = () => openModal("installModal");
  $("extractSkillBtn").onclick = extractChatToSkill;
  $("saveSkillBtn").onclick = saveSkillFromModal;
  $("newSkillBtn").onclick = () => openSkillEditor({}, "새 스킬 직접 등록");
  $("sendBtn").onclick = () => sendChatMessage();
  $("stopBtn").onclick = stopGeneration;

  $("clearChatBtn").onclick = () => {
    if (state.sending) stopGeneration();
    const sess = getActiveSession();
    if (sess) {
      sess.messages = [];
      sess.uiTurns = [];
      sess.title = "새 세션";
      sess.updatedAt = Date.now();
      state.messages = sess.messages;
      saveWorkspacesState();
      renderWorkspaceTree();
      renderSessionChatTranscript(sess);
    } else {
      state.messages = [];
      renderSessionChatTranscript(null);
    }
    showToast("현재 세션 대화를 비웠습니다.");
  };
  $("clearActiveSkillBtn").onclick = () => {
    state.activeExplicitSkill = null;
    $("activeSkillChip").classList.add("hidden");
  };

  document.querySelectorAll(".starter-card").forEach((card) => {
    card.onclick = () => sendChatMessage(card.dataset.prompt || "");
  });

  // Banner actions (Ctrl+V safe clipboard copy!)
  $("bannerCopyBtn").onclick = async () => {
    const ok = await copyToClipboard($("bannerInstallCmd").textContent);
    showToast(ok ? "설치 명령어를 복사했습니다. (Ctrl+V 붙여넣기 가능)" : "클립보드 복사에 실패했습니다.");
  };
  $("bannerConnectBtn").onclick = () => attemptSchemeConnect(null);
  $("bannerDismissBtn").onclick = () => {
    state.bannerDismissed = true;
    $("installBanner").classList.add("hidden");
  };

  // Chat input + Slash keyboard nav
  $("chatInput").addEventListener("input", updateSlashMenu);
  $("chatInput").addEventListener("keydown", async (e) => {
    const menuOpen = !$("slashMenu").classList.contains("hidden") && state.slashMatches.length > 0;
    if (menuOpen) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        state.slashIndex = (state.slashIndex + 1) % state.slashMatches.length;
        renderSlashMenu();
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        state.slashIndex = (state.slashIndex - 1 + state.slashMatches.length) % state.slashMatches.length;
        renderSlashMenu();
        return;
      }
      if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
        e.preventDefault();
        const picked = state.slashMatches[state.slashIndex];
        $("chatInput").value = "";
        hideSlashMenu();
        if (picked) await activateExplicitSkill(picked.slug);
        return;
      }
      if (e.key === "Escape") {
        hideSlashMenu();
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendChatMessage();
    }
  });

  // Topbar Workspace apply & sync with Sidebar Workspace list
  $("workspaceInput").addEventListener("input", syncWorkspaceDirtyUI);
  $("workspaceInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") $("applyWorkspaceBtn").click();
  });
  $("applyWorkspaceBtn").onclick = async () => {
    const p = $("workspaceInput").value.trim();
    if (!p) return;
    if (relay.connected) {
      try {
        await relay.setWorkspace(p);
        registerWorkspace(relay.workspacePath, "", true);
        syncWorkspaceDirtyUI();
        showToast(`작업 경로를 ${relay.workspacePath}로 고정했습니다.`);
      } catch (e) {
        showToast(e.message);
      }
    } else {
      registerWorkspace(p, "", true);
      showToast(`Workspace '${basenameOfPath(p)}' 등록됨 (연결 시 자동 적용)`);
    }
  };

  $("refreshLocalSkillsBtn").onclick = () => relay.connected && relay.refreshLocalSkills();
  $("refreshTop5Btn").onclick = loadTop5;

  // Hub search & segmented sort
  let searchDebounce = null;
  $("hubSearchInput").addEventListener("input", () => {
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(loadHubSkills, 200);
  });
  $("hubSearchInput").addEventListener("keydown", (e) => { if (e.key === "Enter") loadHubSkills(); });
  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.onclick = () => {
      state.hubSort = btn.dataset.sort;
      document.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      loadHubSkills();
    };
  });

  // Drag & Drop .md upload
  const dz = $("dropZone");
  $("browseMdBtn").onclick = () => $("mdFileInput").click();
  $("mdFileInput").onchange = (e) => {
    handleDroppedMdFile(e.target.files[0]);
    e.target.value = "";
  };
  dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag-over"); });
  dz.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("drag-over");
    handleDroppedMdFile(e.dataTransfer.files[0]);
  });

  // Install & Connect Modal actions (Ctrl+V safe clipboard copy!)
  $("copyInstallCmdBtn").onclick = async () => {
    const ok = await copyToClipboard($("installCmdText").textContent);
    showToast(ok ? "설치 명령어를 복사했습니다. (Ctrl+V 붙여넣기 가능)" : "클립보드 복사에 실패했습니다.");
  };
  $("launchSchemeBtn").onclick = () => attemptSchemeConnect($("connectPollingStatus"));
  $("toggleAutoPollBtn").onclick = () => {
    if (state.autoPollTimer) {
      stopAutoPolling();
      $("connectPollingStatus").textContent = "자동 감지를 중지했습니다.";
      return;
    }
    $("toggleAutoPollBtn").textContent = "폴링 중지";
    $("connectPollingStatus").textContent = "설치 완료 후 자동 연결을 대기 중입니다 (5초 간격)...";
    state.autoPollTimer = setInterval(async () => {
      if (relay.connected || relay.connecting) return;
      const ok = await relay.launchAndConnect(
        state.config.agent_scheme,
        state.config.server_url,
        $("workspaceInput").value.trim(),
        1
      );
      if (ok) stopAutoPolling();
    }, 5000);
  };
  $("manualConnectBtn").onclick = async () => {
    const port = Number($("manualPortInput").value);
    const token = $("manualTokenInput").value.trim();
    if (!port || !token) return showToast("포트와 토큰을 모두 입력해 주세요.");
    try {
      await relay.connectDirect(port, token, $("workspaceInput").value.trim());
      showToast("수동 연결에 성공했습니다.");
    } catch (e) {
      showToast(e.message);
    }
  };

  $("previewDownloadMdBtn").onclick = () => {
    if (state.previewSkill) downloadTextFile(`${state.previewSkill.slug || "skill"}.md`, state.previewSkill.content_md || "");
  };
  $("previewInstallLocalBtn").onclick = () => {
    if (state.previewSkill) installHubSkillToLocal(state.previewSkill);
  };
  $("previewUseInChatBtn").onclick = async () => {
    if (state.previewSkill) {
      closeModal("previewModal");
      closeModal("skillPopupModal");
      await activateExplicitSkill(state.previewSkill.slug);
    }
  };

  // ---- Boot ----
  (async () => {
    initTheme();
    loadUserConfigLocal();
    loadWorkspacesState();
    const activeWs = getActiveWorkspace();
    const activeSess = getActiveSession();
    if (activeWs && activeSess) {
      if (activeWs.path) $("workspaceInput").value = activeWs.path;
      state.messages = activeSess.messages || (activeSess.messages = []);
      renderSessionChatTranscript(activeSess);
    }
    renderWorkspaceTree();

    await loadConfig();
    await Promise.all([loadTop5(), loadHubSkills(), loadHubTags()]);

    let previouslyInstalled = false;
    try { previouslyInstalled = localStorage.getItem(STORAGE_INSTALLED) === "1"; } catch (_) {}

    if (previouslyInstalled) {
      const ok = await relay.launchAndConnect(
        state.config.agent_scheme,
        state.config.server_url,
        activeWs?.path || state.userConfig.default_workspace || "",
        1
      );
      if (!ok && !state.bannerDismissed) {
        $("installBanner").classList.remove("hidden");
      }
    } else if (!state.bannerDismissed) {
      $("installBanner").classList.remove("hidden");
    }

    // Show First-Use Notice & Settings modal automatically if user hasn't configured KNOX ID yet
    if (!state.userConfig.onboarded || !state.userConfig.knox_id) {
      openSettingsModal(true);
    }
  })();
})();
