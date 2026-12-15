package main

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"os/user"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const agentVersion = "1.8.0"

type rpcRequest struct {
	ID     string         `json:"id"`
	Method string         `json:"method"`
	Params map[string]any `json:"params"`
}

type rpcResponse struct {
	ID     string `json:"id"`
	Result any    `json:"result,omitempty"`
	Error  string `json:"error,omitempty"`
}

type agentServer struct {
	token         string
	allowedOrigin string
	idleTimeout   time.Duration
	pidFile       string
	mcp           *MCPManager

	mu           sync.Mutex
	lastActivity time.Time
}

func (a *agentServer) touch() {
	a.mu.Lock()
	a.lastActivity = time.Now()
	a.mu.Unlock()
}

func (a *agentServer) cleanup() {
	if a.mcp != nil {
		a.mcp.CloseAll()
	}
	if a.pidFile != "" {
		_ = os.Remove(a.pidFile)
	}
}

func (a *agentServer) startIdleWatchdog(listener net.Listener) {
	go func() {
		ticker := time.NewTicker(30 * time.Second)
		defer ticker.Stop()
		for range ticker.C {
			a.mu.Lock()
			idle := time.Since(a.lastActivity)
			a.mu.Unlock()
			if idle >= a.idleTimeout {
				log.Printf("Idle timeout (%v) reached. Shutting down.", a.idleTimeout)
				a.cleanup()
				_ = listener.Close()
				os.Exit(0)
			}
		}
	}()
}

func currentUsername() string {
	if u, err := user.Current(); err == nil && u.Username != "" {
		return u.Username
	}
	if v := os.Getenv("USER"); v != "" {
		return v
	}
	return "unknown"
}

func shortHostname() string {
	h, err := os.Hostname()
	if err != nil || h == "" {
		return "localhost"
	}
	if idx := strings.IndexByte(h, '.'); idx > 0 {
		return h[:idx]
	}
	return h
}

func writePIDFile(port int) string {
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	runDir := filepath.Join(home, ".agent-harness", "run", shortHostname())
	if err := os.MkdirAll(runDir, 0o700); err != nil {
		return ""
	}
	pidPath := filepath.Join(runDir, fmt.Sprintf("agent_%d.pid", port))
	if err := os.WriteFile(pidPath, []byte(strconv.Itoa(os.Getpid())+"\n"), 0o600); err != nil {
		return ""
	}
	return pidPath
}

// checkSelfUpdateAsync checks central server version in the background after startup
// so launcher.sh can exit immediately without holding the session token in ps -ef.
func checkSelfUpdateAsync(serverURL string) {
	base := strings.TrimRight(strings.TrimSpace(serverURL), "/")
	if base == "" {
		return
	}
	go func() {
		client := &http.Client{Timeout: 5 * time.Second}

		// Always keep sibling launcher.sh in sync with central server config (e.g., LOCAL_ENV_SCRIPT)
		if exePath, err := os.Executable(); err == nil {
			syncLauncherScript(client, base, exePath)
		}

		resp, err := client.Get(base + "/api/agent/version")
		if err != nil {
			return
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			return
		}
		var payload struct {
			Version string `json:"version"`
		}
		if err := json.NewDecoder(io.LimitReader(resp.Body, 4096)).Decode(&payload); err != nil {
			return
		}
		remoteVer := strings.TrimSpace(payload.Version)
		if remoteVer == "" || remoteVer == agentVersion {
			return
		}

		exePath, err := os.Executable()
		if err != nil {
			return
		}
		dlClient := &http.Client{Timeout: 20 * time.Second}
		binResp, err := dlClient.Get(base + "/bin/agent")
		if err != nil {
			return
		}
		defer binResp.Body.Close()
		if binResp.StatusCode != http.StatusOK {
			return
		}

		// Use host + PID unique temp name to avoid NFS rename collisions across servers
		tmpPath := fmt.Sprintf("%s.%s.%d.new", exePath, shortHostname(), os.Getpid())
		f, err := os.OpenFile(tmpPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o700)
		if err != nil {
			return
		}
		n, copyErr := io.Copy(f, binResp.Body)
		closeErr := f.Close()
		if copyErr != nil || closeErr != nil || n < 1024 {
			_ = os.Remove(tmpPath)
			return
		}
		if err := os.Rename(tmpPath, exePath); err != nil {
			_ = os.Remove(tmpPath)
			return
		}
		log.Printf("Self-updated binary from v%s to v%s (effective on next launch)", agentVersion, remoteVer)
	}()
}

