package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestEnsureAgentKeySavesAndResends(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	var sentKeys []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/agent-key/issue" || r.Header.Get("X-Agent-User") == "" {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		sentKeys = append(sentKeys, r.Header.Get("X-Agent-Key"))
		out := map[string]any{"status": "ok"}
		if r.Header.Get("X-Agent-Key") == "" {
			out = map[string]any{"status": "issued", "key": "k_0123456789abcdefghijklmnopqrstuv"}
		}
		_ = json.NewEncoder(w).Encode(out)
	}))
	defer srv.Close()

	ensureAgentKey(srv.URL, 5*time.Second)
	if got := loadAgentKey(); got != "k_0123456789abcdefghijklmnopqrstuv" {
		t.Fatalf("key not saved: %q", got)
	}
	if fi, err := os.Stat(agentKeyPath()); err != nil || fi.Mode().Perm() != 0o600 {
		t.Fatalf("key file must be private (600): %v %v", fi, err)
	}
	ensureAgentKey(srv.URL, 5*time.Second)
	if len(sentKeys) != 2 || sentKeys[0] != "" || sentKeys[1] != "k_0123456789abcdefghijklmnopqrstuv" {
		t.Fatalf("unexpected keys sent: %q", sentKeys)
	}
}

func TestEnsureAgentKeyKeepsFileOnConflict(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	_ = saveAgentKey("old_key_0123456789abcdefghijklmnop")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"detail":"conflict"}`))
	}))
	defer srv.Close()
	ensureAgentKey(srv.URL, 5*time.Second)
	if loadAgentKey() != "old_key_0123456789abcdefghijklmnop" {
		t.Fatalf("existing key must not be touched on conflict")
	}
}

// The server asks for the owner check; the agent creates the proof file in its OWN folder and says where.
func TestEnsureAgentKeyProvesAccountWithFile(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	const nonce = "0123456789abcdef0123456789abcdef"
	var proofPath string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/agent-key/issue":
			_ = json.NewEncoder(w).Encode(map[string]any{"status": "verify"})
		case "/api/agent-key/challenge":
			_ = json.NewEncoder(w).Encode(map[string]any{"nonce": nonce, "path": ""})
		case "/api/agent-key/verify":
			var body map[string]string
			_ = json.NewDecoder(r.Body).Decode(&body)
			proofPath = body["path"]
			data, err := os.ReadFile(proofPath)
			fi, serr := os.Stat(proofPath)
			if err != nil || serr != nil || body["nonce"] != nonce || filepath.Base(proofPath) != nonce ||
				strings.TrimSpace(string(data)) != nonce || fi.Mode().Perm() != 0o644 {
				w.WriteHeader(http.StatusForbidden)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"status": "issued", "key": "proved_key_0123456789abcdefghijkl"})
		}
	}))
	defer srv.Close()
	ensureAgentKey(srv.URL, 5*time.Second)
	if got := loadAgentKey(); got != "proved_key_0123456789abcdefghijkl" {
		t.Fatalf("key after owner check: %q", got)
	}
	if filepath.Dir(proofPath) != filepath.Join(home, ".agent-harness", "verify") {
		t.Fatalf("proof file must be in the agent's own folder, got %q", proofPath)
	}
	if _, err := os.Stat(proofPath); !os.IsNotExist(err) {
		t.Fatalf("proof file must be removed afterwards")
	}
}
