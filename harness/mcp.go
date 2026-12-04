package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	mcpProtocolVersion  = "2024-11-05"
	mcpMaxLineBytes     = 16 * 1024 * 1024 // 16 MB
	mcpHandshakeTimeout = 25 * time.Second
	mcpMaxTrackedJobs   = 20
)

type MCPServerConfig struct {
	Name    string            `json:"name"`
	Command string            `json:"command"`
	Args    []string          `json:"args"`
	Env     map[string]string `json:"env"`
}

func (c MCPServerConfig) sameSpec(other MCPServerConfig) bool {
	if c.Name != other.Name || c.Command != other.Command || len(c.Args) != len(other.Args) || len(c.Env) != len(other.Env) {
		return false
	}
	for i := range c.Args {
		if c.Args[i] != other.Args[i] {
			return false
		}
	}
	for k, v := range c.Env {
		if ov, ok := other.Env[k]; !ok || ov != v {
			return false
		}
	}
	return true
}

type MCPToolDef struct {
	Name        string         `json:"name"`
	Description string         `json:"description"`
	InputSchema map[string]any `json:"input_schema"`
	Server      string         `json:"server"`
}

type MCPServerStatus struct {
	Name      string `json:"name"`
	Ready     bool   `json:"ready"`
	ToolCount int    `json:"tool_count"`
	Error     string `json:"error,omitempty"`
}

type mcpRPCError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

type mcpRPCResp struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id,omitempty"`
	Result  json.RawMessage `json:"result,omitempty"`
	Error   *mcpRPCError    `json:"error,omitempty"`
}

type mcpClient struct {
	cfg      MCPServerConfig
	cmd      *exec.Cmd
	stdin    io.WriteCloser
	waitDone chan struct{}

	writeMu sync.Mutex
	pendMu  sync.Mutex
	pending map[int64]chan mcpRPCResp
	closed  bool
	nextID  atomic.Int64

	tools []MCPToolDef
}

func startMCPClient(ctx context.Context, cfg MCPServerConfig) (*mcpClient, error) {
	if strings.TrimSpace(cfg.Command) == "" {
		return nil, errors.New("MCP 실행 커맨드가 비어 있습니다")
	}
	cmd := exec.Command(cfg.Command, cfg.Args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	env := os.Environ()
	for k, v := range cfg.Env {
		env = append(env, k+"="+v)
	}
	cmd.Env = env

	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		_ = stdin.Close()
		return nil, err
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		_ = stdin.Close()
		return nil, err
	}

	if err := cmd.Start(); err != nil {
		_ = stdin.Close()
		return nil, fmt.Errorf("MCP 서버(%s) 실행 실패: %w", cfg.Name, err)
	}

	c := &mcpClient{
		cfg:      cfg,
		cmd:      cmd,
		stdin:    stdin,
		waitDone: make(chan struct{}),
		pending:  make(map[int64]chan mcpRPCResp),
	}

	// Drain stderr continuously so subprocess never blocks on full pipe buffer
	go func() {
		sc := bufio.NewScanner(stderr)
		for sc.Scan() {
			log.Printf("[mcp:%s] %s", cfg.Name, sc.Text())
		}
	}()

	go c.readLoop(stdout)

	hctx, cancel := context.WithTimeout(ctx, mcpHandshakeTimeout)
	defer cancel()
	if err := c.handshake(hctx); err != nil {
		c.Close()
		return nil, err
	}
	return c, nil
}

func (c *mcpClient) isClosed() bool {
	c.pendMu.Lock()
	defer c.pendMu.Unlock()
	return c.closed
}

