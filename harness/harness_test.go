package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestOriginMatches(t *testing.T) {
	if !originMatches("https://webh.internal", "https://webh.internal/app") {
		t.Fatal("expected origin match ignoring path prefix")
	}
	if originMatches("", "https://webh.internal") {
		t.Fatal("expected empty origin to be rejected when allowedOrigin is set")
	}
	if originMatches("https://evil.internal", "https://webh.internal") {
		t.Fatal("expected mismatched origin to be rejected")
	}
	if !originMatches("", "") {
		t.Fatal("expected empty origin allowed when allowedOrigin is unset")
	}
}

func TestSanitizeSlug(t *testing.T) {
	valid := []string{"hspice-debug", "시뮬레이션-점검", "skill_v1.0"}
	for _, s := range valid {
		if _, err := sanitizeSlug(s); err != nil {
			t.Fatalf("expected valid slug %q, got error: %v", s, err)
		}
	}

	invalid := []string{"", ".", "..", "../etc", "a/b", "bad slug", "foo\\bar"}
	for _, s := range invalid {
		if _, err := sanitizeSlug(s); err == nil {
			t.Fatalf("expected invalid slug %q to fail", s)
		}
	}
}

func TestResolveSafePathBlocksDanglingSymlinkEscape(t *testing.T) {
	tmp := t.TempDir()
	ws := filepath.Join(tmp, "ws")
	outside := filepath.Join(tmp, "outside")
	if err := os.MkdirAll(ws, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outside, 0o755); err != nil {
		t.Fatal(err)
	}

	// Valid new file inside workspace
	if p, err := resolveSafePath(ws, "sub/new.txt"); err != nil {
		t.Fatalf("expected valid subpath, got error: %v", err)
	} else if !isSubpath(ws, p) {
		t.Fatalf("resolved path escaped workspace: %s", p)
	}

	// Direct traversal blocked
	if _, err := resolveSafePath(ws, "../outside/secret.txt"); err == nil {
		t.Fatal("expected traversal to be blocked")
	}

	// Dangling symlink pointing to non-existent file outside workspace MUST be blocked
	dangling := filepath.Join(ws, "evil_link")
	if err := os.Symlink(filepath.Join(outside, "nonexistent.txt"), dangling); err != nil {
		t.Skipf("symlink creation unavailable: %v", err)
	}
	if _, err := resolveSafePath(ws, "evil_link"); err == nil {
		t.Fatal("expected dangling symlink escape to be blocked")
	}
}

func TestSaveAndLoadUserConfig(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)

	saved, err := saveUserConfig(map[string]any{
		"knox_id":           "hong.gildong",
		"default_workspace": "/user/hong/work",
	})
	if err != nil {
		t.Fatalf("saveUserConfig failed: %v", err)
	}
	if saved["knox_id"] != "hong.gildong" {
		t.Fatalf("unexpected knox_id: %v", saved["knox_id"])
	}

	loaded, cfgPath, err := loadUserConfig()
	if err != nil {
		t.Fatalf("loadUserConfig failed: %v", err)
	}
	if loaded.KnoxID != "hong.gildong" || loaded.DefaultWorkspace != "/user/hong/work" {
		t.Fatalf("unexpected loaded config: %+v", loaded)
	}
	if cfgPath == "" {
		t.Fatal("expected non-empty config path")
	}
}
