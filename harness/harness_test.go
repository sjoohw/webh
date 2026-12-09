package main

import (
	"bytes"
	"encoding/base64"
	"image"
	"image/color"
	"image/png"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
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

func TestMultiFileSkillSaveListReadDelete(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)

	md := "---\nname: hspice-kit\ntitle: HSPICE Kit\ndescription: With example netlist\ntags: [hspice]\n---\n\n## Guide\nSee examples/run.sp\n"
	exampleSP := "* test netlist\n.tran 1n 100n\n"
	files := []skillFileInput{
		{
			Path:       "examples/run.sp",
			ContentB64: base64.StdEncoding.EncodeToString([]byte(exampleSP)),
		},
	}

	if _, err := saveLocalSkill("hspice-kit", md, files); err != nil {
		t.Fatalf("saveLocalSkill failed: %v", err)
	}

	// Reject path traversal
	if _, err := saveLocalSkill("bad-kit", md, []skillFileInput{{Path: "../escape.sp", ContentB64: ""}}); err == nil {
		t.Fatal("expected path traversal in companion file to fail")
	}

	list, err := listLocalSkillMeta()
	if err != nil {
		t.Fatalf("listLocalSkillMeta failed: %v", err)
	}
	if len(list) != 1 || list[0].Slug != "hspice-kit" || len(list[0].Files) != 1 || list[0].Files[0] != "examples/run.sp" {
		t.Fatalf("unexpected skill meta list: %+v", list)
	}

	mainRes, err := readLocalSkill("hspice-kit", "")
	if err != nil {
		t.Fatalf("readLocalSkill main failed: %v", err)
	}
	if mainRes["title"] != "HSPICE Kit" {
		t.Fatalf("unexpected title: %v", mainRes["title"])
	}

	fileRes, err := readLocalSkill("hspice-kit", "examples/run.sp")
	if err != nil {
		t.Fatalf("readLocalSkill companion failed: %v", err)
	}
	if fileRes["content"] != exampleSP {
		t.Fatalf("unexpected companion content: %q", fileRes["content"])
	}

	if _, err := deleteLocalSkill("hspice-kit"); err != nil {
		t.Fatalf("deleteLocalSkill failed: %v", err)
	}
	after, _ := listLocalSkillMeta()
	if len(after) != 0 {
		t.Fatalf("expected 0 skills after delete, got %d", len(after))
	}
}

func TestHspiceJobTrackingAndSnapshotNormalization(t *testing.T) {
	tmp := t.TempDir()
	t.Setenv("HSPICE_MCP_STORAGE_ROOT", tmp)

	if err := recordTrackedHspiceJob("job-001"); err != nil {
		t.Fatalf("recordTrackedHspiceJob failed: %v", err)
	}
	if err := recordTrackedHspiceJob("job-002"); err != nil {
		t.Fatalf("recordTrackedHspiceJob failed: %v", err)
	}

	st := loadTrackedJobsStore()
	if len(st.Jobs) != 2 || st.Jobs[0].JobID != "job-002" {
		t.Fatalf("unexpected tracked jobs: %+v", st.Jobs)
	}

	if err := removeTrackedHspiceJob("job-001"); err != nil {
		t.Fatalf("removeTrackedHspiceJob failed: %v", err)
	}
	st2 := loadTrackedJobsStore()
	if len(st2.Jobs) != 1 || st2.Jobs[0].JobID != "job-002" {
		t.Fatalf("unexpected tracked jobs after remove: %+v", st2.Jobs)
	}

	snap := normalizeHspiceJobSnapshot("job-002", map[string]any{
		"status": "running",
		"attempts": []any{
			map[string]any{
				"scheduler_status": "RUN",
				"run_directory":    "/user/eng/sim/run_01",
			},
		},
	}, "")
	if snap["status"] != "running" || snap["scheduler_status"] != "RUN" || snap["run_directory"] != "/user/eng/sim/run_01" {
		t.Fatalf("unexpected job snapshot: %+v", snap)
	}
}