func (c *mcpClient) readLoop(stdout io.Reader) {
	br := bufio.NewReaderSize(stdout, 64*1024)
	for {
		line, err := br.ReadBytes('\n')
		if len(line) > 0 && len(line) <= mcpMaxLineBytes {
			trimmed := bytes.TrimSpace(line)
			if len(trimmed) > 0 && trimmed[0] == '{' {
				var resp mcpRPCResp
				if jerr := json.Unmarshal(trimmed, &resp); jerr == nil && len(resp.ID) > 0 {
					var id int64
					if uerr := json.Unmarshal(resp.ID, &id); uerr == nil {
						c.pendMu.Lock()
						ch, ok := c.pending[id]
						if ok {
							delete(c.pending, id)
						}
						c.pendMu.Unlock()
						if ok {
							ch <- resp
						}
					}
				}
			}
		}
		if err != nil {
			if !errors.Is(err, io.EOF) {
				log.Printf("[mcp:%s] stdout read ended: %v", c.cfg.Name, err)
			}
			break
		}
	}

	c.pendMu.Lock()
	c.closed = true
	for id, ch := range c.pending {
		close(ch)
		delete(c.pending, id)
	}
	c.pendMu.Unlock()
	if c.cmd != nil {
		_ = c.cmd.Wait()
	}
	close(c.waitDone)
}

func (c *mcpClient) writeJSONLine(v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	b = append(b, '\n')
	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	if c.isClosed() {
		return errors.New("MCP 연결이 종료되었습니다")
	}
	_, err = c.stdin.Write(b)
	return err
}

func (c *mcpClient) notify(method string, params any) error {
	msg := map[string]any{
		"jsonrpc": "2.0",
		"method":  method,
	}
	if params != nil {
		msg["params"] = params
	}
	return c.writeJSONLine(msg)
}

func (c *mcpClient) request(ctx context.Context, method string, params any) (json.RawMessage, error) {
	id := c.nextID.Add(1)
	ch := make(chan mcpRPCResp, 1)

	c.pendMu.Lock()
	if c.closed {
		c.pendMu.Unlock()
		return nil, errors.New("MCP 서버가 종료 상태입니다")
	}
	c.pending[id] = ch
	c.pendMu.Unlock()

	req := map[string]any{
		"jsonrpc": "2.0",
		"id":      id,
		"method":  method,
		"params":  params,
	}
	if err := c.writeJSONLine(req); err != nil {
		c.pendMu.Lock()
		delete(c.pending, id)
		c.pendMu.Unlock()
		return nil, err
	}

	select {
	case resp, ok := <-ch:
		if !ok {
			return nil, fmt.Errorf("MCP 서버(%s)가 응답 전에 종료되었습니다", c.cfg.Name)
		}
		if resp.Error != nil {
			return nil, fmt.Errorf("MCP 오류 (%d): %s", resp.Error.Code, resp.Error.Message)
		}
		return resp.Result, nil
	case <-ctx.Done():
		c.pendMu.Lock()
		delete(c.pending, id)
		c.pendMu.Unlock()
		return nil, fmt.Errorf("MCP 요청(%s) 시간 초과 또는 취소됨", method)
	}
}

func (c *mcpClient) handshake(ctx context.Context) error {
	_, err := c.request(ctx, "initialize", map[string]any{
		"protocolVersion": mcpProtocolVersion,
		"capabilities":    map[string]any{},
		"clientInfo": map[string]any{
			"name":    "spicemate-harness",
			"version": agentVersion,
		},
	})
	if err != nil {
		return fmt.Errorf("MCP initialize 실패(%s): %w", c.cfg.Name, err)
	}
	_ = c.notify("notifications/initialized", map[string]any{})

	rawTools, err := c.request(ctx, "tools/list", map[string]any{})
	if err != nil {
		return fmt.Errorf("MCP tools/list 실패(%s): %w", c.cfg.Name, err)
	}

	var parsed struct {
		Tools []struct {
			Name        string         `json:"name"`
			Description string         `json:"description"`
			InputSchema map[string]any `json:"inputSchema"`
		} `json:"tools"`
	}
	if err := json.Unmarshal(rawTools, &parsed); err != nil {
		return fmt.Errorf("MCP tools/list 파싱 실패(%s): %w", c.cfg.Name, err)
	}

	defs := make([]MCPToolDef, 0, len(parsed.Tools))
	for _, t := range parsed.Tools {
		if strings.TrimSpace(t.Name) == "" {
			continue
		}
		schema := t.InputSchema
		if schema == nil {
			schema = map[string]any{"type": "object", "properties": map[string]any{}}
		}
		defs = append(defs, MCPToolDef{
			Name:        t.Name,
			Description: t.Description,
			InputSchema: schema,
			Server:      c.cfg.Name,
		})
	}
	c.tools = defs
	return nil
}

