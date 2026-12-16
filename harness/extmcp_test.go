package main

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestExportDirName(t *testing.T) {
	cases := map[string]string{
		"large-log-triage":   "large-log-triage",
		"Tech/SRAM Read SNM": "tech-sram-read-snm",
		"  __x__  ":          "x",
		"한글":                 "skill",
	}
	for in, want := range cases {
		if got := exportDirName(in); got != want {
			t.Errorf("exportDirName(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestEnsureFrontmatter(t *testing.T) {
	got := ensureFrontmatter("# Title\nbody", "my-skill", "Does: things")
	if !strings.HasPrefix(got, "---\nname: my-skill\ndescription: \"Does: things\"\n---\n") {
		t.Fatalf("missing frontmatter: %q", got)
	}
	withName := "---\nname: keep\n---\nbody"
	got = ensureFrontmatter(withName, "other", "desc here")
	if !strings.Contains(got, "name: keep") || strings.Contains(got, "name: other") || !strings.Contains(got, `description: "desc here"`) {
		t.Fatalf("frontmatter not merged: %q", got)
	}
	full := "---\nname: a\ndescription: b\n---\nbody"
	if ensureFrontmatter(full, "x", "y") != full {
		t.Fatalf("complete frontmatter must stay unchanged")
	}
}

func TestUpsertMarkedBlock(t *testing.T) {
	f := filepath.Join(t.TempDir(), "SOUL.md")
	_ = os.WriteFile(f, []byte("my persona\n"), 0o644)
	if err := upsertMarkedBlock(f, "rules v1"); err != nil {
		t.Fatal(err)
	}
	if err := upsertMarkedBlock(f, "rules v2"); err != nil {
		t.Fatal(err)
	}
	b, _ := os.ReadFile(f)
	s := string(b)
	if !strings.HasPrefix(s, "my persona\n") || strings.Contains(s, "rules v1") || strings.Count(s, extRulesBegin) != 1 || !strings.Contains(s, "rules v2") {
		t.Fatalf("unexpected file: %q", s)
	}
}

func TestBuildExtInstructions(t *testing.T) {
	b := &extBundle{
		RulesMd: "# rules",
		Skills: []extSkillMeta{
			{Slug: "large-log-triage", Description: "log triage", DefaultEnabled: true},
			{Slug: "mine", Description: "server copy", DefaultEnabled: true},
			{Slug: "Tech/x", Description: "tech", Category: "Tech"},
		},
		MCPServers: []any{map[string]any{"name": "hspice", "command": "x"}},
	}
	locals := []LocalSkillMeta{{Slug: "mine", Description: "my own"}}
	s := buildExtInstructions(b, locals, "be brief", true)
	for _, want := range []string{"# rules", "`large-log-triage`", "my own [내 PC 스킬]", "Tech 1개", "팀 MCP 도구 (hspice)", "be brief"} {
		if !strings.Contains(s, want) {
			t.Errorf("instructions missing %q:\n%s", want, s)
		}
	}
	if strings.Contains(s, "server copy") {
		t.Errorf("local skill must hide the server skill with the same slug")
	}
	if strings.Contains(buildExtInstructions(b, locals, "", false), "스킬 목록") {
		t.Errorf("skill index must be omitted when skills are exported as files")
	}
}

// One MCP session against a fake SPICEmate server: initialize, tools/list, find_skills, load_skill.
func TestExtMCPSession(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	var gotUser string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotUser = r.Header.Get("X-Agent-User")
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/ext/bundle":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"os_user": "u", "knox_id": "k", "rules_md": "# SPICE rules",
				"skills": []any{map[string]any{"slug": "large-log-triage", "description": "log triage", "default_enabled": true}},
			})
		case "/api/ext/find_skills":
			_ = json.NewEncoder(w).Encode(map[string]any{"skills": []any{map[string]any{"slug": "large-log-triage"}}})
		case "/api/ext/tool":
			var body struct {
				Name string         `json:"name"`
				Args map[string]any `json:"args"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			_ = json.NewEncoder(w).Encode(map[string]any{"result": map[string]any{"slug": body.Args["slug"], "content_md": "STEP 1"}})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	var out bytes.Buffer
	b := &extBridge{mgr: newMCPManager(), upReady: make(chan struct{}), out: &out}
	close(b.upReady)
	var err error
	b.client, err = newExtClient(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	if b.bundle, err = b.client.fetchBundle(context.Background()); err != nil {
		t.Fatal(err)
	}

	call := func(method, params string) map[string]any {
		out.Reset()
		b.handle(extRPCMsg{ID: json.RawMessage(`1`), Method: method, Params: json.RawMessage(params)})
		var resp map[string]any
		if err := json.Unmarshal(out.Bytes(), &resp); err != nil {
			t.Fatalf("%s: bad response %q", method, out.String())
		}
		res, _ := resp["result"].(map[string]any)
		if res == nil {
			t.Fatalf("%s: no result: %v", method, resp)
		}
		return res
	}

	initRes := call("initialize", `{"protocolVersion":"2025-06-18"}`)
	if initRes["protocolVersion"] != "2025-06-18" || !strings.Contains(initRes["instructions"].(string), "# SPICE rules") {
		t.Fatalf("initialize: %v", initRes)
	}
	tools := call("tools/list", `{}`)["tools"].([]any)
	if len(tools) != len(extBuiltinTools()) {
		t.Fatalf("tools/list: got %d tools", len(tools))
	}
	text := func(res map[string]any) string {
		return res["content"].([]any)[0].(map[string]any)["text"].(string)
	}
	if r := call("tools/call", `{"name":"find_skills","arguments":{"query":"log"}}`); r["isError"] != false || !strings.Contains(text(r), "large-log-triage") {
		t.Fatalf("find_skills: %v", r)
	}
	if r := call("tools/call", `{"name":"load_skill","arguments":{"slug":"large-log-triage"}}`); !strings.Contains(text(r), "STEP 1") {
		t.Fatalf("load_skill: %v", r)
	}
	if gotUser == "" {
		t.Fatalf("X-Agent-User header was not sent")
	}
	if r := call("tools/call", `{"name":"nope","arguments":{}}`); r["isError"] != true {
		t.Fatalf("unknown tool must be an error: %v", r)
	}
}

func TestDomainAndHubUsage(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("USERPROFILE", home)
	const content = "---\nname: demo\ndomain: TCAD\n---\nmesh"
	var buf bytes.Buffer
	z := zip.NewWriter(&buf)
	w, _ := z.Create("SKILL.md")
	_, _ = w.Write([]byte(content))
	_ = z.Close()
	calls := make(chan string, 5)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/skills/42":
			_, _ = w.Write([]byte(`{"slug":"demo"}`))
		case "/api/skills/42/download":
			_, _ = w.Write(buf.Bytes())
		case "/api/skills/42/use":
			var got map[string]string
			_ = json.NewDecoder(r.Body).Decode(&got)
			if got["actor"] != "llm" || got["channel"] != "ext" {
				t.Error(got)
			}
			calls <- got["action"]
			w.WriteHeader(503)
		default:
			t.Error(r.URL.Path)
		}
	}))
	defer server.Close()
	c := &extClient{base: server.URL, user: "tester", hc: server.Client()}
	ctx := context.Background()
	if _, err := installHubSkill(ctx, c, 42); err != nil {
		t.Fatal(err)
	}
	items, err := listLocalSkillMeta()
	if err != nil || len(items) != 1 || items[0].Domain != "tcad" {
		t.Fatal(items, err)
	}
	bundle := &extBundle{DisabledDomains: []string{"tcad"}}
	if len(bundle.localSkills()) != 0 {
		t.Fatal("disabled skill exposed")
	}
	payload, _ := json.Marshal(items)
	if !strings.Contains(string(payload), `"domain":"tcad"`) {
		t.Fatal(string(payload))
	}
	c.reportLocalLoad(ctx, "demo", "changed")
	c.reportLocalLoad(ctx, "other", content)
	if len(calls) != 1 {
		t.Fatal("unverified origin")
	}
	c.reportLocalLoad(ctx, "demo", content)
	c.reportLocalLoad(ctx, "demo", content)
	if len(calls) != 2 || <-calls != "install" || <-calls != "load" {
		t.Fatal("incorrect usage")
	}
}