func TestSmartReadFileAndGrepFile(t *testing.T) {
	ws := t.TempDir()
	var lines []byte
	for i := 1; i <= 500; i++ {
		if i == 250 {
			lines = append(lines, []byte("**error**: singular matrix at node vdd_int\n")...)
		} else {
			lines = append(lines, []byte("info line normal simulation progress\n")...)
		}
	}
	if err := os.WriteFile(filepath.Join(ws, "big.lis"), lines, 0o644); err != nil {
		t.Fatal(err)
	}

	// Default LLM read truncates head+tail on large file
	res, err := toolReadFile(ws, "big.lis", 0, 0, 0, false)
	if err != nil {
		t.Fatalf("toolReadFile default failed: %v", err)
	}
	if res["truncated"] != true || res["total_lines"] != 500 {
		t.Fatalf("expected truncated=true and total_lines=500, got %+v", res)
	}

	// Explicit range read
	rng, err := toolReadFile(ws, "big.lis", 249, 251, 0, false)
	if err != nil {
		t.Fatalf("toolReadFile range failed: %v", err)
	}
	if rng["start_line"] != 249 || rng["end_line"] != 251 {
		t.Fatalf("unexpected range bounds: %+v", rng)
	}

	// Tail read
	tail, err := toolReadFile(ws, "big.lis", 0, 0, 20, false)
	if err != nil {
		t.Fatalf("toolReadFile tail failed: %v", err)
	}
	if tail["start_line"] != 481 || tail["end_line"] != 500 {
		t.Fatalf("unexpected tail bounds: %+v", tail)
	}

	// Grep finds exact error line with literal fallback for "**error**"
	gres, err := toolGrepFile(ws, "big.lis", "**error**", true, 1, 10)
	if err != nil {
		t.Fatalf("toolGrepFile failed: %v", err)
	}
	if gres["match_count"] != 1 {
		t.Fatalf("expected 1 grep match, got %+v", gres)
	}
}

func TestResolveCallWorkspaceOverride(t *testing.T) {
	wsA := t.TempDir()
	wsB := t.TempDir()

	// Default workspace when workspace_path param is omitted
	gotDefault, err := resolveCallWorkspace(wsA, map[string]any{"path": "a.sp"})
	if err != nil {
		t.Fatalf("unexpected error for default workspace: %v", err)
	}
	if gotDefault != wsA {
		t.Fatalf("expected %s, got %s", wsA, gotDefault)
	}

	// Per-call override resolves independently to wsB without mutating wsA
	gotB, err := resolveCallWorkspace(wsA, map[string]any{"workspace_path": wsB, "path": "b.sp"})
	if err != nil {
		t.Fatalf("unexpected error for override workspace: %v", err)
	}
	expectedB, _ := resolveSafePath(wsB, ".")
	if gotB != expectedB {
		t.Fatalf("expected %s, got %s", expectedB, gotB)
	}

	// Non-existent override path returns error
	if _, err := resolveCallWorkspace(wsA, map[string]any{"workspace_path": filepath.Join(wsA, "does_not_exist_dir")}); err == nil {
		t.Fatalf("expected error for non-existent workspace_path override")
	}
}

func TestSyncLauncherScript(t *testing.T) {
	dir := t.TempDir()
	fakeExe := filepath.Join(dir, "agent-linux-amd64")
	launcherPath := filepath.Join(dir, "launcher.sh")

	validScript := "#!/usr/bin/env bash\nset -euo pipefail\nLOCAL_ENV_SCRIPT=\"/opt/lsf/conf/profile.lsf\"\n" + strings.Repeat("# pad\n", 40)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/launcher.sh" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(validScript))
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer srv.Close()

	syncLauncherScript(srv.Client(), srv.URL, fakeExe)

	got, err := os.ReadFile(launcherPath)
	if err != nil {
		t.Fatalf("expected launcher.sh to be written: %v", err)
	}
	if string(got) != validScript {
		t.Fatalf("unexpected launcher.sh content")
	}
}

func TestSessionStateStorageAndDiskSpace(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)

	// 1) Default location under ~/.agent-harness/sessions/sessions.json
	initial, err := loadSessionState("")
	if err != nil {
		t.Fatalf("loadSessionState failed: %v", err)
	}
	if initial["exists"] != false {
		t.Fatalf("expected exists=false initially, got %v", initial["exists"])
	}
	expectedDefaultDir := filepath.Join(home, ".agent-harness", "sessions")
	if initial["dir"] != expectedDefaultDir {
		t.Fatalf("expected default dir %s, got %v", expectedDefaultDir, initial["dir"])
	}

	sampleData := map[string]any{
		"workspaces": []any{
			map[string]any{
				"id":   "ws_1",
				"name": "sram",
				"path": "/work/sram",
			},
		},
		"activeWorkspaceId": "ws_1",
		"activeSessionId":   "sess_1",
	}
	saved, err := saveSessionState(sampleData, "")
	if err != nil {
		t.Fatalf("saveSessionState failed: %v", err)
	}
	if saved["saved"] != true {
		t.Fatalf("expected saved=true")
	}

	loaded, err := loadSessionState("")
	if err != nil {
		t.Fatalf("loadSessionState after save failed: %v", err)
	}
	if loaded["exists"] != true {
		t.Fatalf("expected exists=true after save")
	}

	// 2) Custom session_storage_dir in UserConfig
	customDir := filepath.Join(t.TempDir(), "my-sessions")
	cfgRes, err := saveUserConfig(map[string]any{
		"knox_id":             "alice.kim",
		"session_storage_dir": customDir,
	})
	if err != nil {
		t.Fatalf("saveUserConfig with session_storage_dir failed: %v", err)
	}
	if cfgRes["effective_session_dir"] != customDir {
		t.Fatalf("expected effective_session_dir %s, got %v", customDir, cfgRes["effective_session_dir"])
	}

	info, err := inspectStorageDiskSpace(customDir)
	if err != nil {
		t.Fatalf("inspectStorageDiskSpace failed: %v", err)
	}
	if info["dir"] != customDir {
		t.Fatalf("expected inspected dir %s, got %v", customDir, info["dir"])
	}

	// 3) Corrupted JSON file handled gracefully without error crash
	corruptPath := filepath.Join(customDir, defaultSessionFileName)
	if err := os.WriteFile(corruptPath, []byte("{broken json"), 0o600); err != nil {
		t.Fatal(err)
	}
	corruptRes, err := loadSessionState("")
	if err != nil {
		t.Fatalf("expected graceful corrupted result, got err: %v", err)
	}
	if corruptRes["corrupted"] != true {
		t.Fatalf("expected corrupted=true, got %v", corruptRes)
	}
}