func (c *mcpClient) Close() {
	c.pendMu.Lock()
	alreadyClosed := c.closed
	c.closed = true
	c.pendMu.Unlock()

	if c.stdin != nil {
		_ = c.stdin.Close()
	}
	if !alreadyClosed && c.cmd != nil && c.cmd.Process != nil {
		pid := c.cmd.Process.Pid
		_ = syscall.Kill(-pid, syscall.SIGTERM)
		select {
		case <-c.waitDone:
		case <-time.After(400 * time.Millisecond):
			_ = syscall.Kill(-pid, syscall.SIGKILL)
			<-c.waitDone
		}
	}
}

type MCPManager struct {
	mu       sync.Mutex
	order    []string
	configs  map[string]MCPServerConfig
	clients  map[string]*mcpClient
	statuses map[string]MCPServerStatus
}

func newMCPManager() *MCPManager {
	return &MCPManager{
		configs:  make(map[string]MCPServerConfig),
		clients:  make(map[string]*mcpClient),
		statuses: make(map[string]MCPServerStatus),
	}
}

func parseMCPServerConfigs(raw any) []MCPServerConfig {
	arr, ok := raw.([]any)
	if !ok {
		return nil
	}
	out := make([]MCPServerConfig, 0, len(arr))
	for _, elem := range arr {
		m, ok := elem.(map[string]any)
		if !ok {
			continue
		}
		name := strings.TrimSpace(getStr(m, "name"))
		cmd := strings.TrimSpace(getStr(m, "command"))
		if name == "" || cmd == "" {
			continue
		}
		var args []string
		if rawArgs, ok := m["args"].([]any); ok {
			for _, a := range rawArgs {
				if s, ok := a.(string); ok {
					args = append(args, s)
				}
			}
		}
		env := make(map[string]string)
		if rawEnv, ok := m["env"].(map[string]any); ok {
			for k, v := range rawEnv {
				if s, ok := v.(string); ok {
					env[k] = s
				}
			}
		}
		out = append(out, MCPServerConfig{Name: name, Command: cmd, Args: args, Env: env})
	}
	return out
}

func (m *MCPManager) Configure(ctx context.Context, cfgs []MCPServerConfig) map[string]any {
	desired := make(map[string]MCPServerConfig, len(cfgs))
	newOrder := make([]string, 0, len(cfgs))
	for _, cfg := range cfgs {
		if _, exists := desired[cfg.Name]; exists {
			continue
		}
		desired[cfg.Name] = cfg
		newOrder = append(newOrder, cfg.Name)
	}

	// Determine which clients to stop and which to start
	var toClose []*mcpClient
	var toStart []MCPServerConfig

	m.mu.Lock()
	for name, cl := range m.clients {
		want, keep := desired[name]
		oldCfg := m.configs[name]
		if !keep || !oldCfg.sameSpec(want) || cl.isClosed() {
			toClose = append(toClose, cl)
			delete(m.clients, name)
		}
	}
	for _, name := range newOrder {
		cfg := desired[name]
		m.configs[name] = cfg
		if cl, ok := m.clients[name]; !ok || cl.isClosed() {
			toStart = append(toStart, cfg)
		}
	}
	for name := range m.configs {
		if _, keep := desired[name]; !keep {
			delete(m.configs, name)
			delete(m.statuses, name)
		}
	}
	m.order = newOrder
	m.mu.Unlock()

	for _, cl := range toClose {
		cl.Close()
	}

	for _, cfg := range toStart {
		cl, err := startMCPClient(ctx, cfg)
		m.mu.Lock()
		if err != nil {
			m.statuses[cfg.Name] = MCPServerStatus{
				Name:  cfg.Name,
				Ready: false,
				Error: err.Error(),
			}
		} else {
			m.clients[cfg.Name] = cl
			m.statuses[cfg.Name] = MCPServerStatus{
				Name:      cfg.Name,
				Ready:     true,
				ToolCount: len(cl.tools),
			}
		}
		m.mu.Unlock()
	}

	return m.ListSummary()
}

