package main

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestCommandSafety(t *testing.T) {
	root := t.TempDir()
	outside := t.TempDir()
	if err := os.Symlink(outside, filepath.Join(root, "escape")); err != nil {
		t.Fatal(err)
	}
	// These strings go to the classifier only.
	for cmd, want := range map[string]string{
		"ls -la": "safe", "cat logs/a.txt": "safe", "grep error report.log": "safe",
		"cat ../secret": "ask", "cat escape/key": "ask", "cat /etc/passwd": "ask",
		"cd .. && pwd": "ask", "python task.py": "ask", "echo ok > file": "ask",
		"rm output.txt": "ask", "rm ../parent": "deny", "rm --recursive results": "deny",
		"ls; rm *": "deny", "find . -delete": "deny", "sudo true": "deny",
	} {
		if got := commandPolicy(root, cmd).Level; got != want {
			t.Errorf("%q: got %s, want %s", cmd, got, want)
		}
	}
	for path, want := range map[string]string{"new.txt": "safe", ".profile": "ask", "escape/new": "ask", "/etc/example": "deny"} {
		if got := filePolicy(root, "tool.write_file", path).Level; got != want {
			t.Errorf("%q: %s", path, got)
		}
	}
	if _, err := toolWriteFile(root, "new.txt", "first", false); err != nil {
		t.Fatal(err)
	}
	if _, err := toolWriteFile(root, "new.txt", "second", false); err == nil {
		t.Fatal("unapproved overwrite")
	}
	if filePolicy(root, "tool.write_file", "new.txt").Level != "ask" {
		t.Fatal("expected overwrite review")
	}
}

func TestApprovalBinding(t *testing.T) {
	root := t.TempDir()
	tickets := approvals{}
	p := map[string]any{"path": "../target"}
	check := func(preview bool) (safetyDecision, error) { return tickets.check(root, "tool.read_file", p, preview) }
	if _, err := check(false); err == nil {
		t.Fatal("missing approval accepted")
	}
	d, err := check(true)
	if err != nil || d.Ticket == "" {
		t.Fatal(d, err)
	}
	p["approval_ticket"] = d.Ticket
	p["path"] = "../other"
	if _, err = check(false); err == nil {
		t.Fatal("changed arguments accepted")
	}
	d, _ = check(true)
	p["approval_ticket"] = d.Ticket
	if _, err = check(false); err != nil {
		t.Fatal(err)
	}
	p["approval_ticket"] = d.Ticket
	if _, err = check(false); err == nil {
		t.Fatal("ticket replay")
	}
	d, _ = check(true)
	p["approval_ticket"] = d.Ticket
	tickets[d.Ticket] = approvalTicket{tickets[d.Ticket].digest, time.Now().Add(-time.Minute)}
	if _, err = check(false); err == nil {
		t.Fatal("expired ticket accepted")
	}
}

func TestBubblewrapWorkspace(t *testing.T) {
	if !canIsolate() {
		t.Skip("bubblewrap unavailable")
	}
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "test.txt"), []byte("ok"), 0600); err != nil {
		t.Fatal(err)
	}
	res, err := toolRunCmd(context.Background(), root, "cat test.txt", 5, false)
	if err != nil || res["stdout"] != "ok" {
		t.Fatalf("safe command: %v %v", res, err)
	}
	if _, err = toolRunCmd(context.Background(), root, "cat ../outside", 5, false); err == nil {
		t.Fatal("external command ran without approval")
	}
	outside := t.TempDir()
	cmd, err := sandboxCommand(root, "printf ok > local", "printf ok > local && ! (printf bad > "+outside+"/probe)", true)
	if err != nil {
		t.Fatal(err)
	}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("reviewed sandbox %v %s", err, out)
	}
	if _, err := os.Stat(filepath.Join(outside, "probe")); !os.IsNotExist(err) {
		t.Fatal("wrote outside workspace")
	}
}

func TestWithoutBubblewrap(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "test.txt"), []byte("ok"), 0600); err != nil {
		t.Fatal(err)
	}
	cmd, err := buildCommand(root, "cat test.txt", "exit 1", false, false)
	if err != nil {
		t.Fatal(err)
	}
	cmd.Dir = root
	if out, err := cmd.Output(); err != nil || string(out) != "ok" {
		t.Fatal(err, string(out))
	}
	for _, raw := range []string{"cat ../private", "python task.py", "sort -o output input", "ls | head", "date -s tomorrow"} {
		if _, err := buildCommand(root, raw, raw, false, false); err == nil {
			t.Errorf("approval missing: %q", raw)
		}
	}
	if _, err := buildCommand(root, "rm --recursive results", "", true, false); err == nil {
		t.Fatal("deny must override approval")
	}
	cmd, err = buildCommand(root, "printf ok", "printf ok", true, false)
	if err != nil {
		t.Fatal(err)
	}
	cmd.Dir = root
	if out, err := cmd.Output(); err != nil || string(out) != "ok" {
		t.Fatal(err, string(out))
	}
}