func TestPersonalAgentsMdSaveLoadDelete(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)

	initRes, err := loadPersonalAgentsMd()
	if err != nil {
		t.Fatalf("loadPersonalAgentsMd failed: %v", err)
	}
	if initRes["exists"] != false || initRes["content"] != "" {
		t.Fatalf("expected empty initial AGENTS.md, got %v", initRes)
	}

	body := "# 내 작업 지침\n- 모든 표에 단위 명시\n"
	saved, err := savePersonalAgentsMd(body)
	if err != nil {
		t.Fatalf("savePersonalAgentsMd failed: %v", err)
	}
	if saved["exists"] != true || saved["content"] != body {
		t.Fatalf("unexpected save result: %v", saved)
	}

	loaded, err := loadPersonalAgentsMd()
	if err != nil {
		t.Fatalf("loadPersonalAgentsMd after save failed: %v", err)
	}
	if loaded["content"] != body {
		t.Fatalf("expected %q, got %v", body, loaded["content"])
	}

	// Ensure AGENTS.md does NOT appear in local skills list!
	skills, err := listLocalSkillMeta()
	if err != nil {
		t.Fatalf("listLocalSkillMeta failed: %v", err)
	}
	for _, sk := range skills {
		if strings.EqualFold(sk.Slug, "agents") || strings.EqualFold(sk.Slug, "agents.md") {
			t.Fatalf("AGENTS.md must not appear in local skills: %+v", sk)
		}
	}

	// Clearing content removes file cleanly
	cleared, err := savePersonalAgentsMd("   ")
	if err != nil {
		t.Fatalf("clearing AGENTS.md failed: %v", err)
	}
	if cleared["exists"] != false {
		t.Fatalf("expected exists=false after clearing, got %v", cleared)
	}
}

func TestViewImageReencodesAndCapsSize(t *testing.T) {
	ws := t.TempDir()
	// 3000x1200 noisy PNG with transparency: forces downscale and JPEG re-encode
	src := image.NewNRGBA(image.Rect(0, 0, 3000, 1200))
	for y := 0; y < 1200; y++ {
		for x := 0; x < 3000; x++ {
			v := uint8((x*7 + y*13 + (x*y)%251) % 256)
			src.SetNRGBA(x, y, color.NRGBA{R: v, G: 255 - v, B: uint8(x % 256), A: uint8(128 + y%128)})
		}
	}
	var buf bytes.Buffer
	if err := png.Encode(&buf, src); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(ws, "wave.png"), buf.Bytes(), 0o644); err != nil {
		t.Fatal(err)
	}

	res, err := toolViewImage(ws, "wave.png", 1024, 120)
	if err != nil {
		t.Fatalf("view_image failed: %v", err)
	}
	if res["mime"] != "image/jpeg" {
		t.Fatalf("expected jpeg, got %v", res["mime"])
	}
	w, h := res["width"].(int), res["height"].(int)
	if w > 1024 || h > 1024 || w*1200 < h*3000-3000 {
		t.Fatalf("unexpected size %dx%d", w, h)
	}
	if res["bytes"].(int) > 120*1024 {
		t.Fatalf("exceeds cap: %v", res["bytes"])
	}
	raw, err := base64.StdEncoding.DecodeString(res["data_b64"].(string))
	if err != nil {
		t.Fatal(err)
	}
	if _, format, err := image.Decode(bytes.NewReader(raw)); err != nil || format != "jpeg" {
		t.Fatalf("output not decodable jpeg: %v %v", format, err)
	}

	if err := os.WriteFile(filepath.Join(ws, "note.txt"), []byte("hello"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := toolViewImage(ws, "note.txt", 0, 0); err == nil {
		t.Fatal("expected error for non-image file")
	}
	if _, err := toolViewImage(ws, "../outside.png", 0, 0); err == nil {
		t.Fatal("expected error for path escaping workspace")
	}
}