func (m *MCPManager) ListSummary() map[string]any {
	m.mu.Lock()
	defer m.mu.Unlock()

	servers := make([]MCPServerStatus, 0, len(m.order))
	tools := make([]MCPToolDef, 0)
	for _, name := range m.order {
		st := m.statuses[name]
		if cl, ok := m.clients[name]; ok && !cl.isClosed() {
			st.Ready = true
			st.ToolCount = len(cl.tools)
			st.Error = ""
			tools = append(tools, cl.tools...)
		} else if st.Name == "" {
			st = MCPServerStatus{Name: name, Ready: false}
		}
		servers = append(servers, st)
	}
	return map[string]any{
		"servers": servers,
		"tools":   tools,
	}
}

func (m *MCPManager) resolveClientForTool(serverHint, toolName string) (*mcpClient, string, string, error) {
	actualName := strings.TrimSpace(toolName)
	srvHint := strings.TrimSpace(serverHint)

	// Handle collision-avoidance prefix mcp__<server>__<tool>
	if strings.HasPrefix(actualName, "mcp__") {
		rest := strings.TrimPrefix(actualName, "mcp__")
		if idx := strings.Index(rest, "__"); idx > 0 {
			if srvHint == "" {
				srvHint = rest[:idx]
			}
			actualName = rest[idx+2:]
		}
	}

	m.mu.Lock()
	defer m.mu.Unlock()

	if srvHint != "" {
		if cl, ok := m.clients[srvHint]; ok {
			return cl, srvHint, actualName, nil
		}
		if _, configured := m.configs[srvHint]; configured {
			return nil, srvHint, actualName, nil
		}
		return nil, "", "", fmt.Errorf("MCP 서버 '%s'를 찾을 수 없습니다", srvHint)
	}

	for _, name := range m.order {
		cl, ok := m.clients[name]
		if !ok {
			continue
		}
		for _, t := range cl.tools {
			if t.Name == actualName {
				return cl, name, actualName, nil
			}
		}
	}
	return nil, "", "", fmt.Errorf("MCP 툴 '%s'이 연결된 MCP 서버에 없습니다", actualName)
}

func (m *MCPManager) ensureHealthyClient(ctx context.Context, srvName string, cl *mcpClient) (*mcpClient, error) {
	if cl != nil && !cl.isClosed() {
		return cl, nil
	}
	m.mu.Lock()
	cfg, ok := m.configs[srvName]
	m.mu.Unlock()
	if !ok {
		return nil, fmt.Errorf("MCP 서버 '%s' 설정을 찾을 수 없습니다", srvName)
	}
	newCl, err := startMCPClient(ctx, cfg)
	m.mu.Lock()
	defer m.mu.Unlock()
	if err != nil {
		m.statuses[srvName] = MCPServerStatus{Name: srvName, Ready: false, Error: err.Error()}
		return nil, err
	}
	m.clients[srvName] = newCl
	m.statuses[srvName] = MCPServerStatus{Name: srvName, Ready: true, ToolCount: len(newCl.tools)}
	return newCl, nil
}

