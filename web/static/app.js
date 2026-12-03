/**
 * Main Web UI application logic (zero external dependencies).
 * Features: SSE streaming chat, 3-tier local tool relay with cancellation,
 * Seamless auto-connect, rich Markdown renderer, keyboard slash menu, and Skill Hub.
 */
(() => {
  const relay = new window.HarnessRelay();
  const STORAGE_INSTALLED = "webh_harness_installed";
  const STORAGE_THEME = "webh_theme";

  const state = {
    config: { app_title: "LLM Agent & Skill Hub", agent_scheme: "myagent", server_url: location.origin, llm_model: "" },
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
  };

  // ---- Utilities ----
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
    return headers;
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
    // Extract fenced code blocks into placeholders first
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

      // Horizontal rule
      if (/^(?:---+|\*\*\*+)$/.test(trimmed)) {
        out.push("<hr />");
        i++;
        continue;
      }

      // Headings
      const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        const level = hMatch[1].length;
        out.push(`<h${level}>${renderInlineMd(hMatch[2])}</h${level}>`);
        i++;
        continue;
      }

      // Blockquote
      if (trimmed.startsWith(">")) {
        const bq = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          bq.push(renderInlineMd(lines[i].trim().replace(/^>\s?/, "")));
          i++;
        }
        out.push(`<blockquote>${bq.join("<br />")}</blockquote>`);
        continue;
      }

      // Markdown Table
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

      // Unordered list
      if (/^\s*[-*+]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          items.push(`<li>${renderInlineMd(lines[i].replace(/^\s*[-*+]\s+/, ""))}</li>`);
          i++;
        }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(`<li>${renderInlineMd(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
          i++;
        }
        out.push(`<ol>${items.join("")}</ol>`);
        continue;
      }

      // Paragraph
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
        try {
          await navigator.clipboard.writeText(codeEl.textContent || "");
          btn.textContent = "복사됨";
          setTimeout(() => { btn.textContent = "복사"; }, 1400);
        } catch (_) {
          showToast("클립보드 복사 권한이 없어 직접 복사해 주세요.");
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

  // ---- Config & Harness Status ----
  async function loadConfig() {
    const res = await fetch("/api/config");
    state.config = await res.json();
    $("appTitle").textContent = state.config.app_title;
    document.title = state.config.app_title;
    const installCmd = `curl -s ${state.config.server_url}/install.sh | bash`;
    $("installCmdText").textContent = installCmd;
    $("bannerInstallCmd").textContent = installCmd;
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

      if (info.workspacePath && !$("workspaceInput").value.trim()) {
        $("workspaceInput").value = info.workspacePath;
      } else if (info.workspacePath && !$("workspaceBox").classList.contains("is-dirty")) {
        $("workspaceInput").value = info.workspacePath;
      }
      if (info.workspaceWarning) {
        showToast(`Workspace 경로 안내: ${info.workspaceWarning}`);
      }
      $("skAuthorLabel").textContent = info.userId || "unknown";
      $("installBanner").classList.add("hidden");
      stopAutoPolling();
      closeModal("installModal");
      // Refresh likes with verified user_id
      loadHubSkills();
      loadTop5();
    } else if (info.connecting) {
      badge.classList.add("status-connecting");
      txt.textContent = "하네스 연결 중...";
    } else {
      badge.classList.add("status-offline");
      txt.textContent = "하네스 미연결";
      $("skAuthorLabel").textContent = "미연결";
      if (!state.bannerDismissed) {
        $("installBanner").classList.remove("hidden");
      }
    }
    syncWorkspaceDirtyUI();
    renderLocalSkills(info.localSkills || []);
  }

  relay.onStatusChange = updateHarnessUI;

  // ---- Local Skills Sidebar ----
  function renderLocalSkills(skills) {
    const ul = $("localSkillsList");
    $("localSkillsCount").textContent = String(skills.length);
    if (!relay.connected) {
      ul.innerHTML = `<li class="empty-hint">로컬 하네스를 연결하면 <code>~/.agent-harness/skills</code> 목록이 표시됩니다.</li>`;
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
      li.querySelector(".use-btn").onclick = () => activateExplicitSkill(sk.slug);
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
      showToast("좋아요는 로컬 하네스 연결(OS 계정 식별) 후 이용할 수 있습니다.");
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
    showToast("로컬 하네스 미연결 상태여서 .md 파일로 다운로드했습니다.");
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

  function appendUserBubble(text) {
    hideWelcome();
    const wrap = document.createElement("div");
    wrap.className = "msg msg-user";
    wrap.innerHTML = `<div class="msg-bubble">${escapeHtml(text)}</div>`;
    $("chatMessages").appendChild(wrap);
    scrollChatBottom();
  }

  function createAssistantTurnView() {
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
    scrollChatBottom();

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
        scrollChatBottom();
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
        scrollChatBottom();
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

    // Auto-sync dirty workspace path before sending so LLM & Go harness stay identical
    const inputWorkspace = $("workspaceInput").value.trim();
    if (relay.connected && inputWorkspace && inputWorkspace !== relay.workspacePath) {
      try {
        await relay.setWorkspace(inputWorkspace);
      } catch (e) {
        showToast(`Workspace 적용 실패: ${e.message}`);
        return;
      }
    }

    // Detect leading /slug command (supports English, Korean, digits, dot, underscore, hyphen)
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

    state.sending = true;
    $("sendBtn").disabled = true;
    $("stopBtn").classList.remove("hidden");

    const turnView = createAssistantTurnView();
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
            local_skills: relay.localSkills,
            explicit_skill: explicitForThisTurn,
            harness_connected: relay.connected,
          }),
        });
        explicitForThisTurn = null;

        if (!resp.ok) {
          const err = await resp.json().catch(() => ({}));
          turnView.setFinalText(`**오류:** ${err.detail || resp.statusText}`);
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
            turnView.addToolTrace("server", p.tool, p.arguments || {}, p.result || "");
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
          turnView.setFinalText(`**오류:** ${streamError}`);
          finished = true;
          break;
        }

        if (!turnResult) {
          turnView.setFinalText("응답 스트림이 예기치 않게 종료되었습니다.");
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
            turnView.setStatus(`로컬 하네스 실행 중 (${fnName})...`);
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
            turnView.addToolTrace("local", fnName, displayArgs, resultContent.slice(0, 1200));
            state.messages.push({
              role: "tool",
              tool_call_id: tc.id,
              name: fnName,
              content: resultContent,
            });
          }
          continue;
        }

        turnView.setFinalText(data.assistant_message?.content || "(빈 응답)");
        finished = true;
        break;
      }

      if (!finished) {
        const fallbackMsg = "연속 로컬 툴 호출 한도(8회)에 도달했습니다. 요청을 나누어 다시 시도해 주세요.";
        state.messages.push({ role: "assistant", content: fallbackMsg });
        turnView.setFinalText(fallbackMsg);
      }
    } catch (e) {
      if (e.name === "AbortError") {
        const stopMsg = "사용자가 실행을 중단했습니다.";
        // Ensure conversation history never ends on a dangling tool message
        if (state.messages.length && state.messages[state.messages.length - 1].role === "tool") {
          state.messages.push({ role: "assistant", content: stopMsg });
        }
        turnView.setFinalText(stopMsg);
      } else {
        turnView.setFinalText(`**통신 오류:** ${e.message}`);
      }
    } finally {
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
        showToast("공용 Skill Hub 업로드는 로컬 하네스 연결(OS 계정 식별)이 필요합니다.");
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
      // Rebuild frontmatter from edited modal fields so metadata is never lost on local-only save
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
        showToast("로컬 하네스 미연결 상태여서 .md 파일로 다운로드했습니다.");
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
    if (statusTarget) statusTarget.textContent = "로컬 하네스 기동 및 연결 시도 중...";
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

  $("harnessBadge").onclick = () => openModal("installModal");
  $("extractSkillBtn").onclick = extractChatToSkill;
  $("saveSkillBtn").onclick = saveSkillFromModal;
  $("newSkillBtn").onclick = () => openSkillEditor({}, "새 스킬 직접 등록");
  $("sendBtn").onclick = () => sendChatMessage();
  $("stopBtn").onclick = stopGeneration;

  $("clearChatBtn").onclick = () => {
    if (state.sending) stopGeneration();
    state.messages = [];
    const container = $("chatMessages");
    container.querySelectorAll(".msg").forEach((m) => m.remove());
    const welcome = $("chatWelcome");
    if (welcome) welcome.classList.remove("hidden");
    showToast("대화를 초기화했습니다.");
  };
  $("clearActiveSkillBtn").onclick = () => {
    state.activeExplicitSkill = null;
    $("activeSkillChip").classList.add("hidden");
  };

  // Starter cards
  document.querySelectorAll(".starter-card").forEach((card) => {
    card.onclick = () => sendChatMessage(card.dataset.prompt || "");
  });

  // Banner actions
  $("bannerCopyBtn").onclick = async () => {
    try {
      await navigator.clipboard.writeText($("bannerInstallCmd").textContent);
      showToast("1줄 설치 명령어를 복사했습니다.");
    } catch (_) {
      showToast("클립보드 복사 권한이 없어 명령어를 직접 선택해 복사해 주세요.");
    }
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

  // Workspace apply & dirty tracking
  $("workspaceInput").addEventListener("input", syncWorkspaceDirtyUI);
  $("workspaceInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") $("applyWorkspaceBtn").click();
  });
  $("applyWorkspaceBtn").onclick = async () => {
    const p = $("workspaceInput").value.trim();
    if (!p) return;
    if (!relay.connected) {
      showToast("먼저 로컬 하네스를 연결해 주세요.");
      openModal("installModal");
      return;
    }
    try {
      await relay.setWorkspace(p);
      syncWorkspaceDirtyUI();
      showToast(`작업 경로를 ${relay.workspacePath}로 고정했습니다.`);
    } catch (e) {
      showToast(e.message);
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

  // Install & Connect Modal actions
  $("copyInstallCmdBtn").onclick = async () => {
    try {
      await navigator.clipboard.writeText($("installCmdText").textContent);
      showToast("설치 명령어를 복사했습니다.");
    } catch (_) {
      showToast("클립보드 복사 권한이 없어 직접 선택해 복사해 주세요.");
    }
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
      await activateExplicitSkill(state.previewSkill.slug);
    }
  };

  // ---- Boot (with Seamless auto-connect for returning users) ----
  (async () => {
    initTheme();
    await loadConfig();
    await Promise.all([loadTop5(), loadHubSkills(), loadHubTags()]);

    let previouslyInstalled = false;
    try { previouslyInstalled = localStorage.getItem(STORAGE_INSTALLED) === "1"; } catch (_) {}

    if (previouslyInstalled) {
      const ok = await relay.launchAndConnect(
        state.config.agent_scheme,
        state.config.server_url,
        "",
        1
      );
      if (!ok && !state.bannerDismissed) {
        $("installBanner").classList.remove("hidden");
      }
    } else if (!state.bannerDismissed) {
      $("installBanner").classList.remove("hidden");
    }
  })();
})();