// syncLauncherScript atomically updates sibling launcher.sh if its content changed on the server.
// Only replaces when the response is a valid bash script to guard against error pages.
func syncLauncherScript(client *http.Client, baseURL, exePath string) {
	launcherPath := filepath.Join(filepath.Dir(exePath), "launcher.sh")
	resp, err := client.Get(baseURL + "/launcher.sh")
	if err != nil {
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
	if err != nil || len(body) < 200 || !bytes.HasPrefix(body, []byte("#!/usr/bin/env bash")) {
		return
	}
	if cur, err := os.ReadFile(launcherPath); err == nil && bytes.Equal(cur, body) {
		return
	}
	tmpPath := fmt.Sprintf("%s.%s.%d.new", launcherPath, shortHostname(), os.Getpid())
	if err := os.WriteFile(tmpPath, body, 0o700); err != nil {
		_ = os.Remove(tmpPath)
		return
	}
	if err := os.Rename(tmpPath, launcherPath); err != nil {
		_ = os.Remove(tmpPath)
		return
	}
	log.Printf("Synced launcher.sh from %s (effective on next launch)", baseURL)
}

func getStr(m map[string]any, key string) string {
	if m == nil {
		return ""
	}
	if v, ok := m[key]; ok {
		if s, ok := v.(string); ok {
			return s
		}
	}
	return ""
}

func getInt(m map[string]any, key string, def int) int {
	if m == nil {
		return def
	}
	if v, ok := m[key]; ok {
		if f, ok := v.(float64); ok {
			return int(f)
		}
	}
	return def
}

func getBool(m map[string]any, key string, def bool) bool {
	if m == nil {
		return def
	}
	if v, ok := m[key]; ok {
		if b, ok := v.(bool); ok {
			return b
		}
	}
	return def
}

func (a *agentServer) applyCORSHeaders(w http.ResponseWriter, r *http.Request) {
	origin := r.Header.Get("Origin")
	if origin != "" && originMatches(origin, a.allowedOrigin) {
		w.Header().Set("Access-Control-Allow-Origin", origin)
		w.Header().Set("Access-Control-Allow-Private-Network", "true")
		w.Header().Set("Access-Control-Allow-Methods", "GET, OPTIONS")
		w.Header().Set("Access-Control-Allow-Headers", "Content-Type")
	}
}

func (a *agentServer) handleWS(w http.ResponseWriter, r *http.Request) {
	a.applyCORSHeaders(w, r)
	if r.Method == http.MethodOptions {
		w.WriteHeader(http.StatusNoContent)
		return
	}

	ws, err := upgradeWebSocket(w, r, a.allowedOrigin)
	if err != nil {
		log.Printf("WS upgrade rejected: %v", err)
		return
	}
	defer ws.Close()

	a.touch()
	connCtx, connCancel := context.WithCancel(context.Background())
	defer connCancel()

	authenticated := false
	homeDir, _ := os.UserHomeDir()
	workspacePath := homeDir
	username := currentUsername()
	hostname, _ := os.Hostname()

	var cmdMu sync.Mutex
	activeCmds := make(map[string]context.CancelFunc)
	tickets := make(approvals)

	send := func(resp rpcResponse) {
		b, _ := json.Marshal(resp)
		_ = ws.WriteText(b)
	}

	for {
		raw, err := ws.ReadText()
		if err != nil {
			return
		}
		a.touch()

		var req rpcRequest
		if err := json.Unmarshal(raw, &req); err != nil {
			send(rpcResponse{Error: "invalid json-rpc request"})
			continue
		}

		if !authenticated {
			if req.Method != "session.init" {
				send(rpcResponse{ID: req.ID, Error: "session.init 인증이 필요합니다"})
				return
			}
			clientTok := getStr(req.Params, "token")
			if subtle.ConstantTimeCompare([]byte(clientTok), []byte(a.token)) != 1 {
				send(rpcResponse{ID: req.ID, Error: "세션 토큰이 일치하지 않습니다"})
				return
			}
			authenticated = true
			workspaceWarning := ""
			if wp := strings.TrimSpace(getStr(req.Params, "workspace_path")); wp != "" {
				if resolved, err := resolveSafePath(wp, "."); err == nil {
					workspacePath = resolved
				} else {
					workspaceWarning = err.Error()
				}
			}
			skills, _ := listLocalSkillMeta()
			userCfg, cfgPath, _ := loadUserConfig()
			agentsMdInfo, _ := loadPersonalAgentsMd()
			result := map[string]any{
				"user_id":        username,
				"hostname":       hostname,
				"workspace_path": workspacePath,
				"version":        agentVersion,
				"local_skills":   skills,
				"user_config":    buildUserConfigMap(userCfg, cfgPath),
				"agents_md":      agentsMdInfo,
				"agent_key":      loadAgentKey(), // browser sends it as X-Agent-Key (proves this OS account)
			}
			if workspaceWarning != "" {
				result["workspace_warning"] = workspaceWarning
			}
			send(rpcResponse{ID: req.ID, Result: result})
			continue
		}

		var reviewed bool
		preview := req.Method == "tool.review"
		if preview || guarded(req.Method) {
			if req.Params == nil {
				send(rpcResponse{ID: req.ID, Error: "도구 인자가 필요합니다"})
				continue
			}
			method := req.Method
			if preview {
				method = getStr(req.Params, "method")
				delete(req.Params, "method")
			}
			root, err := resolveCallWorkspace(workspacePath, req.Params)
			if err != nil {
				send(rpcResponse{ID: req.ID, Error: err.Error()})
				continue
			}
			d, err := tickets.check(root, method, req.Params, preview)
			if preview && (err == nil || d.Level == "deny") {
				send(rpcResponse{ID: req.ID, Result: d})
				continue
			}
			if err != nil {
				send(rpcResponse{ID: req.ID, Error: err.Error()})
				continue
			}
			reviewed = d.Level == "ask"
			req.Params["workspace_path"] = root
			if method != "tool.run_cmd" {
				req.Params["path"] = d.Target
				if reviewed && !isSubpath(root, d.Target) {
					req.Params["workspace_path"] = filepath.Dir(d.Target)
				}
			}
		}

		// Handle async/cancellable commands without blocking the WS reader loop
		if req.Method == "tool.run_cmd" {
			reqID := req.ID
			wp, wpErr := resolveCallWorkspace(workspacePath, req.Params)
			if wpErr != nil {
				send(rpcResponse{ID: reqID, Error: wpErr.Error()})
				continue
			}
			command := getStr(req.Params, "command")
			timeoutSec := getInt(req.Params, "timeout_sec", 60)

			cmdCtx, cmdCancel := context.WithCancel(connCtx)
			cmdMu.Lock()
			activeCmds[reqID] = cmdCancel
			cmdMu.Unlock()

			go func() {
				defer func() {
					cmdCancel()
					cmdMu.Lock()
					delete(activeCmds, reqID)
					cmdMu.Unlock()
					a.touch()
				}()
				res, callErr := toolRunCmd(cmdCtx, wp, command, timeoutSec, reviewed)
				if callErr != nil {
					send(rpcResponse{ID: reqID, Error: callErr.Error()})
				} else {
					send(rpcResponse{ID: reqID, Result: res})
				}
			}()
			continue
		}

		// Handle async/cancellable MCP calls & HSPICE polling without blocking the WS reader loop
		if req.Method == "mcp.configure" {
			reqID := req.ID
			cfgs := parseMCPServerConfigs(req.Params["servers"])
			go func() {
				defer a.touch()
				cfgCtx, cancel := context.WithTimeout(connCtx, 60*time.Second)
				defer cancel()
				res := a.mcp.Configure(cfgCtx, cfgs)
				send(rpcResponse{ID: reqID, Result: res})
			}()
			continue
		}

		if req.Method == "mcp.call_tool" {
			reqID := req.ID
			srvName := getStr(req.Params, "server")
			toolName := getStr(req.Params, "name")
			args, _ := req.Params["arguments"].(map[string]any)
			timeoutSec := getInt(req.Params, "timeout_sec", 300)
			if timeoutSec <= 0 || timeoutSec > 1800 {
				timeoutSec = 300
			}

			callCtx, callCancel := context.WithTimeout(connCtx, time.Duration(timeoutSec)*time.Second)
			cmdMu.Lock()
			activeCmds[reqID] = callCancel
			cmdMu.Unlock()

			go func() {
				defer func() {
					callCancel()
					cmdMu.Lock()
					delete(activeCmds, reqID)
					cmdMu.Unlock()
					a.touch()
				}()
				res, callErr := a.mcp.CallTool(callCtx, srvName, toolName, args)
				if callErr != nil {
					send(rpcResponse{ID: reqID, Error: callErr.Error()})
				} else {
					send(rpcResponse{ID: reqID, Result: res})
				}
			}()
			continue
		}

		if req.Method == "hspice.jobs_poll" {
			reqID := req.ID
			var extraIDs []string
			if rawIDs, ok := req.Params["job_ids"].([]any); ok {
				for _, v := range rawIDs {
					if s, ok := v.(string); ok && strings.TrimSpace(s) != "" {
						extraIDs = append(extraIDs, strings.TrimSpace(s))
					}
				}
			}
			go func() {
				defer a.touch()
				pollCtx, cancel := context.WithTimeout(connCtx, 30*time.Second)
				defer cancel()
				res := a.mcp.PollHspiceJobs(pollCtx, extraIDs)
				send(rpcResponse{ID: reqID, Result: res})
			}()
			continue
		}

		if req.Method == "tool.cancel" {
			targetID := strings.TrimSpace(getStr(req.Params, "id"))
			cancelled := 0
			cmdMu.Lock()
			if targetID != "" {
				if cancelFn, ok := activeCmds[targetID]; ok {
					cancelFn()
					cancelled = 1
				}
			} else {
				for _, cancelFn := range activeCmds {
					cancelFn()
					cancelled++
				}
			}
			cmdMu.Unlock()
			send(rpcResponse{ID: req.ID, Result: map[string]any{"cancelled": cancelled}})
			continue
		}

		var res any
		var callErr error

		switch req.Method {
		case "ping":
			res = map[string]any{"pong": true, "ts": time.Now().Unix()}
		case "session.set_workspace":
			wp := strings.TrimSpace(getStr(req.Params, "workspace_path"))
			resolved, err := resolveSafePath(wp, ".")
			if err != nil {
				callErr = err
			} else {
				workspacePath = resolved
				res = map[string]any{"workspace_path": workspacePath}
			}
		case "tool.read_file":
			wp, wpErr := resolveCallWorkspace(workspacePath, req.Params)
			if wpErr != nil {
				callErr = wpErr
			} else {
				res, callErr = toolReadFile(
					wp,
					getStr(req.Params, "path"),
					getInt(req.Params, "start_line", 0),
					getInt(req.Params, "end_line", 0),
					getInt(req.Params, "tail_lines", 0),
					getBool(req.Params, "full", false),
				)
			}
		case "tool.view_image":
			wp, wpErr := resolveCallWorkspace(workspacePath, req.Params)
			if wpErr != nil {
				callErr = wpErr
			} else {
				res, callErr = toolViewImage(
					wp,
					getStr(req.Params, "path"),
					getInt(req.Params, "max_dim", 0),
					getInt(req.Params, "max_kb", 0),
				)
			}
		case "tool.grep_file":
			wp, wpErr := resolveCallWorkspace(workspacePath, req.Params)
			if wpErr != nil {
				callErr = wpErr
			} else {
				res, callErr = toolGrepFile(
					wp,
					getStr(req.Params, "path"),
					getStr(req.Params, "pattern"),
					getBool(req.Params, "ignore_case", true),
					getInt(req.Params, "context_lines", 2),
					getInt(req.Params, "max_matches", 40),
				)
			}
		case "tool.write_file":
			wp, wpErr := resolveCallWorkspace(workspacePath, req.Params)
			if wpErr != nil {
				callErr = wpErr
			} else {
				res, callErr = toolWriteFile(wp, getStr(req.Params, "path"), getStr(req.Params, "content"), reviewed)
			}
		case "tool.list_dir":
			wp, wpErr := resolveCallWorkspace(workspacePath, req.Params)
			if wpErr != nil {
				callErr = wpErr
			} else {
				res, callErr = toolListDir(wp, getStr(req.Params, "path"))
			}
		case "tool.open_gedit":
			wp, wpErr := resolveCallWorkspace(workspacePath, req.Params)
			if wpErr != nil {
				callErr = wpErr
			} else {
				res, callErr = toolOpenGedit(wp, getStr(req.Params, "path"))
			}
		case "desktop.notify":
			res, callErr = toolDesktopNotify(
				getStr(req.Params, "title"),
				getStr(req.Params, "body"),
				getBool(req.Params, "urgent", false),
			)
		case "config.get":
			userCfg, cfgPath, err := loadUserConfig()
			if err != nil {
				callErr = err
			} else {
				res = buildUserConfigMap(userCfg, cfgPath)
			}
		case "config.save":
			res, callErr = saveUserConfig(req.Params)
		case "session.load_state":
			res, callErr = loadSessionState(getStr(req.Params, "dir"))
		case "session.save_state":
			res, callErr = saveSessionState(req.Params["data"], getStr(req.Params, "dir"))
		case "storage.disk_space":
			res, callErr = inspectStorageDiskSpace(getStr(req.Params, "dir"))
		case "agents_md.get":
			res, callErr = loadPersonalAgentsMd()
		case "agents_md.save":
			res, callErr = savePersonalAgentsMd(getStr(req.Params, "content"))
		case "skill.list_meta":
			skills, err := listLocalSkillMeta()
			if err != nil {
				callErr = err
			} else {
				res = map[string]any{"skills": skills}
			}
		case "skill.read":
			res, callErr = readLocalSkill(getStr(req.Params, "slug"), getStr(req.Params, "path"))
		case "skill.save":
			files, parseErr := parseSkillFilesParam(req.Params["files"])
			if parseErr != nil {
				callErr = parseErr
			} else {
				res, callErr = saveLocalSkill(getStr(req.Params, "slug"), getStr(req.Params, "content_md"), files)
			}
		case "skill.delete":
			res, callErr = deleteLocalSkill(getStr(req.Params, "slug"))
		case "mcp.list_tools":
			res = a.mcp.ListSummary()
		case "hspice.jobs_track":
			jid := getStr(req.Params, "job_id")
			action := strings.ToLower(strings.TrimSpace(getStr(req.Params, "action")))
			if action == "remove" {
				callErr = removeTrackedHspiceJob(jid)
			} else {
				callErr = recordTrackedHspiceJob(jid)
			}
			if callErr == nil {
				res = map[string]any{"ok": true, "job_id": jid, "action": action}
			}
		default:
			callErr = fmt.Errorf("알 수 없는 메서드: %s", req.Method)
		}

		if callErr != nil {
			send(rpcResponse{ID: req.ID, Error: callErr.Error()})
		} else {
			send(rpcResponse{ID: req.ID, Result: res})
		}
	}
}

func resolveCallWorkspace(defaultWorkspace string, params map[string]any) (string, error) {
	if override := strings.TrimSpace(getStr(params, "workspace_path")); override != "" {
		return resolveSafePath(override, ".")
	}
	return defaultWorkspace, nil
}

func main() {
	// Sub-commands for external agents (opencode / Hermes): see extmcp.go
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "mcp":
			runExtMCP(os.Args[2:])
			return
		case "sync":
			runExtSync(os.Args[2:])
			return
		}
	}

	port := flag.Int("port", 41234, "Local loopback port to bind on 127.0.0.1")
	tokenFile := flag.String("token-file", "", "Path to chmod-600 token file (read once then immediately unlinked)")
	allowedOrigin := flag.String("allowed-origin", "", "Allowed Web UI Origin header (e.g. https://llm.internal)")
	serverURL := flag.String("server-url", "", "Central server URL for background self-update checks")
	idleMin := flag.Int("idle-min", 30, "Idle shutdown timeout in minutes")
	showVersion := flag.Bool("version", false, "Print version and exit")
	flag.Parse()

	if *showVersion {
		fmt.Println(agentVersion)
		return
	}

	if *tokenFile == "" {
		log.Fatal("--token-file is required so session tokens are never exposed in ps -ef")
	}

	tokBytes, err := os.ReadFile(*tokenFile)
	// Immediately unlink token file so other users cannot inspect it
	_ = os.Remove(*tokenFile)
	if err != nil {
		log.Fatalf("failed to read token file: %v", err)
	}
	token := strings.TrimSpace(string(tokBytes))
	if token == "" {
		log.Fatal("session token is empty")
	}

	origin := strings.TrimSpace(*allowedOrigin)
	if origin == "" && strings.TrimSpace(*serverURL) != "" {
		origin = strings.TrimSpace(*serverURL)
	}

	addr := fmt.Sprintf("127.0.0.1:%d", *port)
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		log.Fatalf("failed to listen on %s: %v", addr, err)
	}

	pidFile := writePIDFile(*port)
	srv := &agentServer{
		token:         token,
		allowedOrigin: origin,
		idleTimeout:   time.Duration(*idleMin) * time.Minute,
		pidFile:       pidFile,
		mcp:           newMCPManager(),
		lastActivity:  time.Now(),
	}
	defer srv.cleanup()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		<-sigCh
		srv.cleanup()
		_ = ln.Close()
		os.Exit(0)
	}()

	srv.startIdleWatchdog(ln)
	// Get this account's agent key before the browser connects, so its first requests already carry it
	ensureAgentKey(*serverURL, 10*time.Second)
	checkSelfUpdateAsync(*serverURL)
	rememberServerURL(*serverURL)

	mux := http.NewServeMux()
	mux.HandleFunc("/ws", srv.handleWS)
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		srv.applyCORSHeaders(w, r)
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok"))
	})

	log.Printf("Thin Agent v%s listening on ws://%s/ws (user=%s)", agentVersion, addr, currentUsername())
	if err := http.Serve(ln, mux); err != nil {
		log.Printf("server stopped: %v", err)
	}
}