func (m *MCPManager) CallTool(ctx context.Context, serverHint, toolName string, args map[string]any) (map[string]any, error) {
	cl, srvName, actualName, err := m.resolveClientForTool(serverHint, toolName)
	if err != nil {
		return nil, err
	}
	cl, err = m.ensureHealthyClient(ctx, srvName, cl)
	if err != nil {
		return nil, err
	}
	if args == nil {
		args = map[string]any{}
	}

	rawRes, err := cl.request(ctx, "tools/call", map[string]any{
		"name":      actualName,
		"arguments": args,
	})
	if err != nil {
		return nil, err
	}

	var parsed struct {
		Content []struct {
			Type string `json:"type"`
			Text string `json:"text"`
		} `json:"content"`
		IsError           bool           `json:"isError"`
		StructuredContent map[string]any `json:"structuredContent"`
	}
	if err := json.Unmarshal(rawRes, &parsed); err != nil {
		return map[string]any{
			"tool":   actualName,
			"server": srvName,
			"raw":    string(rawRes),
		}, nil
	}

	textParts := make([]string, 0, len(parsed.Content))
	for _, item := range parsed.Content {
		if item.Text != "" {
			textParts = append(textParts, item.Text)
		}
	}
	joined := strings.Join(textParts, "\n")

	var dataObj any
	if parsed.StructuredContent != nil {
		dataObj = parsed.StructuredContent
	} else if trimmed := strings.TrimSpace(joined); len(trimmed) > 0 && (trimmed[0] == '{' || trimmed[0] == '[') {
		var tmp any
		if json.Unmarshal([]byte(trimmed), &tmp) == nil {
			dataObj = tmp
		}
	}

	// Automatically track HSPICE job_id whenever HSPICE job tools run
	if jid := extractJobIDFromPayload(args, dataObj); jid != "" {
		_ = recordTrackedHspiceJob(jid)
	}

	res := map[string]any{
		"tool":     actualName,
		"server":   srvName,
		"is_error": parsed.IsError,
		"text":     joined,
	}
	if dataObj != nil {
		res["data"] = dataObj
	}
	return res, nil
}

func (m *MCPManager) CloseAll() {
	m.mu.Lock()
	clients := make([]*mcpClient, 0, len(m.clients))
	for k, cl := range m.clients {
		clients = append(clients, cl)
		delete(m.clients, k)
	}
	m.mu.Unlock()
	for _, cl := range clients {
		cl.Close()
	}
}

// ---- HSPICE Job Tracking & Read-Only Status Polling (get_managed_hspice_job only) ----

type trackedJobEntry struct {
	JobID     string `json:"job_id"`
	UpdatedAt string `json:"updated_at"`
}

type trackedJobsStore struct {
	Jobs      []trackedJobEntry `json:"jobs"`
	Dismissed []string          `json:"dismissed,omitempty"`
}

func hspiceStorageRoot() string {
	if env := strings.TrimSpace(os.Getenv("HSPICE_MCP_STORAGE_ROOT")); env != "" {
		return env
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return filepath.Join(home, ".agent-harness", "hspice-mcp")
}

func trackedJobsFilePath() string {
	root := hspiceStorageRoot()
	if root == "" {
		return ""
	}
	return filepath.Join(root, "spicemate_jobs.json")
}

func loadTrackedJobsStore() trackedJobsStore {
	p := trackedJobsFilePath()
	if p == "" {
		return trackedJobsStore{}
	}
	raw, err := os.ReadFile(p)
	if err != nil {
		return trackedJobsStore{}
	}
	var st trackedJobsStore
	if json.Unmarshal(raw, &st) != nil {
		return trackedJobsStore{}
	}
	return st
}

func saveTrackedJobsStore(st trackedJobsStore) error {
	p := trackedJobsFilePath()
	if p == "" {
		return errors.New("HSPICE 저장 경로를 결정할 수 없습니다")
	}
	if err := os.MkdirAll(filepath.Dir(p), 0o700); err != nil {
		return err
	}
	b, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	tmp := p + ".tmp"
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return err
	}
	if err := os.Rename(tmp, p); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	return nil
}

