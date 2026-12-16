/**
 * Browser <-> Local Thin Agent (ws://127.0.0.1:<port>) JSON-RPC Relay Client.
 * Supports custom URL scheme launch (<scheme>://start?port=...&token=...),
 * sessionStorage reuse across page reloads, 25s heartbeat keepalive,
 * automatic reconnect on transient drops, and command cancellation.
 */
class HarnessRelay {
  constructor() {
    this.ws = null;
    this.connected = false;
    this.connecting = false;
    this.port = null;
    this.userId = "";
    this.agentKey = ""; // proves userId to the server (X-Agent-Key); never shown or stored by the page
    this.hostname = "";
    this.version = "";
    this.workspacePath = "";
    this.requestedWorkspacePath = "";
    this.workspaceWarning = "";
    this.userConfig = { knox_id: "", default_workspace: "", path: "" };
    this.personalAgentsMd = "";
    this.personalAgentsMdPath = "";
    this.localSkills = [];
    this.mcpTools = [];
    this.mcpServers = [];
    this.pending = new Map();
    this.reqSeq = 1;
    this.activeRunReqIds = new Set();
    this.onStatusChange = null;

    this._lastPort = null;
    this._lastToken = "";
    this._lastScheme = "";
    this._lastServerUrl = "";
    this._heartbeatTimer = null;
    this._schemeFallbackTimer = null;
    this._reconnecting = false;
    this._wsOpening = false;
    this._imageCache = new Map();
    this._wsMutex = Promise.resolve();
    this._schedulerEnvCache = null;
    this.localEnvScript = "";
    this.pythonVenv = "";
    this._storageKey = "spicemate_relay_session_v1";

    if (typeof document !== "undefined" && document.addEventListener) {
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible" && this.connected) {
          this._sendHeartbeat();
        }
      });
    }
  }

  _randomPort() {
    return 30000 + Math.floor(Math.random() * 25000);
  }

  _randomToken() {
    const arr = new Uint8Array(24);
    if (window.crypto && window.crypto.getRandomValues) {
      window.crypto.getRandomValues(arr);
    } else {
      for (let i = 0; i < arr.length; i++) arr[i] = Math.floor(Math.random() * 256);
    }
    return Array.from(arr, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  _saveSession(port, token) {
    this._lastPort = port;
    this._lastToken = token;
    try {
      sessionStorage.setItem(this._storageKey, JSON.stringify({ port, token }));
    } catch (_) {}
  }

  _loadSession() {
    try {
      const raw = sessionStorage.getItem(this._storageKey);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (parsed && parsed.port && parsed.token) {
        return { port: Number(parsed.port), token: String(parsed.token) };
      }
    } catch (_) {}
    return null;
  }

  _clearSession() {
    try {
      sessionStorage.removeItem(this._storageKey);
    } catch (_) {}
  }

  _cancelSchemeFallback() {
    if (this._schemeFallbackTimer) {
      clearTimeout(this._schemeFallbackTimer);
      this._schemeFallbackTimer = null;
    }
  }

  _startHeartbeat() {
    this._stopHeartbeat();
    this._heartbeatTimer = setInterval(() => {
      if (this.connected) this._sendHeartbeat();
    }, 25000);
  }

  _stopHeartbeat() {
    if (this._heartbeatTimer) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
  }

  async _sendHeartbeat() {
    if (!this.connected || !this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    let timer = null;
    try {
      await Promise.race([
        this.call("ping", {}).catch((err) => {
          // Older v1.2.0 agent replies "알 수 없는 메서드: ping" after calling a.touch(),
          // which still proves the socket is alive and keeps idleWatchdog reset.
          if (err && /알 수 없는 메서드:\s*ping/i.test(String(err.message || ""))) {
            return { pong: true };
          }
          throw err;
        }),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("heartbeat timeout")), 8000);
        }),
      ]);
    } catch (_) {
      // Force close stale socket so onclose triggers clean auto-reconnect
      try {
        if (this.ws) this.ws.close();
      } catch (__) {}
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  _notify() {
    if (typeof this.onStatusChange === "function") {
      this.onStatusChange({
        connected: this.connected,
        connecting: this.connecting,
        port: this.port,
        userId: this.userId,
        hostname: this.hostname,
        version: this.version,
        workspacePath: this.workspacePath,
        workspaceWarning: this.workspaceWarning,
        userConfig: this.userConfig,
        personalAgentsMd: this.personalAgentsMd,
        personalAgentsMdPath: this.personalAgentsMdPath,
        localSkills: this.localSkills,
        mcpTools: this.mcpTools,
        mcpServers: this.mcpServers,
      });
    }
  }

  setLaunchContext(scheme, serverUrl) {
    if (scheme) this._lastScheme = scheme;
    if (serverUrl) this._lastServerUrl = serverUrl;
  }

  async tryReconnectStored(workspacePath = "") {
    const saved = this._loadSession();
    if (!saved) return false;
    this.connecting = true;
    this._notify();
    try {
      await this.connectDirect(saved.port, saved.token, workspacePath);
      return true;
    } catch (_) {
      this._clearSession();
      return false;
    } finally {
      this.connecting = false;
      this._notify();
    }
  }

  async _autoReconnect() {
    if (this._reconnecting || this.connected) return;
    this._reconnecting = true;
    this.connecting = true;
    this._notify();
    try {
      const port = this._lastPort;
      const token = this._lastToken;
      const wsPath = this.workspacePath || "";

      // 1) Try direct reconnect to the already-running local agent (no browser dialog)
      if (port && token) {
        const delays = [400, 1200, 2500];
        for (const ms of delays) {
          await new Promise((r) => setTimeout(r, ms));
          if (this.connected) return;
          try {
            await this.connectDirect(port, token, wsPath);
            return;
          } catch (_) {
            // retry
          }
        }
      }

      // 2) If local agent process exited, silently re-launch once via custom scheme
      if (this._lastScheme && this._lastServerUrl && !this.connected) {
        await this.launchAndConnect(this._lastScheme, this._lastServerUrl, wsPath, 1);
      }
    } finally {
      this._reconnecting = false;
      this.connecting = false;
      this._notify();
    }
  }

  triggerScheme(scheme, port, token, serverUrl) {
    this._cancelSchemeFallback();
    const url =
      `${scheme}://start?port=${encodeURIComponent(port)}` +
      `&token=${encodeURIComponent(token)}` +
      `&server=${encodeURIComponent(serverUrl)}`;
    // Modern browsers: hidden-iframe navigation launches the external handler silently.
    const iframe = document.createElement("iframe");
    iframe.style.display = "none";
    iframe.src = url;
    document.body.appendChild(iframe);
    setTimeout(() => iframe.remove(), 1500);
    // Some browsers (e.g. old Firefox ESR) silently block custom-scheme launches
    // from hidden iframes. Fall back to direct navigation only if not yet connecting/connected.
    this._schemeFallbackTimer = setTimeout(() => {
      this._schemeFallbackTimer = null;
      if (!this.connected && !this._wsOpening) {
        try { window.location.href = url; } catch (_) {}
      }
    }, 1200);
  }

  async launchAndConnect(scheme, serverUrl, workspacePath = "", maxAttempts = 2) {
    this.setLaunchContext(scheme, serverUrl);
    this.connecting = true;
    this._notify();
    try {
      for (let attempt = 1; attempt <= maxAttempts; attempt++) {
        const port = this._randomPort();
        const token = this._randomToken();
        this.triggerScheme(scheme, port, token, serverUrl);

        // Poll ws://127.0.0.1:<port> while launcher spawns the Go binary
        for (let i = 0; i < 14; i++) {
          await new Promise((r) => setTimeout(r, 450));
          try {
            await this.connectDirect(port, token, workspacePath);
            this._cancelSchemeFallback();
            return true;
          } catch (_) {
            // continue polling
          }
        }
        this._cancelSchemeFallback();
        if (attempt < maxAttempts) {
          // Wait 1s before retrying with a fresh dynamic port (Spec 3.2)
          await new Promise((r) => setTimeout(r, 1000));
        }
      }
      return false;
    } finally {
      this._cancelSchemeFallback();
      this.connecting = false;
      this._notify();
    }
  }

  connectDirect(port, token, workspacePath = "") {
    return new Promise((resolve, reject) => {
      if (this.ws) {
        const prev = this.ws;
        this.ws = null;
        try { prev.onclose = null; prev.close(); } catch (_) {}
      }
      const ws = new WebSocket(`ws://127.0.0.1:${port}/ws`);
      let settled = false;
      this._wsOpening = true;

      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          this._wsOpening = false;
          try { ws.onclose = null; ws.close(); } catch (_) {}
          reject(new Error("로컬 에이전트 연결 시간 초과"));
        }
      }, 2500);

      ws.onopen = async () => {
        this._cancelSchemeFallback();
        this.ws = ws;
        try {
          const ready = await this.call("session.init", {
            token,
            workspace_path: workspacePath,
          });
          clearTimeout(timer);
          this._wsOpening = false;
          this.connected = true;
          this.connecting = false;
          this.port = port;
          this.userId = ready.user_id || "";
          this.agentKey = ready.agent_key || "";
          this.hostname = ready.hostname || "";
          this.version = ready.version || "";
          this.workspacePath = ready.workspace_path || workspacePath;
          this.requestedWorkspacePath = workspacePath || this.workspacePath;
          this.workspaceWarning = ready.workspace_warning || "";
          this.userConfig = ready.user_config || { knox_id: "", default_workspace: "", path: "" };
          this.personalAgentsMd = typeof ready.agents_md?.content === "string" ? ready.agents_md.content : "";
          this.personalAgentsMdPath = ready.agents_md?.path || "";
          this.localSkills = ready.local_skills || [];
          this._saveSession(port, token);
          this._startHeartbeat();
          settled = true;
          this._notify();
          resolve(ready);
        } catch (err) {
          clearTimeout(timer);
          this._wsOpening = false;
          settled = true;
          try { ws.onclose = null; ws.close(); } catch (_) {}
          reject(err);
        }
      };

      ws.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data);
          if (msg.id && this.pending.has(msg.id)) {
            const { resolve: res, reject: rej, cancelBucket } = this.pending.get(msg.id);
            this.pending.delete(msg.id);
            this.activeRunReqIds.delete(msg.id);
            if (cancelBucket) cancelBucket.delete(msg.id);
            if (msg.error) rej(new Error(msg.error));
            else res(msg.result);
          }
        } catch (_) {}
      };

      ws.onerror = () => {
        if (!settled) {
          clearTimeout(timer);
          this._wsOpening = false;
          settled = true;
          reject(new Error("WebSocket 연결 실패"));
        }
      };

      ws.onclose = () => {
        if (this.ws !== ws) return;
        const wasConnected = this.connected;
        this._stopHeartbeat();
        this._wsOpening = false;
        this.connected = false;
        this.port = null;
        this.ws = null;
        this.mcpTools = [];
        this.mcpServers = [];
        this._schedulerEnvCache = null;
        this.activeRunReqIds.clear();
        for (const [, p] of this.pending) {
          if (p.cancelBucket) p.cancelBucket.clear();
          p.reject(new Error("로컬 에이전트 연결이 종료되었습니다."));
        }
        this.pending.clear();
        if (wasConnected) {
          this._notify();
          this._autoReconnect();
        }
      };
    });
  }

  static compareSemver(a, b) {
    const pa = String(a || "").replace(/^v/i, "").split(".").map((n) => parseInt(n, 10) || 0);
    const pb = String(b || "").replace(/^v/i, "").split(".").map((n) => parseInt(n, 10) || 0);
    const len = Math.max(3, pa.length, pb.length);
    for (let i = 0; i < len; i++) {
      const va = pa[i] || 0;
      const vb = pb[i] || 0;
      if (va < vb) return -1;
      if (va > vb) return 1;
    }
    return 0;
  }

  disconnectCleanly(keepConnecting = false) {
    this._stopHeartbeat();
    this._cancelSchemeFallback();
    this._clearSession();
    this._reconnecting = true; // suppress auto-reconnect to stale port on intentional close
    try {
      if (this.ws) this.ws.close();
    } catch (_) {}
    this.ws = null;
    this.connected = false;
    this.connecting = Boolean(keepConnecting);
    this.port = null;
    this.version = "";
    this.mcpTools = [];
    this.mcpServers = [];
    this._schedulerEnvCache = null;
    this.activeRunReqIds.clear();
    this._reconnecting = false;
    this._notify();
  }

  async relaunchFresh(scheme, serverUrl, workspacePath = "") {
    this.disconnectCleanly(true);
    return this.launchAndConnect(scheme || this._lastScheme, serverUrl || this._lastServerUrl, workspacePath, 1);
  }

  supportsPerCallWorkspace() {
    const parts = String(this.version || "").replace(/^v/i, "").split(".").map((n) => parseInt(n, 10) || 0);
    const maj = parts[0] || 0;
    const min = parts[1] || 0;
    return maj > 1 || (maj === 1 && min >= 6);
  }

  supportsDesktopNotify() {
    const parts = String(this.version || "").replace(/^v/i, "").split(".").map((n) => parseInt(n, 10) || 0);
    const maj = parts[0] || 0;
    const min = parts[1] || 0;
    const pat = parts[2] || 0;
    return maj > 1 || (maj === 1 && (min > 6 || (min === 6 && pat >= 3)));
  }

  async sendDesktopNotify(title, body = "", { urgent = false } = {}) {
    if (!this.connected || !this.supportsDesktopNotify()) return { sent: false };
    try {
      return await this.call(
        "desktop.notify",
        {
          title: String(title || "DVCmate").slice(0, 120),
          body: String(body || "").slice(0, 280),
          urgent: Boolean(urgent),
        },
        false
      );
    } catch (_) {
      return { sent: false };
    }
  }

  _normalizeWorkspacePath(workspacePath) {
    if (workspacePath && typeof workspacePath === "object") {
      const extracted = workspacePath.workspacePath ?? workspacePath.workspace_path ?? "";
      return typeof extracted === "string" ? extracted.trim() : "";
    }
    return typeof workspacePath === "string" ? workspacePath.trim() : "";
  }

  async _runInWorkspace(workspacePath, fn) {
    const target = this._normalizeWorkspacePath(workspacePath);
    if (!target || this.supportsPerCallWorkspace()) {
      return fn(target);
    }
    // Legacy v1.5.0 agent fallback: serialize cross-workspace calls via session.set_workspace
    const prev = this._wsMutex;
    let release;
    this._wsMutex = new Promise((r) => { release = r; });
    await prev;
    try {
      const curReq = String(this.requestedWorkspacePath || "").replace(/[\\/]+$/, "");
      const curRes = String(this.workspacePath || "").replace(/[\\/]+$/, "");
      const normTarget = target.replace(/[\\/]+$/, "");
      if (normTarget && normTarget !== curReq && normTarget !== curRes) {
        const res = await this.call("session.set_workspace", { workspace_path: target });
        this.requestedWorkspacePath = target;
        this.workspacePath = res.workspace_path || target;
      }
      return await fn("");
    } finally {
      release();
    }
  }

  call(method, params = {}, trackAsRun = false, cancelBucket = null) {
    return new Promise((resolve, reject) => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
        reject(new Error("로컬 에이전트가 연결되어 있지 않습니다."));
        return;
      }
      const id = String(this.reqSeq++);
      if (trackAsRun) this.activeRunReqIds.add(id);
      if (cancelBucket) cancelBucket.add(id);
      this.pending.set(id, { resolve, reject, cancelBucket });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async cancelRunningTool(cancelBucket = null) {
    if (!this.connected) return { cancelled: 0 };
    if (cancelBucket) {
      const ids = Array.from(cancelBucket);
      if (!ids.length) return { cancelled: 0 };
      let total = 0;
      await Promise.all(
        ids.map(async (id) => {
          try {
            const r = await this.call("tool.cancel", { id });
            total += Number(r?.cancelled || 0);
          } catch (_) {}
        })
      );
      return { cancelled: total };
    }
    const ids = Array.from(this.activeRunReqIds);
    const params = ids.length === 1 ? { id: ids[0] } : {};
    try {
      return await this.call("tool.cancel", params);
    } catch (_) {
      return { cancelled: 0 };
    }
  }

  async setWorkspace(path) {
    const target = this._normalizeWorkspacePath(path);
    const res = await this.call("session.set_workspace", { workspace_path: target });
    this.requestedWorkspacePath = target;
    this.workspacePath = res.workspace_path || target;
    this.workspaceWarning = "";
    this._notify();
    return res;
  }

  async validateWorkspace(path, { apply = false } = {}) {
    const target = this._normalizeWorkspacePath(path);
    if (!target) {
      throw new Error("Path를 입력해 주세요.");
    }
    if (!/^(\/|[A-Za-z]:[\\/])/.test(target)) {
      throw new Error("절대 경로가 아닙니다.");
    }
    const prevRequested = this.requestedWorkspacePath || this.workspacePath || "";
    const res = await this.call("session.set_workspace", { workspace_path: target });
    if (!res || typeof res.workspace_path !== "string" || !res.workspace_path.trim()) {
      throw new Error("Path를 찾지 못했습니다.");
    }
    try {
      const dirRes = await this.call("tool.list_dir", { path: "" });
      if (!dirRes || !Array.isArray(dirRes.items)) {
        throw new Error("Path를 찾지 못했습니다.");
      }
    } catch (dirErr) {
      if (prevRequested) {
        try {
          await this.call("session.set_workspace", { workspace_path: prevRequested });
        } catch (_) {}
      }
      throw dirErr;
    }
    if (apply) {
      this.requestedWorkspacePath = target;
      this.workspacePath = res.workspace_path || target;
      this.workspaceWarning = "";
    } else if (prevRequested && prevRequested !== target) {
      try {
        await this.call("session.set_workspace", { workspace_path: prevRequested });
      } catch (_) {}
    }
    return res;
  }

  async listDir(path = "", workspacePath = "") {
    return this._runInWorkspace(workspacePath, (wp) => {
      const params = { path };
      if (wp) params.workspace_path = wp;
      return this.call("tool.list_dir", params);
    });
  }

  async readFile(path, opts = {}) {
    const isObj = opts && typeof opts === "object";
    const targetWs = this._normalizeWorkspacePath(opts);
    return this._runInWorkspace(targetWs, (wp) => {
      const params = { path };
      if (isObj && opts.full) params.full = true;
      if (isObj && opts.start_line) params.start_line = Number(opts.start_line);
      if (isObj && opts.end_line) params.end_line = Number(opts.end_line);
      if (isObj && opts.tail_lines) params.tail_lines = Number(opts.tail_lines);
      if (wp) params.workspace_path = wp;
      return this.call("tool.read_file", params);
    });
  }

  _guardLegacyReadResult(res, args) {
    if (!res || typeof res.content !== "string" || typeof res.total_lines === "number") {
      return res;
    }
    // Client-side safety slice when connected to pre-v1.5.0 binary
    const lines = res.content.split(/\r?\n/);
    const total = lines.length;
    const tailN = Number(args?.tail_lines || 0);
    const startN = Number(args?.start_line || 0);
    const endN = Number(args?.end_line || 0);
    if (tailN > 0) {
      const n = Math.min(tailN, 400);
      const from = Math.max(0, total - n);
      const sliced = lines.slice(from).map((l, i) => `${from + i + 1}: ${l}`).join("\n").slice(0, 48 * 1024);
      return { ...res, total_lines: total, start_line: from + 1, end_line: total, truncated: from > 0, content: sliced };
    }
    if (startN > 0 || endN > 0) {
      const s = Math.max(1, startN || 1);
      const e = Math.min(total, endN && endN >= s ? Math.min(endN, s + 399) : s + 399);
      const sliced = lines.slice(s - 1, e).map((l, i) => `${s + i}: ${l}`).join("\n").slice(0, 48 * 1024);
      return { ...res, total_lines: total, start_line: s, end_line: e, truncated: e < total, content: sliced };
    }
    if (total > 240 || res.content.length > 32 * 1024) {
      const head = lines.slice(0, 120).map((l, i) => `${i + 1}: ${l}`).join("\n").slice(0, 16 * 1024);
      const tailFrom = Math.max(120, total - 120);
      const tail = lines.slice(tailFrom).map((l, i) => `${tailFrom + i + 1}: ${l}`).join("\n").slice(0, 16 * 1024);
      const omitted = Math.max(0, tailFrom - 120);
      return {
        ...res,
        total_lines: total,
        truncated: true,
        hint: "파일이 커서 앞/끝 일부만 표시했습니다. grep_file 또는 read_file(start_line, end_line, tail_lines)을 사용하세요.",
        content: `${head}\n\n... [${omitted} lines omitted (total ${total} lines)] ...\n\n${tail}`,
      };
    }
    return res;
  }

  async grepFile(args, workspacePath = "") {
    return this._runInWorkspace(workspacePath, async (wp) => {
      const callArgs = wp ? { ...args, workspace_path: wp } : args;
      try {
        return await this.call("tool.grep_file", callArgs);
      } catch (err) {
        if (err && /알 수 없는 메서드:\s*tool\.grep_file/i.test(String(err.message || ""))) {
          const sq = (v) => "'" + String(v || "").replace(/'/g, "'\\''") + "'";
          const ic = args.ignore_case === false ? "" : "-i";
          const ctx = Math.max(0, Math.min(5, Number(args.context_lines ?? 2)));
          const maxM = Math.max(1, Math.min(100, Number(args.max_matches || 40)));
          const cmd = `grep -n -E ${ic} -C ${ctx} -m ${maxM} -- ${sq(args.pattern)} ${sq(args.path)} || true`;
          const runParams = wp ? { command: cmd, timeout_sec: 20, workspace_path: wp } : { command: cmd, timeout_sec: 20 };
          const res = await this.call("tool.run_cmd", runParams);
          return { path: args.path, pattern: args.pattern, output: (res?.stdout || "").slice(0, 32 * 1024) };
        }
        throw err;
      }
    });
  }

  async openLocalSkillInGedit(slug, relPath = "") {
    if (!this.connected) {
      throw new Error("로컬 에이전트가 연결되어 있어야 gedit으로 열 수 있습니다.");
    }
    const cleanSlug = String(slug || "").trim();
    if (!cleanSlug) {
      throw new Error("스킬 슬러그가 비어 있습니다.");
    }
    const res = await this.readLocalSkill(cleanSlug);
    const hasFiles = Array.isArray(res?.files) && res.files.length > 0;
    const cfgPath = String(this.userConfig?.path || "").trim();
    const baseSkillsDir = cfgPath
      ? cfgPath.replace(/\\/g, "/").replace(/\/[^/]+$/, "") + "/skills"
      : "";

    if (res?.skill_dir || hasFiles) {
      const skillDir = String(res?.skill_dir || (baseSkillsDir ? `${baseSkillsDir}/${cleanSlug}` : "")).trim();
      if (skillDir) {
        const cleanRel = String(relPath || "").trim();
        if (cleanRel) {
          return this.openInGedit(cleanRel, skillDir);
        }
        try {
          return await this.openInGedit("SKILL.md", skillDir);
        } catch (err) {
          return await this.openInGedit("skill.md", skillDir);
        }
      }
    }

    if (baseSkillsDir) {
      return this.openInGedit(`${cleanSlug}.md`, baseSkillsDir);
    }

    // Legacy fallback if userConfig.path is unavailable
    const relTarget = relPath
      ? `${cleanSlug}/${String(relPath).replace(/^\/+/, "")}`
      : hasFiles
        ? `${cleanSlug}/SKILL.md`
        : `${cleanSlug}.md`;
    const safeRel = "'" + relTarget.replace(/'/g, "'\\''") + "'";
    const cmd =
      `command -v gedit >/dev/null 2>&1 || { echo "gedit 명령어를 찾을 수 없습니다." >&2; exit 127; }; ` +
      `[ -n "$DISPLAY" ] || [ -n "$WAYLAND_DISPLAY" ] || { echo "DISPLAY가 설정되지 않았습니다." >&2; exit 1; }; ` +
      `_target="$HOME/.agent-harness/skills/"${safeRel}; ` +
      `[ -f "$_target" ] || { echo "로컬 스킬 파일을 찾을 수 없습니다: $_target" >&2; exit 1; }; ` +
      `nohup gedit -- "$_target" >/dev/null 2>&1 </dev/null &`;
    const runRes = await this.runUIProbe({ command: cmd, timeout_sec: 10 });
    if (runRes && runRes.exit_code !== 0) {
      throw new Error((runRes.stderr || "gedit 실행 실패").trim());
    }
    return { opened: true, path: relTarget };
  }

  async openInGedit(path, workspacePath = "") {
    return this._runInWorkspace(workspacePath, async (wp) => {
      const params = wp ? { path, workspace_path: wp } : { path };
      try {
        return await this.call("tool.open_gedit", params);
      } catch (err) {
        // Graceful fallback for older v1.2.0 agent binaries without tool.open_gedit
        if (err && /알 수 없는 메서드:\s*tool\.open_gedit/i.test(String(err.message || ""))) {
          const safeQuoted = "'" + String(path).replace(/'/g, "'\\''") + "'";
          const cmd =
            `command -v gedit >/dev/null 2>&1 || { echo "gedit 명령어를 찾을 수 없습니다." >&2; exit 127; }; ` +
            `[ -n "$DISPLAY" ] || [ -n "$WAYLAND_DISPLAY" ] || { echo "DISPLAY가 설정되지 않았습니다." >&2; exit 1; }; ` +
            `nohup gedit -- ${safeQuoted} >/dev/null 2>&1 </dev/null &`;
          const runParams = wp ? { command: cmd, timeout_sec: 10, workspace_path: wp } : { command: cmd, timeout_sec: 10 };
          const res = await this.call("tool.run_cmd", runParams);
          if (res && res.exit_code !== 0) {
            throw new Error((res.stderr || "gedit 실행 실패").trim());
          }
          return { opened: true, path };
        }
        throw err;
      }
    });
  }

  async openLocalSkillInGedit(slug, relPath = "") {
    if (!this.connected) {
      throw new Error("로컬 에이전트가 연결되어 있어야 gedit으로 열 수 있습니다.");
    }
    const cleanSlug = String(slug || "").trim();
    if (!cleanSlug) {
      throw new Error("스킬 슬러그가 비어 있습니다.");
    }
    const res = await this.readLocalSkill(cleanSlug);
    const hasFiles = Array.isArray(res?.files) && res.files.length > 0;
    const cfgPath = String(this.userConfig?.path || "").trim();
    const baseSkillsDir = cfgPath
      ? cfgPath.replace(/\\/g, "/").replace(/\/[^/]+$/, "") + "/skills"
      : "";

    if (res?.skill_dir || hasFiles) {
      const skillDir = String(res?.skill_dir || (baseSkillsDir ? `${baseSkillsDir}/${cleanSlug}` : "")).trim();
      if (skillDir) {
        const cleanRel = String(relPath || "").trim();
        if (cleanRel) {
          return this.openInGedit(cleanRel, skillDir);
        }
        try {
          return await this.openInGedit("SKILL.md", skillDir);
        } catch (err) {
          return await this.openInGedit("skill.md", skillDir);
        }
      }
    }

    if (baseSkillsDir) {
      return this.openInGedit(`${cleanSlug}.md`, baseSkillsDir);
    }

    // Legacy fallback if userConfig.path is unavailable
    const relTarget = relPath
      ? `${cleanSlug}/${String(relPath).replace(/^\/+/, "")}`
      : hasFiles
        ? `${cleanSlug}/SKILL.md`
        : `${cleanSlug}.md`;
    const safeRel = "'" + relTarget.replace(/'/g, "'\\''") + "'";
    const cmd =
      `command -v gedit >/dev/null 2>&1 || { echo "gedit 명령어를 찾을 수 없습니다." >&2; exit 127; }; ` +
      `[ -n "$DISPLAY" ] || [ -n "$WAYLAND_DISPLAY" ] || { echo "DISPLAY가 설정되지 않았습니다." >&2; exit 1; }; ` +
      `_target="$HOME/.agent-harness/skills/"${safeRel}; ` +
      `[ -f "$_target" ] || { echo "로컬 스킬 파일을 찾을 수 없습니다: $_target" >&2; exit 1; }; ` +
      `nohup gedit -- "$_target" >/dev/null 2>&1 </dev/null &`;
    const runRes = await this.runUIProbe({ command: cmd, timeout_sec: 10 });
    if (runRes && runRes.exit_code !== 0) {
      throw new Error((runRes.stderr || "gedit 실행 실패").trim());
    }
    return { opened: true, path: relTarget };
  }

  static imageMimeForPath(rawPath) {
    const clean = String(rawPath || "").trim().split(/[?#]/)[0].toLowerCase();
    if (clean.endsWith(".png")) return "image/png";
    if (clean.endsWith(".jpg") || clean.endsWith(".jpeg")) return "image/jpeg";
    if (clean.endsWith(".gif")) return "image/gif";
    if (clean.endsWith(".webp")) return "image/webp";
    if (clean.endsWith(".svg")) return "image/svg+xml";
    return "";
  }

  normalizeWorkspaceImagePath(rawPath, workspacePath = "") {
    let p = String(rawPath || "").trim().replace(/^['"`]|['"`]$/g, "");
    p = p.replace(/^file:\/\//i, "").split(/[?#]/)[0].trim();
    if (!p || /[\x00-\x1f]/.test(p)) {
      throw new Error("유효하지 않은 이미지 경로입니다.");
    }
    const mime = HarnessRelay.imageMimeForPath(p);
    if (!mime) {
      throw new Error("지원하지 않는 이미지 형식입니다 (.png, .jpg, .gif, .webp, .svg 지원).");
    }
    p = p.replace(/\\/g, "/");
    if (p.startsWith("/")) {
      const ws = String(workspacePath || this.workspacePath || "").replace(/\\/g, "/").replace(/\/+$/, "");
      if (ws && p.startsWith(`${ws}/`)) {
        p = p.slice(ws.length + 1);
      } else {
        throw new Error("Workspace 외부 이미지 경로는 보안상 표시할 수 없습니다.");
      }
    }
    p = p.replace(/^\.\//, "");
    if (!p || p.startsWith("/") || /(^|\/)\.\.(\/|$)/.test(p)) {
      throw new Error("허용되지 않는 상대 경로입니다.");
    }
    return { relPath: p, mime };
  }

  async readWorkspaceImage(rawPath, opts = {}) {
    if (!this.connected) {
      throw new Error("로컬 에이전트가 연결되어 있지 않습니다.");
    }
    const isObj = opts && typeof opts === "object";
    const forceRefresh = Boolean(isObj && opts.forceRefresh);
    const targetWs =
      this._normalizeWorkspacePath(opts) || this._normalizeWorkspacePath(this.workspacePath);
    const { relPath, mime } = this.normalizeWorkspaceImagePath(rawPath, targetWs);
    const cacheKey = `${targetWs}::${relPath}`;
    if (!forceRefresh && this._imageCache.has(cacheKey)) {
      return this._imageCache.get(cacheKey);
    }

    let result;
    if (mime === "image/svg+xml") {
      const res = await this.readFile(relPath, { full: true, workspacePath: targetWs });
      const rawSvg = String(res?.content || "");
      if (!rawSvg.trim()) throw new Error("SVG 파일이 비어 있습니다.");
      const safeSvg = rawSvg.replace(/<script[\s\S]*?<\/script>/gi, "");
      const svgBytes = new TextEncoder().encode(safeSvg);
      let bin = "";
      for (let i = 0; i < svgBytes.length; i++) bin += String.fromCharCode(svgBytes[i]);
      result = {
        dataUrl: `data:image/svg+xml;base64,${btoa(bin)}`,
        size: Number(res?.size) || rawSvg.length,
        mime,
        path: relPath,
      };
    } else {
      result = await this._runInWorkspace(targetWs, async (wp) => {
        const CHUNK = 180000; // Multiple of 3 -> zero mid-stream base64 padding
        const MAX_BYTES = 5 * 1024 * 1024;
        const safeQuoted = `'${relPath.replace(/'/g, "'\\''")}'`;
        const cmd0 =
          `P=${safeQuoted}; [ -f "$P" ] || exit 44; ` +
          `RP=$(readlink -f -- "$P" 2>/dev/null || true); WD=$(pwd -P); ` +
          `if [ -n "$RP" ]; then case "$RP" in "$WD"/*) ;; *) exit 43;; esac; fi; ` +
          `S=$(stat -c %s -- "$P" 2>/dev/null || wc -c < "$P" | tr -d ' '); ` +
          `[ "$S" -gt 0 ] || exit 46; [ "$S" -le ${MAX_BYTES} ] || exit 45; ` +
          `printf '__IMG_START__%s:' "$S"; ` +
          `tail -c +1 -- "$P" | head -c ${CHUNK} | base64 | tr -d '\\r\\n'; ` +
          `printf '__IMG_END__\\n'`;
        const r0 = await this.call("tool.run_cmd", wp ? { command: cmd0, timeout_sec: 15, workspace_path: wp } : { command: cmd0, timeout_sec: 15 });
        if (r0?.exit_code === 44) throw new Error("이미지 파일을 찾을 수 없습니다.");
        if (r0?.exit_code === 43) throw new Error("Workspace 외부 심볼릭 링크는 보안상 차단되었습니다.");
        if (r0?.exit_code === 45) throw new Error("이미지 크기가 5MB를 초과합니다.");
        if (r0?.exit_code === 46) throw new Error("이미지 파일이 비어 있습니다.");
        if (r0?.exit_code !== 0) {
          throw new Error((r0?.stderr || `이미지 읽기 실패 (exit ${r0?.exit_code})`).trim());
        }
        const m0 = String(r0?.stdout || "").match(/__IMG_START__(\d+):([A-Za-z0-9+/=]*)__IMG_END__/);
        if (!m0) throw new Error("이미지 인코딩 결과를 해석하지 못했습니다.");
        const totalSize = Number(m0[1]) || 0;
        const b64Parts = [m0[2]];

        for (let offset = CHUNK; offset < totalSize; offset += CHUNK) {
          const cmdN =
            `P=${safeQuoted}; printf '__IMG_START__'; ` +
            `tail -c +${offset + 1} -- "$P" | head -c ${CHUNK} | base64 | tr -d '\\r\\n'; ` +
            `printf '__IMG_END__\\n'`;
          const rN = await this.call("tool.run_cmd", wp ? { command: cmdN, timeout_sec: 15, workspace_path: wp } : { command: cmdN, timeout_sec: 15 });
          if (rN?.exit_code !== 0) throw new Error("이미지 청크 읽기에 실패했습니다.");
          const mN = String(rN?.stdout || "").match(/__IMG_START__([A-Za-z0-9+/=]*)__IMG_END__/);
          if (!mN) throw new Error("이미지 청크 데이터를 해석하지 못했습니다.");
          b64Parts.push(mN[1]);
        }

        return {
          dataUrl: `data:${mime};base64,${b64Parts.join("")}`,
          size: totalSize,
          mime,
          path: relPath,
        };
      });
    }

    if (this._imageCache.size >= 30) {
      const oldestKey = this._imageCache.keys().next().value;
      if (oldestKey !== undefined) this._imageCache.delete(oldestKey);
    }
    this._imageCache.set(cacheKey, result);
    return result;
  }

  async getUserConfig() {
    const res = await this.call("config.get", {});
    this.userConfig = res || this.userConfig;
    return this.userConfig;
  }

  async saveUserConfig(cfg) {
    const res = await this.call("config.save", cfg);
    this.userConfig = res || this.userConfig;
    return this.userConfig;
  }

  supportsLocalSessionStorage() {
    if (!this.connected) return false;
    return HarnessRelay.compareSemver(this.version || "0.0.0", "1.6.4") >= 0;
  }

  static isDiskFullErrorMessage(msg) {
    const s = String(msg || "").toLowerCase();
    return (
      s.includes("[disk_full]") ||
      s.includes("no space left") ||
      s.includes("disk quota exceeded") ||
      s.includes("quota exceeded") ||
      s.includes("용량이 부족") ||
      s.includes("용량 또는 계정 quota")
    );
  }

  async loadSessionState(dir = "") {
    if (!this.connected) return { unsupported: true, exists: false };
    try {
      const params = dir ? { dir: String(dir).trim() } : {};
      return await this.call("session.load_state", params);
    } catch (err) {
      if (err && /알 수 없는 메서드:\s*session\.load_state/i.test(String(err.message || ""))) {
        return { unsupported: true, exists: false };
      }
      throw err;
    }
  }

  async saveSessionState(data, dir = "") {
    if (!this.connected) return { unsupported: true, saved: false };
    try {
      const params = dir ? { data, dir: String(dir).trim() } : { data };
      return await this.call("session.save_state", params);
    } catch (err) {
      if (err && /알 수 없는 메서드:\s*session\.save_state/i.test(String(err.message || ""))) {
        return { unsupported: true, saved: false };
      }
      throw err;
    }
  }

  async getStorageDiskSpace(dir = "") {
    if (!this.connected) return { unsupported: true };
    try {
      const params = dir ? { dir: String(dir).trim() } : {};
      return await this.call("storage.disk_space", params);
    } catch (err) {
      if (err && /알 수 없는 메서드:\s*storage\.disk_space/i.test(String(err.message || ""))) {
        return { unsupported: true };
      }
      throw err;
    }
  }

  async getPersonalAgentsMd() {
    if (!this.connected) return { unsupported: true, exists: false, content: "" };
    try {
      const res = await this.call("agents_md.get", {});
      this.personalAgentsMd = typeof res?.content === "string" ? res.content : "";
      if (res?.path) this.personalAgentsMdPath = res.path;
      return res;
    } catch (err) {
      if (err && /알 수 없는 메서드:\s*agents_md\.get/i.test(String(err.message || ""))) {
        return { unsupported: true, exists: false, content: "" };
      }
      throw err;
    }
  }

  async savePersonalAgentsMd(content = "") {
    if (!this.connected) {
      throw new Error("로컬 에이전트가 연결되어 있어야 개인 AGENTS.md를 저장할 수 있습니다.");
    }
    try {
      const res = await this.call("agents_md.save", { content: String(content || "") });
      this.personalAgentsMd = typeof res?.content === "string" ? res.content : "";
      if (res?.path) this.personalAgentsMdPath = res.path;
      return res;
    } catch (err) {
      if (err && /알 수 없는 메서드:\s*agents_md\.save/i.test(String(err.message || ""))) {
        throw new Error("개인 AGENTS.md 저장은 로컬 에이전트 v1.6.5 이상이 필요합니다. 페이지를 새로고침해 자동 업데이트해 주세요.");
      }
      throw err;
    }
  }

  async refreshLocalSkills() {
    const res = await this.call("skill.list_meta", {});
    this.localSkills = res.skills || [];
    this._notify();
    return this.localSkills;
  }

  async readLocalSkill(slug, path = "") {
    return this.call("skill.read", path ? { slug, path } : { slug });
  }

  async saveLocalSkill(slug, contentMd, files = []) {
    const params = { slug, content_md: contentMd };
    if (Array.isArray(files) && files.length > 0) {
      params.files = files;
    }
    const res = await this.call("skill.save", params);
    await this.refreshLocalSkills();
    return res;
  }

  async deleteLocalSkill(slug) {
    const res = await this.call("skill.delete", { slug });
    await this.refreshLocalSkills();
    return res;
  }

  async configureMCP(servers = []) {
    if (!this.connected) return { servers: [], tools: [] };
    try {
      const res = await this.call("mcp.configure", { servers });
      this.mcpServers = Array.isArray(res?.servers) ? res.servers : [];
      this.mcpTools = Array.isArray(res?.tools) ? res.tools : [];
      this._notify();
      return { servers: this.mcpServers, tools: this.mcpTools };
    } catch (err) {
      // Older agent binary without MCP bridge
      this.mcpServers = [];
      this.mcpTools = [];
      return { servers: [], tools: [], error: err.message };
    }
  }

  async callMCPTool(name, args = {}, server = "", cancelBucket = null) {
    const params = { name, arguments: args || {} };
    if (server) params.server = server;
    return this.call("mcp.call_tool", params, true, cancelBucket);
  }

  async pollHspiceJobs(jobIds = []) {
    return this.call("hspice.jobs_poll", { job_ids: jobIds });
  }

  async trackHspiceJob(jobId, action = "add") {
    return this.call("hspice.jobs_track", { job_id: jobId, action });
  }

  static sanitizeSchedulerJobId(raw) {
    const s = String(raw || "").trim();
    if (!s || !/^[A-Za-z0-9._\[\]-]{1,40}$/.test(s)) return "";
    return s;
  }

  static extractSubmittedJobIds(command = "", stdout = "", stderr = "") {
    const combined = `${stdout || ""}\n${stderr || ""}`;
    const cmdText = String(command || "");
    const looksLikeSubmitCmd = /\b(?:bsub|jsub|qsub|sbatch|spicex|hspice)\b/i.test(cmdText);
    const found = [];
    const seen = new Set();
    const push = (id) => {
      const clean = HarnessRelay.sanitizeSchedulerJobId(id);
      if (!clean || seen.has(clean)) return;
      seen.add(clean);
      found.push(clean);
    };

    const strictPatterns = [
      /Job\s*<([0-9]{3,}(?:\[[0-9,-]+\])?)>\s+is\s+submitted/gi,
      /Submitted\s+(?:batch\s+)?job\s+([0-9]{3,})/gi,
      /\bjob\s+#?([0-9]{4,})\s+(?:is\s+)?submitted\b/gi,
    ];
    for (const rx of strictPatterns) {
      let m;
      while ((m = rx.exec(combined)) !== null) {
        push(m[1]);
      }
    }

    if (looksLikeSubmitCmd) {
      const loosePatterns = [
        /Job\s*<([0-9]{3,}(?:\[[0-9,-]+\])?)>/gi,
        /\bjob[_ ]?id\s*[:=]\s*<?([0-9]{3,}(?:\[[0-9,-]+\])?)>?/gi,
      ];
      for (const rx of loosePatterns) {
        let m;
        while ((m = rx.exec(combined)) !== null) {
          push(m[1]);
        }
      }
    }

    // Also inspect JSON payloads (e.g. MCP submit_managed_hspice_job results)
    try {
      const parsed = JSON.parse(stdout || "");
      if (parsed && typeof parsed === "object") {
        if (parsed.scheduler_job_id) push(parsed.scheduler_job_id);
        if (parsed.lsf_job_id) push(parsed.lsf_job_id);
      }
    } catch (_) {}

    return found;
  }

  static matchesJobFilter(job, filters = []) {
    const list = Array.isArray(filters) ? filters.map((f) => String(f || "").trim()).filter(Boolean) : [];
    if (!list.length) return true;
    const queue = String(job?.queue || "").toLowerCase();
    const name = String(job?.name || "").toLowerCase();
    const cmd = String(job?.command || "").toLowerCase();
    const rawLine = String(job?.raw_line || "").toLowerCase();
    const hay = `${queue} ${name} ${cmd} ${rawLine}`.trim();
    if (!hay) return false;

    return list.some((pat) => {
      const low = pat.toLowerCase();
      if (low.includes("*")) {
        const rxStr = low.replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*");
        const rx = new RegExp(`(?:^|[\\s/._:-])${rxStr}(?:$|[\\s/._:-])`, "i");
        return rx.test(queue) || rx.test(name) || rx.test(rawLine) || rx.test(cmd);
      }
      if (queue && queue === low) return true;
      const escaped = low.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const tokenRe = new RegExp(`(?:^|[\\s/<(\\[,:;=])${escaped}(?:$|[\\s/>)\\],:;=._-])`, "i");
      return tokenRe.test(hay) || name.includes(low) || queue.includes(low);
    });
  }

  static parseSchedulerOutput(stdout = "") {
    const lines = String(stdout || "").split(/\r?\n/);
    let hasBjobs = false;
    let hasJjobs = false;
    let section = "";
    const byId = new Map();

    const STATUS_RE = /^(RUN|PEND|DONE|EXIT|PSUSP|USUSP|SSUSP|WAIT|ZOMBI|UNKWN|PROV|RUNNING|PENDING|COMPLETED|FAILED|QUEUED|CANCELLED|FINISHED|HOLD)$/i;
    const JOBID_RE = /^[0-9]{2,}(?:\[[0-9,-]+\])?$/;
    const MONTH_RE = /^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)$/i;

    let colMap = null;

    const resetCols = (scheduler) => {
      colMap = {
        scheduler,
        jobId: 0,
        user: 1,
        stat: 2,
        queue: 3,
        execHost: 5,
        name: 6,
      };
    };

    const parseHeader = (tokens, scheduler) => {
      const upper = tokens.map((t) => t.toUpperCase());
      const idIdx = upper.findIndex((t) => t === "JOBID" || t === "JOB_ID" || t === "ID");
      const stIdx = upper.findIndex((t) => t === "STAT" || t === "STATUS" || t === "STATE");
      if (idIdx < 0 || stIdx < 0) return false;
      colMap = {
        scheduler,
        jobId: idIdx,
        user: upper.findIndex((t) => t === "USER" || t === "OWNER"),
        stat: stIdx,
        queue: upper.findIndex((t) => t === "QUEUE" || t === "Q" || t === "PARTITION"),
        execHost: upper.findIndex((t) => t === "EXEC_HOST" || t === "HOST" || t === "NODE"),
        name: upper.findIndex((t) => t === "JOB_NAME" || t === "NAME" || t === "CMD" || t === "COMMAND"),
      };
      return true;
    };

    const upsertJob = (entry) => {
      const prev = byId.get(entry.job_id);
      if (!prev) {
        byId.set(entry.job_id, entry);
        return;
      }
      byId.set(entry.job_id, {
        ...prev,
        ...entry,
        queue: entry.queue || prev.queue || "",
        exec_host: (entry.exec_host && entry.exec_host !== "-" ? entry.exec_host : prev.exec_host) || "",
        name: entry.name || prev.name || "",
        submit_time: entry.submit_time || prev.submit_time || "",
        submit_time_raw: entry.submit_time_raw || prev.submit_time_raw || "",
      });
    };

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) continue;
      if (line.startsWith("__META__")) {
        hasBjobs = /\bbjobs=1\b/.test(line);
        hasJjobs = /\bjjobs=1\b/.test(line);
        continue;
      }
      if (line === "__BJOBS_ACTIVE__" || line === "__BJOBS_TRACKED__") {
        section = "bjobs";
        resetCols("bjobs");
        continue;
      }
      if (line === "__JJOBS_ACTIVE__" || line === "__JJOBS_TRACKED__") {
        section = "jjobs";
        resetCols("jjobs");
        continue;
      }
      if (!section) continue;
      if (/^(no unfinished job|no job found|job <.*> is not found|---+)/i.test(line)) continue;

      const tokens = line.split(/\s+/);
      if (tokens.length < 2) continue;
      if (parseHeader(tokens, section)) continue;

      const idCol = colMap && colMap.jobId >= 0 ? colMap.jobId : 0;
      const rawId = tokens[idCol];
      if (!rawId || !JOBID_RE.test(rawId)) continue;

      let status = colMap && colMap.stat >= 0 && tokens[colMap.stat] ? tokens[colMap.stat] : "";
      if (!STATUS_RE.test(status)) {
        const foundSt = tokens.find((t) => STATUS_RE.test(t));
        status = foundSt || status || "UNKNOWN";
      }
      const queue = colMap && colMap.queue >= 0 && tokens[colMap.queue] ? tokens[colMap.queue] : "";
      const execHost = colMap && colMap.execHost >= 0 && tokens[colMap.execHost] ? tokens[colMap.execHost] : "";

      let name = "";
      let submitTime = "";
      let submitTimeRaw = "";
      const extractHHMM = (tok) => {
        const m = String(tok || "").match(/^(\d{1,2}):(\d{2})(?::\d{2})?$/);
        if (!m) return "";
        return `${m[1].padStart(2, "0")}:${m[2]}`;
      };
      if (colMap && colMap.name >= 0 && colMap.name < tokens.length) {
        let endIdx = tokens.length;
        // Strip & capture trailing LSF SUBMIT_TIME (e.g., "Dec 7 13:50", "2026-12-07 13:50:00", "12/07 13:50")
        if (endIdx >= colMap.name + 3 && MONTH_RE.test(tokens[endIdx - 3]) && /^\d{1,2}$/.test(tokens[endIdx - 2]) && /^\d{1,2}:\d{2}/.test(tokens[endIdx - 1])) {
          submitTime = extractHHMM(tokens[endIdx - 1]);
          submitTimeRaw = tokens.slice(endIdx - 3, endIdx).join(" ");
          endIdx -= 3;
        } else if (endIdx >= colMap.name + 2 && /^(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2})$/.test(tokens[endIdx - 2]) && /^\d{1,2}:\d{2}/.test(tokens[endIdx - 1])) {
          submitTime = extractHHMM(tokens[endIdx - 1]);
          submitTimeRaw = tokens.slice(endIdx - 2, endIdx).join(" ");
          endIdx -= 2;
        } else if (endIdx >= colMap.name + 1 && /^\d{1,2}:\d{2}(?::\d{2})?$/.test(tokens[endIdx - 1])) {
          submitTime = extractHHMM(tokens[endIdx - 1]);
          submitTimeRaw = tokens[endIdx - 1];
          endIdx -= 1;
        }
        name = tokens.slice(colMap.name, endIdx).join(" ").trim();
      }
      if (!submitTime) {
        // Fallback: find trailing HH:MM anywhere near end of line (e.g., jjobs custom column order)
        for (let ti = tokens.length - 1; ti >= Math.max(0, tokens.length - 4); ti--) {
          const hhmm = extractHHMM(tokens[ti]);
          if (hhmm) {
            submitTime = hhmm;
            submitTimeRaw = tokens[ti];
            break;
          }
        }
      }

      upsertJob({
        job_id: rawId,
        status: status.toUpperCase(),
        scheduler: section,
        scheduler_status: status.toUpperCase(),
        queue: queue === "-" ? "" : queue,
        exec_host: execHost === "-" ? "" : execHost,
        name,
        submit_time: submitTime,
        submit_time_raw: submitTimeRaw,
        raw_line: line,
        source: "scheduler",
      });
    }

    const schedulers = [];
    if (hasBjobs) schedulers.push("bjobs");
    if (hasJjobs) schedulers.push("jjobs");
    return {
      available: schedulers.length > 0,
      schedulers,
      jobs: Array.from(byId.values()),
    };
  }

  setLocalEnvScript(path) {
    this.localEnvScript = HarnessRelay.sanitizeEnvScriptPath(path);
  }

  // Python venv applied to LLM run_cmd calls (personal path, else server default; "" = login-shell python).
  setPythonVenv(path) {
    this.pythonVenv = HarnessRelay.sanitizeEnvScriptPath(String(path || "").trim().replace(/\/+$/, ""));
  }

  // Shell-quote a sanitized path (no quotes/spaces possible), expanding a leading "~" to $HOME.
  static shellQuotePath(p) {
    if (p === "~") return '"$HOME"';
    if (p.startsWith("~/")) return `"$HOME"'${p.slice(1)}'`;
    return `'${p}'`;
  }

  // Activates the venv (VIRTUAL_ENV + its bin first in PATH) only if it exists; silently skipped otherwise.
  static buildPythonVenvPrefix(venvPath) {
    const p = HarnessRelay.sanitizeEnvScriptPath(venvPath);
    if (!p) return "";
    const q = HarnessRelay.shellQuotePath(p);
    return `_wh_venv=${q}; if [ -d "$_wh_venv/bin" ]; then export VIRTUAL_ENV="$_wh_venv"; export PATH="$_wh_venv/bin:$PATH"; unset PYTHONHOME; fi; unset _wh_venv\n`;
  }

  static sanitizeEnvScriptPath(raw) {
    const s = String(raw || "").trim();
    if (!s || s.length > 512) return "";
    if (!/^[A-Za-z0-9_./:@~+-]+$/.test(s)) return "";
    return s;
  }

  static parseCachedSchedulerEnv(stdout = "") {
    const allowedKeys = new Set([
      "BJOBS_DIR",
      "JJOBS_DIR",
      "LSF_ENVDIR",
      "LSF_BINDIR",
      "LSF_LIBDIR",
      "LSF_SERVERDIR",
      "LSF_TOP",
    ]);
    const found = {};
    for (const rawLine of String(stdout || "").split(/\r?\n/)) {
      if (!rawLine.startsWith("__LSF_ENV__ ")) continue;
      const body = rawLine.slice("__LSF_ENV__ ".length);
      const eq = body.indexOf("=");
      if (eq <= 0) continue;
      const key = body.slice(0, eq).trim();
      const val = HarnessRelay.sanitizeEnvScriptPath(body.slice(eq + 1));
      if (allowedKeys.has(key) && val) {
        found[key] = val;
      }
    }
    return found;
  }

  _buildCachedSchedulerEnvExports() {
    const c = this._schedulerEnvCache;
    if (!c || !c.env) return "";
    const env = c.env;
    const parts = [];
    const dirs = [];
    if (env.BJOBS_DIR) dirs.push(env.BJOBS_DIR);
    if (env.JJOBS_DIR && !dirs.includes(env.JJOBS_DIR)) dirs.push(env.JJOBS_DIR);
    if (env.LSF_BINDIR && !dirs.includes(env.LSF_BINDIR)) dirs.push(env.LSF_BINDIR);
    if (dirs.length) {
      parts.push(`export PATH='${dirs.join(":")}'":$PATH";`);
    }
    for (const k of ["LSF_ENVDIR", "LSF_BINDIR", "LSF_LIBDIR", "LSF_SERVERDIR", "LSF_TOP"]) {
      if (env[k]) {
        parts.push(`export ${k}='${env[k]}';`);
      }
    }
    return parts.join(" ");
  }

  async pollSchedulerJobs(jobIds = [], { envScript = "" } = {}) {
    const safeIds = [];
    const seen = new Set();
    for (const raw of jobIds || []) {
      const clean = HarnessRelay.sanitizeSchedulerJobId(raw);
      if (clean && !seen.has(clean)) {
        seen.add(clean);
        safeIds.push(clean);
      }
    }
    const safeEnvScript = HarnessRelay.sanitizeEnvScriptPath(envScript);
    const quotedArgs = safeIds.map((id) => `'${id}'`).join(" ");
    const bjobsTracked = quotedArgs ? `echo "__BJOBS_TRACKED__"; bjobs -a -w ${quotedArgs} 2>/dev/null || true;` : "";
    const jjobsTracked = quotedArgs
      ? `echo "__JJOBS_TRACKED__"; for jid in ${quotedArgs}; do jjobs "$jid" 2>/dev/null || true; done;`
      : "";
    const explicitSource = safeEnvScript
      ? `[ -r '${safeEnvScript}' ] && . '${safeEnvScript}' >/dev/null 2>&1 || true;`
      : "";
    const cachedExports = this._buildCachedSchedulerEnvExports();
    const shouldProbeCsh = !this._schedulerEnvCache;

    const lines = [explicitSource, cachedExports];
    lines.push(
      'if ! command -v bjobs >/dev/null 2>&1 && ! command -v jjobs >/dev/null 2>&1; then',
      '  for _wh_f in "$HOME/.agent-harness/env.sh" "${LSF_ENVDIR:+$LSF_ENVDIR/profile.lsf}" /etc/profile.d/*lsf*.sh; do',
      '    [ -n "$_wh_f" ] && [ -r "$_wh_f" ] && . "$_wh_f" >/dev/null 2>&1 || true;',
      '  done;',
      'fi;'
    );
    if (shouldProbeCsh) {
      // Probe user's csh/tcsh LSF environment AT MOST ONCE per connection, then cache it in JS
      lines.push(
        'if ! command -v bjobs >/dev/null 2>&1 && ! command -v jjobs >/dev/null 2>&1; then',
        '  _wh_csh=$(command -v tcsh 2>/dev/null || command -v csh 2>/dev/null || true);',
        '  if [ -n "$_wh_csh" ]; then',
        '    while IFS="=" read -r _k _v; do',
        '      case "$_k" in',
        '        PATH) [ -n "$_v" ] && export PATH="$_v:$PATH" ;;',
        '        LSF_ENVDIR|LSF_BINDIR|LSF_LIBDIR|LSF_SERVERDIR|LSF_TOP) [ -n "$_v" ] && export "$_k=$_v" ;;',
        '      esac;',
        '    done < <("$_wh_csh" -c "env" 2>/dev/null || true);',
        '  fi;',
        'fi;'
      );
    }
    lines.push(
      'HAS_B=$(command -v bjobs 2>/dev/null || true);',
      'HAS_J=$(command -v jjobs 2>/dev/null || true);'
    );
    if (shouldProbeCsh) {
      lines.push(
        '[ -n "$HAS_B" ] && echo "__LSF_ENV__ BJOBS_DIR=$(dirname "$HAS_B")";',
        '[ -n "$HAS_J" ] && echo "__LSF_ENV__ JJOBS_DIR=$(dirname "$HAS_J")";',
        'for _ek in LSF_ENVDIR LSF_BINDIR LSF_LIBDIR LSF_SERVERDIR LSF_TOP; do',
        '  eval "_ev=\\${$_ek:-}";',
        '  [ -n "$_ev" ] && echo "__LSF_ENV__ ${_ek}=${_ev}";',
        'done;'
      );
    }
    lines.push(
      'echo "__META__ bjobs=${HAS_B:+1} jjobs=${HAS_J:+1}";',
      `if [ -n "$HAS_B" ]; then echo "__BJOBS_ACTIVE__"; bjobs -w 2>/dev/null || true; ${bjobsTracked} fi;`,
      `if [ -n "$HAS_J" ]; then echo "__JJOBS_ACTIVE__"; jjobs 2>/dev/null || true; ${jjobsTracked} fi`
    );

    const cmd = lines.filter(Boolean).join("\n");
    const res = await this.runUIProbe({ command: cmd, timeout_sec: 12 });
    const stdout = res?.stdout || "";
    if (shouldProbeCsh) {
      this._schedulerEnvCache = {
        probed: true,
        env: HarnessRelay.parseCachedSchedulerEnv(stdout),
      };
    }
    return HarnessRelay.parseSchedulerOutput(stdout);
  }

  // Only fixed UI operations (scheduler status, editor launch, venv validation).
  // Model calls must go through reviewLocalTool and the approval card.
  async runUIProbe(params) {
    const [major, minor] = String(this.version || "").replace(/^v/i, "").split(".").map(Number);
    if (major > 1 || (major === 1 && minor >= 8)) {
      const d = await this.call("tool.review", { ...params, method: "tool.run_cmd" });
      if (d.level === "deny") throw new Error(d.reason);
      params = { ...params, approval_ticket: d.ticket };
    }
    return this.call("tool.run_cmd", params, false);
  }

  async reviewLocalTool(name, args, workspacePath) {
    const guarded = ["read_file", "grep_file", "write_file", "list_dir", "view_image", "run_cmd"];
    if (!guarded.includes(name)) {
      if (name === "load_skill") return { level: "safe" };
      return { level: "ask", reason: "외부 도구 또는 스킬 변경은 실행 범위를 확인하세요." };
    }
    const method = "tool." + name;
    const baseArgs = { ...args, workspace_path: workspacePath || this.workspacePath };
    delete baseArgs.approval_ticket;
    delete baseArgs.method;
    if (!baseArgs.workspace_path) throw new Error("작업 폴더가 설정되지 않았습니다.");
    if (name === "view_image") {
      baseArgs.max_dim = this.imageLimits?.max_dim || 1024;
      baseArgs.max_kb = this.imageLimits?.max_kb || 200;
    }
    const check = async () => {
      const result = await this.call("tool.review", { ...baseArgs, method });
      if (!["safe", "ask", "deny"].includes(result?.level) || (result.level === "ask" && !result.ticket)) {
        throw new Error("하네스 안전 검사 실패");
      }
      return result;
    };
    let decision = await check();
    if (name === "run_cmd" && decision.level === "ask" && !/^\s*rm\s/.test(baseArgs.command) && (this.localEnvScript || this.pythonVenv)) {
      if (this.localEnvScript && typeof baseArgs.command === "string" && baseArgs.command.trim()) {
        const envPrefix = `if [ -z "\${_WEBH_ENV_LOADED:-}" ] && [ -r '${this.localEnvScript}' ]; then . '${this.localEnvScript}' >/dev/null 2>&1 || true; export _WEBH_ENV_LOADED=1; fi\n`;
        baseArgs.command = envPrefix + baseArgs.command;
      }
      // Python venv (personal path, else server default) — inserted after the env-script line so its bin wins in PATH
      if (this.pythonVenv && typeof baseArgs.command === "string" && baseArgs.command.trim()) {
        const venvPrefix = HarnessRelay.buildPythonVenvPrefix(this.pythonVenv);
        const envLineEnd = this.localEnvScript ? baseArgs.command.indexOf("\n") + 1 : 0;
        baseArgs.command = baseArgs.command.slice(0, envLineEnd) + venvPrefix + baseArgs.command.slice(envLineEnd);
      }
      decision = await check();
    }
    return { ...decision, method, params: baseArgs };
  }

  async executeLocalTool(name, args, { review, cancelBucket = null } = {}) {
    if (review?.method) {
      const params = { ...review.params };
      if (review.ticket) params.approval_ticket = review.ticket;
      return this.call(review.method, params, name === "run_cmd", cancelBucket);
    }
    switch (name) {
      case "load_skill":
        return this.call("skill.read", args.path ? { slug: args.slug, path: args.path } : { slug: args.slug });
      case "save_local_skill": {
        const rawSlug = String(args.slug || args.title || "custom-skill").trim().toLowerCase();
        const safeSlug = rawSlug.replace(/[^a-z0-9가-힣._-]+/g, "-").replace(/\.{2,}/g, ".").replace(/-{2,}/g, "-").replace(/^[-.]+|[-.]+$/g, "") || "custom-skill";
        const contentMd = String(args.content_md || "").trim();
        if (!contentMd) throw new Error("저장할 SKILL.md 본문이 비어 있습니다.");
        // Companion files from the LLM come as plain text {path, content}; the agent expects base64
        const files = (Array.isArray(args.files) ? args.files : [])
          .filter((f) => f && typeof f.path === "string" && f.path.trim())
          .map((f) => ({
            path: f.path.trim(),
            content_b64: typeof f.content_b64 === "string" && f.content_b64
              ? f.content_b64
              : (() => {
                  const bytes = new TextEncoder().encode(String(f.content ?? ""));
                  let bin = "";
                  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
                  return btoa(bin);
                })(),
          }));
        const res = await this.saveLocalSkill(safeSlug, contentMd, files);
        return { saved: true, slug: safeSlug, path: res?.path || `~/.agent-harness/skills/${safeSlug}.md` };
      }
      case "install_hub_skill":
        return this.saveLocalSkill(args.slug, args.content_md, args.files || []);
      default: {
        const isMCP =
          String(name || "").startsWith("mcp__") ||
          this.mcpTools.some((t) => t.name === name);
        if (isMCP) {
          return this.callMCPTool(name, args, "", cancelBucket);
        }
        throw new Error(`지원하지 않는 로컬 툴: ${name}`);
      }
    }
  }
}

window.HarnessRelay = HarnessRelay;
