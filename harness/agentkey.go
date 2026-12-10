package main

// Agent key: proof that requests naming this OS account really come from its own agent.
// The key lives in ~/.agent-harness/agent_key (chmod 600), so other accounts cannot read it.
//
// Getting a key needs no admin: the server gives a one-time name, this agent creates that file in its
// own ~/.agent-harness/verify/, and the server checks the file's owner (only the OS sets it) = whoami.

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func agentKeyPath() string {
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return filepath.Join(home, ".agent-harness", "agent_key")
}

func loadAgentKey() string {
	p := agentKeyPath()
	if p == "" {
		return ""
	}
	b, err := os.ReadFile(p)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

func saveAgentKey(key string) error {
	p := agentKeyPath()
	if p == "" {
		return os.ErrNotExist
	}
	if err := os.MkdirAll(filepath.Dir(p), 0o700); err != nil {
		return err
	}
	tmp := p + ".tmp"
	if err := os.WriteFile(tmp, []byte(key+"\n"), 0o600); err != nil {
		return err
	}
	if err := os.Chmod(tmp, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, p)
}

type keyResp struct {
	Status string `json:"status"`
	Key    string `json:"key"`
	Nonce  string `json:"nonce"`
	Path   string `json:"path"`
}

func agentKeyPost(ctx context.Context, base, path, key string, body any) (int, keyResp, string) {
	var rd io.Reader
	if body != nil {
		b, _ := json.Marshal(body)
		rd = bytes.NewReader(b)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, base+path, rd)
	if err != nil {
		return 0, keyResp{}, err.Error()
	}
	req.Header.Set("X-Agent-User", currentUsername())
	req.Header.Set("Content-Type", "application/json")
	if key != "" {
		req.Header.Set("X-Agent-Key", key)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return 0, keyResp{}, err.Error()
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
	var out keyResp
	if resp.StatusCode == http.StatusOK {
		_ = json.Unmarshal(data, &out)
		return resp.StatusCode, out, ""
	}
	return resp.StatusCode, out, extErrorDetail(resp.StatusCode, data)
}

// writeProofFile creates path exclusively with the nonce as content, readable by the server account.
func writeProofFile(path, nonce string) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o644)
	if err != nil {
		return err
	}
	_, werr := f.WriteString(nonce + "\n")
	cerr := f.Close()
	if werr != nil || cerr != nil {
		_ = os.Remove(path)
		return fmt.Errorf("확인 파일 쓰기 실패")
	}
	return os.Chmod(path, 0o644) // whatever our umask is
}

// ownProofDir is ~/.agent-harness/verify: only this account can write there, the server may read it.
func ownProofDir() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	d := filepath.Join(home, ".agent-harness", "verify")
	if err := os.MkdirAll(d, 0o711); err != nil {
		return "", err
	}
	_ = os.Chmod(filepath.Join(home, ".agent-harness"), 0o711) // traversable, not listable
	return d, os.Chmod(d, 0o711)
}

// proveAccount runs the owner check: create a file with the server's one-time name in our own folder
// (only this account can write there), then let the server check who owns it.
func proveAccount(ctx context.Context, base string) (string, error) {
	code, ch, msg := agentKeyPost(ctx, base, "/api/agent-key/challenge", "", nil)
	if code != http.StatusOK {
		return "", fmt.Errorf("확인 요청 실패: %s", msg)
	}
	if ch.Nonce == "" || strings.ContainsAny(ch.Nonce, `/\.`) {
		return "", fmt.Errorf("서버 응답이 올바르지 않습니다")
	}
	dir, err := ownProofDir()
	if err != nil {
		return "", fmt.Errorf("확인 폴더를 만들지 못했습니다: %v", err)
	}
	path := filepath.Join(dir, ch.Nonce)
	if err := writeProofFile(path, ch.Nonce); err != nil {
		return "", fmt.Errorf("확인 파일을 만들지 못했습니다 (%s): %v", path, err)
	}
	defer os.Remove(path)
	code, out, msg := agentKeyPost(ctx, base, "/api/agent-key/verify", "", map[string]string{"nonce": ch.Nonce, "path": path})
	if code != http.StatusOK || out.Key == "" {
		return "", fmt.Errorf("계정 확인 실패: %s", msg)
	}
	return out.Key, nil
}

// ensureAgentKey makes sure this machine holds a valid key for its OS account. Errors are only
// logged: requests then go without a key, which still works for accounts that have none yet.
func ensureAgentKey(serverURL string, timeout time.Duration) {
	base := strings.TrimRight(strings.TrimSpace(serverURL), "/")
	if base == "" {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	code, out, msg := agentKeyPost(ctx, base, "/api/agent-key/issue", loadAgentKey(), nil)
	switch {
	case code == http.StatusNotFound:
		return // older server without agent keys
	case code != http.StatusOK:
		log.Printf("agent key: %s", msg)
		return
	case out.Status == "issued" && out.Key != "":
		if err := saveAgentKey(out.Key); err != nil {
			log.Printf("agent key: save failed: %v", err)
		}
		return
	case out.Status != "verify":
		return // "ok" / "registered": the key we hold is valid
	}
	key, err := proveAccount(ctx, base)
	if err != nil {
		log.Printf("agent key: %v", err)
		return
	}
	if err := saveAgentKey(key); err != nil {
		log.Printf("agent key: save failed: %v", err)
	}
}
