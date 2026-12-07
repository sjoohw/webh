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
    this.hostname = "";
    this.version = "";
    this.workspacePath = "";
    this.requestedWorkspacePath = "";
    this.workspaceWarning = "";
    this.userConfig = { knox_id: "", default_workspace: "", path: "" };
    this.localSkills = [];
    this.mcpTools = [];
    this.mcpServers = [];
    this.pending = new Map();
    this.reqSeq = 1;
    this.activeRunReqId = null;
    this.onStatusChange = null;

    this._lastPort = null;
    this._lastToken = "";
    this._lastScheme = "";
    this._lastServerUrl = "";
    this._heartbeatTimer = null;
    this._schemeFallbackTimer = null;
    this._reconnecting = false;
    this._wsOpening = false;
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
          this.hostname = ready.hostname || "";
          this.version = ready.version || "";
          this.workspacePath = ready.workspace_path || workspacePath;
          this.requestedWorkspacePath = workspacePath || this.workspacePath;
          this.workspaceWarning = ready.workspace_warning || "";
          this.userConfig = ready.user_config || { knox_id: "", default_workspace: "", path: "" };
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
            const { resolve: res, reject: rej } = this.pending.get(msg.id);
            this.pending.delete(msg.id);
            if (this.activeRunReqId === msg.id) this.activeRunReqId = null;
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
        this.activeRunReqId = null;
        for (const [, p] of this.pending) p.reject(new Error("로컬 에이전트 연결이 종료되었습니다."));
        this.pending.clear();
        if (wasConnected) {
          this._notify();
          this._autoReconnect();
        }
      };
    });
  }

  call(method, params = {}, trackAsRun = false) {
    return new Promise((resolve, reject) => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
        reject(new Error("로컬 에이전트가 연결되어 있지 않습니다."));
        return;
      }
      const id = String(this.reqSeq++);
      if (trackAsRun) this.activeRunReqId = id;
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async cancelRunningTool() {
    if (!this.connected) return { cancelled: 0 };
    const targetId = this.activeRunReqId || "";
    try {
      return await this.call("tool.cancel", targetId ? { id: targetId } : {});
    } catch (_) {
      return { cancelled: 0 };
    }
  }

  async setWorkspace(path) {
    const res = await this.call("session.set_workspace", { workspace_path: path });
    this.requestedWorkspacePath = path;
    this.workspacePath = res.workspace_path || path;
    this.workspaceWarning = "";
    this._notify();
    return res;
  }

  async validateWorkspace(path, { apply = false } = {}) {
    const target = String(path || "").trim();
    if (!target) {
      throw new Error("Path를 입력해 주세요.");
    }
    const prevRequested = this.requestedWorkspacePath || this.workspacePath || "";
    const res = await this.call("session.set_workspace", { workspace_path: target });
    try {
      await this.call("tool.list_dir", { path: "" });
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

  async listDir(path = "") {
    return this.call("tool.list_dir", { path });
  }

  async readFile(path, opts = {}) {
    const params = { path };
    if (opts && opts.full) params.full = true;
    if (opts && opts.start_line) params.start_line = Number(opts.start_line);
    if (opts && opts.end_line) params.end_line = Number(opts.end_line);
    if (opts && opts.tail_lines) params.tail_lines = Number(opts.tail_lines);
    return this.call("tool.read_file", params);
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

  async grepFile(args) {
    try {
      return await this.call("tool.grep_file", args);
    } catch (err) {
      if (err && /알 수 없는 메서드:\s*tool\.grep_file/i.test(String(err.message || ""))) {
        const sq = (v) => "'" + String(v || "").replace(/'/g, "'\\''") + "'";
        const ic = args.ignore_case === false ? "" : "-i";
        const ctx = Math.max(0, Math.min(5, Number(args.context_lines ?? 2)));
        const maxM = Math.max(1, Math.min(100, Number(args.max_matches || 40)));
        const cmd = `grep -n -E ${ic} -C ${ctx} -m ${maxM} -- ${sq(args.pattern)} ${sq(args.path)} || true`;
        const res = await this.call("tool.run_cmd", { command: cmd, timeout_sec: 20 });
        return { path: args.path, pattern: args.pattern, output: (res?.stdout || "").slice(0, 32 * 1024) };
      }
      throw err;
    }
  }

  async openInGedit(path) {
    try {
      return await this.call("tool.open_gedit", { path });
    } catch (err) {
      // Graceful fallback for older v1.2.0 agent binaries without tool.open_gedit
      if (err && /알 수 없는 메서드:\s*tool\.open_gedit/i.test(String(err.message || ""))) {
        const safeQuoted = "'" + String(path).replace(/'/g, "'\\''") + "'";
        const cmd =
          `command -v gedit >/dev/null 2>&1 || { echo "gedit 명령어를 찾을 수 없습니다." >&2; exit 127; }; ` +
          `[ -n "$DISPLAY" ] || [ -n "$WAYLAND_DISPLAY" ] || { echo "DISPLAY가 설정되지 않았습니다." >&2; exit 1; }; ` +
          `nohup gedit -- ${safeQuoted} >/dev/null 2>&1 </dev/null &`;
        const res = await this.call("tool.run_cmd", { command: cmd, timeout_sec: 10 });
        if (res && res.exit_code !== 0) {
          throw new Error((res.stderr || "gedit 실행 실패").trim());
        }
        return { opened: true, path };
      }
      throw err;
    }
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

  async callMCPTool(name, args = {}, server = "") {
    const params = { name, arguments: args || {} };
    if (server) params.server = server;
    return this.call("mcp.call_tool", params, true);
  }

  async pollHspiceJobs(jobIds = []) {
    return this.call("hspice.jobs_poll", { job_ids: jobIds });
  }

  async trackHspiceJob(jobId, action = "add") {
    return this.call("hspice.jobs_track", { job_id: jobId, action });
  }

  async executeLocalTool(name, args) {
    switch (name) {
      case "read_file": {
        const res = await this.call("tool.read_file", args);
        return this._guardLegacyReadResult(res, args);
      }
      case "grep_file":
        return this.grepFile(args);
      case "write_file":
        return this.call("tool.write_file", args);
      case "list_dir":
        return this.call("tool.list_dir", args);
      case "run_cmd":
        return this.call("tool.run_cmd", args, true);
      case "load_skill":
        return this.call("skill.read", args.path ? { slug: args.slug, path: args.path } : { slug: args.slug });
      case "install_hub_skill":
        return this.saveLocalSkill(args.slug, args.content_md, args.files || []);
      default: {
        const isMCP =
          String(name || "").startsWith("mcp__") ||
          this.mcpTools.some((t) => t.name === name);
        if (isMCP) {
          return this.callMCPTool(name, args);
        }
        throw new Error(`지원하지 않는 로컬 툴: ${name}`);
      }
    }
  }
}

window.HarnessRelay = HarnessRelay;