func recordTrackedHspiceJob(jobID string) error {
	jid := strings.TrimSpace(jobID)
	if jid == "" {
		return nil
	}
	st := loadTrackedJobsStore()
	now := time.Now().UTC().Format(time.RFC3339)

	// Remove from dismissed if re-added/re-seen
	filteredDismissed := make([]string, 0, len(st.Dismissed))
	for _, d := range st.Dismissed {
		if d != jid {
			filteredDismissed = append(filteredDismissed, d)
		}
	}
	st.Dismissed = filteredDismissed

	updated := make([]trackedJobEntry, 0, len(st.Jobs)+1)
	updated = append(updated, trackedJobEntry{JobID: jid, UpdatedAt: now})
	for _, item := range st.Jobs {
		if item.JobID != jid {
			updated = append(updated, item)
		}
	}
	if len(updated) > 50 {
		updated = updated[:50]
	}
	st.Jobs = updated
	return saveTrackedJobsStore(st)
}

func removeTrackedHspiceJob(jobID string) error {
	jid := strings.TrimSpace(jobID)
	if jid == "" {
		return nil
	}
	st := loadTrackedJobsStore()
	kept := make([]trackedJobEntry, 0, len(st.Jobs))
	for _, item := range st.Jobs {
		if item.JobID != jid {
			kept = append(kept, item)
		}
	}
	st.Jobs = kept
	already := false
	for _, d := range st.Dismissed {
		if d == jid {
			already = true
			break
		}
	}
	if !already {
		st.Dismissed = append(st.Dismissed, jid)
		if len(st.Dismissed) > 100 {
			st.Dismissed = st.Dismissed[len(st.Dismissed)-100:]
		}
	}
	return saveTrackedJobsStore(st)
}

func extractJobIDFromPayload(args map[string]any, data any) string {
	if m, ok := data.(map[string]any); ok {
		if jid, ok := m["job_id"].(string); ok && strings.TrimSpace(jid) != "" {
			return strings.TrimSpace(jid)
		}
		if nested, ok := m["job"].(map[string]any); ok {
			if jid, ok := nested["job_id"].(string); ok && strings.TrimSpace(jid) != "" {
				return strings.TrimSpace(jid)
			}
		}
	}
	if args != nil {
		if jid, ok := args["job_id"].(string); ok && strings.TrimSpace(jid) != "" {
			return strings.TrimSpace(jid)
		}
	}
	return ""
}

// discoverStorageJobIDs scans ~/.agent-harness/hspice-mcp for JSON job metadata files (pure Go, no CGO).
func discoverStorageJobIDs(dismissed map[string]bool) []trackedJobEntry {
	root := hspiceStorageRoot()
	if root == "" {
		return nil
	}
	info, err := os.Stat(root)
	if err != nil || !info.IsDir() {
		return nil
	}

	found := make(map[string]time.Time)
	scannedFiles := 0
	_ = filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil || scannedFiles >= 200 {
			return nil
		}
		rel, rerr := filepath.Rel(root, p)
		if rerr != nil {
			return nil
		}
		depth := len(strings.Split(filepath.ToSlash(rel), "/"))
		if d.IsDir() {
			if rel != "." && depth > 3 {
				return fs.SkipDir
			}
			return nil
		}
		name := d.Name()
		if name == "spicemate_jobs.json" || !strings.HasSuffix(strings.ToLower(name), ".json") {
			return nil
		}
		scannedFiles++
		fi, ferr := d.Info()
		if ferr != nil || fi.Size() > 256*1024 {
			return nil
		}
		raw, rerr := os.ReadFile(p)
		if rerr != nil {
			return nil
		}
		var obj map[string]any
		if json.Unmarshal(raw, &obj) != nil {
			return nil
		}
		if jid, ok := obj["job_id"].(string); ok {
			jid = strings.TrimSpace(jid)
			if jid != "" && !dismissed[jid] {
				if prev, ok := found[jid]; !ok || fi.ModTime().After(prev) {
					found[jid] = fi.ModTime()
				}
			}
		}
		return nil
	})

	out := make([]trackedJobEntry, 0, len(found))
	for jid, mt := range found {
		out = append(out, trackedJobEntry{JobID: jid, UpdatedAt: mt.UTC().Format(time.RFC3339)})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].UpdatedAt > out[j].UpdatedAt })
	return out
}

