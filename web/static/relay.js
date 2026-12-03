/**
 * Browser <-> Local Thin Agent (ws://127.0.0.1:<port>) JSON-RPC Relay Client.
 * Supports custom URL scheme launch (<scheme>://start?port=...&token=...)
 * with dynamic port allocation, 1 automatic retry on collision, and command cancellation.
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
    this.workspaceWarning = "";
    this.userConfig = { knox_id: "", default_workspace: "", path: "" };
    this.localSkills = [];
    this.pending = new Map();
    this.reqSeq = 1;
    this.activeRunReqId = null;
    this.onStatusChange = null;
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
      });
    }
  }

  triggerScheme(scheme, port, token, serverUrl) {
    const url =
      `${scheme}://start?port=${encodeURIComponent(port)}` +
      `&token=${encodeURIComponent(token)}` +
      `&server=${encodeURIComponent(serverUrl)}`;
    const iframe = document.createElement("iframe");
    iframe.style.display = "none";
    iframe.src = url;
    document.body.appendChild(iframe);
    setTimeout(() => iframe.remove(), 1500);
  }

  async launchAndConnect(scheme, serverUrl, workspacePath = "", maxAttempts = 2) {
    this.connecting = true;
    this._notify();
    try {
      for (let attempt = 1; attempt <= maxAttempts; attempt++) {
        const port = this._randomPort();
        const token = this._randomToken();
        this.triggerScheme(scheme, port, token, serverUrl);

        // Poll ws://127.0.0.1:<port> while launcher spawns the Go binary
        for (let i = 0; i < 6; i++) {
          await new Promise((r) => setTimeout(r, 450));
          try {
            await this.connectDirect(port, token, workspacePath);
            return true;
          } catch (_) {
            // continue polling
          }
        }
        if (attempt < maxAttempts) {
          // Wait 1s before retrying with a fresh dynamic port (Spec 3.2)
          await new Promise((r) => setTimeout(r, 1000));
        }
      }
      return false;
    } finally {
      this.connecting = false;
      this._notify();
    }
  }

  connectDirect(port, token, workspacePath = "") {
    return new Promise((resolve, reject) => {
      if (this.ws) {
        try { this.ws.close(); } catch (_) {}
      }
      const ws = new WebSocket(`ws://127.0.0.1:${port}/ws`);
      let settled = false;

      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          try { ws.close(); } catch (_) {}
          reject(new Error("로컬 에이전트 연결 시간 초과"));
        }
      }, 2500);

      ws.onopen = async () => {
        this.ws = ws;
        try {
          const ready = await this.call("session.init", {
            token,
            workspace_path: workspacePath,
          });
          clearTimeout(timer);
          this.connected = true;
          this.connecting = false;
          this.port = port;
          this.userId = ready.user_id || "";
          this.hostname = ready.hostname || "";
          this.version = ready.version || "";
          this.workspacePath = ready.workspace_path || workspacePath;
          this.workspaceWarning = ready.workspace_warning || "";
          this.userConfig = ready.user_config || { knox_id: "", default_workspace: "", path: "" };
          this.localSkills = ready.local_skills || [];
          settled = true;
          this._notify();
          resolve(ready);
        } catch (err) {
          clearTimeout(timer);
          settled = true;
          try { ws.close(); } catch (_) {}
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
          settled = true;
          reject(new Error("WebSocket 연결 실패"));
        }
      };

      ws.onclose = () => {
        const wasConnected = this.connected;
        this.connected = false;
        this.port = null;
        this.ws = null;
        this.activeRunReqId = null;
        for (const [, p] of this.pending) p.reject(new Error("로컬 에이전트 연결이 종료되었습니다."));
        this.pending.clear();
        if (wasConnected) this._notify();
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
    this.workspacePath = res.workspace_path || path;
    this.workspaceWarning = "";
    this._notify();
    return res;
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

  async readLocalSkill(slug) {
    return this.call("skill.read", { slug });
  }

  async saveLocalSkill(slug, contentMd) {
    const res = await this.call("skill.save", { slug, content_md: contentMd });
    await this.refreshLocalSkills();
    return res;
  }

  async deleteLocalSkill(slug) {
    const res = await this.call("skill.delete", { slug });
    await this.refreshLocalSkills();
    return res;
  }

  async executeLocalTool(name, args) {
    switch (name) {
      case "read_file":
        return this.call("tool.read_file", args);
      case "write_file":
        return this.call("tool.write_file", args);
      case "list_dir":
        return this.call("tool.list_dir", args);
      case "run_cmd":
        return this.call("tool.run_cmd", args, true);
      case "load_skill":
        return this.call("skill.read", { slug: args.slug });
      case "install_hub_skill":
        return this.saveLocalSkill(args.slug, args.content_md);
      default:
        throw new Error(`지원하지 않는 로컬 툴: ${name}`);
    }
  }
}

window.HarnessRelay = HarnessRelay;