func normalizeHspiceJobSnapshot(jobID string, data any, rawText string) map[string]any {
	snap := map[string]any{
		"job_id":           jobID,
		"status":           "unknown",
		"scheduler_status": "",
		"run_directory":    "",
		"attempt_count":    0,
	}
	m, ok := data.(map[string]any)
	if !ok {
		if rawText != "" {
			snap["summary"] = rawText
		}
		return snap
	}
	if s, ok := m["status"].(string); ok && s != "" {
		snap["status"] = s
	}
	if s, ok := m["name"].(string); ok && s != "" {
		snap["name"] = s
	} else if s, ok := m["netlist_path"].(string); ok && s != "" {
		snap["name"] = filepath.Base(s)
	}
	if s, ok := m["updated_at"].(string); ok && s != "" {
		snap["updated_at"] = s
	}
	if s, ok := m["run_directory"].(string); ok && s != "" {
		snap["run_directory"] = s
	}
	if attempts, ok := m["attempts"].([]any); ok && len(attempts) > 0 {
		snap["attempt_count"] = len(attempts)
		if last, ok := attempts[len(attempts)-1].(map[string]any); ok {
			if ss, ok := last["scheduler_status"].(string); ok && ss != "" {
				snap["scheduler_status"] = ss
			}
			if rd, ok := last["run_directory"].(string); ok && rd != "" {
				snap["run_directory"] = rd
			}
			if lid, ok := last["scheduler_job_id"].(string); ok && lid != "" {
				snap["scheduler_job_id"] = lid
			}
		}
	}
	return snap
}

// PollHspiceJobs polls tracked HSPICE jobs using ONLY read-only get_managed_hspice_job(job_id).
func (m *MCPManager) PollHspiceJobs(ctx context.Context, extraIDs []string) map[string]any {
	const statusTool = "get_managed_hspice_job"
	cl, srvName, _, err := m.resolveClientForTool("", statusTool)
	summary := m.ListSummary()
	if err != nil || cl == nil || cl.isClosed() {
		return map[string]any{
			"mcp_ready":   false,
			"status_tool": statusTool,
			"jobs":        []map[string]any{},
			"servers":     summary["servers"],
		}
	}

	st := loadTrackedJobsStore()
	dismissed := make(map[string]bool, len(st.Dismissed))
	for _, d := range st.Dismissed {
		dismissed[d] = true
	}

	orderedIDs := make([]string, 0, mcpMaxTrackedJobs)
	seen := make(map[string]bool)
	addID := func(id string) {
		id = strings.TrimSpace(id)
		if id == "" || seen[id] || len(orderedIDs) >= mcpMaxTrackedJobs {
			return
		}
		seen[id] = true
		orderedIDs = append(orderedIDs, id)
	}

	for _, id := range extraIDs {
		addID(id)
	}
	for _, item := range st.Jobs {
		addID(item.JobID)
	}
	for _, item := range discoverStorageJobIDs(dismissed) {
		addID(item.JobID)
	}

	jobs := make([]map[string]any, 0, len(orderedIDs))
	for _, jid := range orderedIDs {
		jctx, cancel := context.WithTimeout(ctx, 10*time.Second)
		res, callErr := m.CallTool(jctx, srvName, statusTool, map[string]any{"job_id": jid})
		cancel()
		if callErr != nil {
			jobs = append(jobs, map[string]any{
				"job_id": jid,
				"status": "error",
				"error":  callErr.Error(),
			})
			continue
		}
		rawText, _ := res["text"].(string)
		snap := normalizeHspiceJobSnapshot(jid, res["data"], rawText)
		if isErr, _ := res["is_error"].(bool); isErr {
			snap["status"] = "error"
			snap["error"] = rawText
		}
		jobs = append(jobs, snap)
	}

	return map[string]any{
		"mcp_ready":   true,
		"status_tool": statusTool,
		"server":      srvName,
		"jobs":        jobs,
		"servers":     summary["servers"],
	}
}
