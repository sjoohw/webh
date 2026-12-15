package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

// The authenticated browser holds tickets, never the model. Bind a single use
// to the connection, resolved target, workspace and complete tool arguments.
type approvalTicket struct {
	digest  [32]byte
	expires time.Time
}
type approvals map[string]approvalTicket
type safetyDecision struct {
	External bool   `json:"external,omitempty"`
	Level    string `json:"level"`
	Reason   string `json:"reason"`
	Target   string `json:"target,omitempty"`
	Ticket   string `json:"ticket,omitempty"`
}

var simpleCommand = regexp.MustCompile(`^(pwd|ls|cat|head|tail|wc|grep|stat|du|sort|uniq|cut|date|whoami|echo)([ \t]+[a-zA-Z0-9_./:+,@%-]+)*$`)
var dangerousTool = regexp.MustCompile(`(^|[^a-z0-9_])(mkfs[.a-z0-9_-]*|wipefs|shred|dd|fdisk|parted|mkswap|shutdown|reboot|poweroff|halt|sudo|su|doas|chroot|mount|umount|nsenter|unshare|rmdir|unlink)([^a-z0-9_]|$)|(^|[ \t])-delete\b|/dev/(sd[a-z]|nvme|vd[a-z]|mem|kmem|mmcblk)|:\(\)\s*\{`)
var removal = regexp.MustCompile(`(^|[^a-z0-9_])rm([[:space:]]|$)`)
var singleRemoval = regexp.MustCompile(`^rm[ \t]+(--[ \t]+)?[a-zA-Z0-9_][a-zA-Z0-9_./-]*$`)

const bwrap = "/usr/bin/bwrap"

var probeOnce sync.Once
var isolationAvailable bool

// A binary may be present even when user namespaces are disabled by the site.
func canIsolate() bool {
	probeOnce.Do(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		isolationAvailable = exec.CommandContext(ctx, bwrap, "--unshare-all", "--ro-bind", "/", "/", "--", "/bin/true").Run() == nil
	})
	return isolationAvailable
}

var directRead = regexp.MustCompile(`^(pwd|whoami|ls( -[alhtS]+)?|cat|head|tail|wc|grep)( [a-zA-Z0-9_.][a-zA-Z0-9_./-]*)*$`)

func executionPolicy(root, raw string, isolated bool) safetyDecision {
	d := commandPolicy(root, raw)
	if isolated || d.Level == "deny" {
		return d
	}
	if d.Level == "safe" && directRead.MatchString(strings.TrimSpace(raw)) {
		return d
	}
	if d.Level == "safe" {
		d.Level = "ask"
		d.Target = root
	}
	d.Reason = "격리 없음 · 현재 계정 권한으로 작업 폴더 밖의 파일도 읽거나 변경할 수 있습니다. " + d.Reason
	return d
}

func commandPolicy(root, raw string) safetyDecision {
	cmd := strings.TrimSpace(raw)
	flat := strings.ToLower(strings.NewReplacer("'", "", "\"", "", "\\", "").Replace(cmd))
	deny := safetyDecision{Level: "deny", Reason: "위험한 시스템 작업 또는 대량 삭제는 허용되지 않습니다."}
	if cmd == "" || dangerousTool.MatchString(flat) || protectedRoot(root) {
		return deny
	}
	if removal.MatchString(flat) {
		if !singleRemoval.MatchString(cmd) {
			return deny
		}
		parts := strings.Fields(cmd)
		target, err := resolveSafePath(root, parts[len(parts)-1])
		if err != nil || target == root {
			return deny
		}
		return safetyDecision{Level: "ask", Reason: "파일 삭제는 한 번씩 확인해야 합니다.", Target: target}
	}
	review := safetyDecision{Level: "ask", Reason: "셸 실행은 작업 폴더 변경 및 외부 파일 읽기가 가능합니다. 명령을 직접 확인하세요.", Target: root}
	if !simpleCommand.MatchString(cmd) {
		return review
	}
	args := strings.Fields(cmd)
	for _, arg := range args[1:] {
		if strings.HasPrefix(arg, "-") && strings.Contains(arg, "/") {
			return review
		}
		if _, err := resolveSafePath(root, arg); err != nil || filepath.IsAbs(arg) || strings.Contains(arg, "..") {
			return review
		}
	}
	return safetyDecision{Level: "safe"}
}

func protectedRoot(path string) bool {
	if path == "/" {
		return true
	}
	for _, dir := range []string{"/etc", "/dev", "/proc", "/sys", "/boot", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/run"} {
		if isSubpath(dir, path) {
			return true
		}
	}
	return false
}

func filePolicy(root, method, path string) safetyDecision {
	target := path
	if !filepath.IsAbs(path) {
		target = filepath.Join(root, path)
	}
	real, err := resolvePathFollowDangling(filepath.Clean(target))
	if err != nil {
		return safetyDecision{Level: "deny", Reason: err.Error()}
	}
	outside := !isSubpath(root, real)
	if method == "tool.write_file" {
		if protectedRoot(real) || protectedRoot(root) {
			return safetyDecision{Level: "deny", Reason: "시스템 경로 쓰기 차단", Target: real}
		}
		if info, e := os.Stat(real); e == nil && !info.Mode().IsRegular() {
			return safetyDecision{Level: "deny", Reason: "일반 파일만 쓸 수 있습니다.", Target: real}
		}
		if !outside {
			_, e := os.Stat(real)
			if !os.IsNotExist(e) || strings.Contains(real[len(root):], "/.") {
				return safetyDecision{Level: "ask", Reason: "기존 파일 덮어쓰기 또는 숨김 경로 쓰기", Target: real}
			}
		}
	}
	if outside {
		return safetyDecision{Level: "ask", Reason: "작업 폴더 외부 접근", Target: real, External: true}
	}
	return safetyDecision{Level: "safe", Target: real}
}

func guarded(method string) bool {
	switch method {
	case "tool.run_cmd", "tool.read_file", "tool.view_image", "tool.grep_file", "tool.list_dir", "tool.write_file":
		return true
	}
	return false
}

func (tickets approvals) check(root, method string, p map[string]any, preview bool) (safetyDecision, error) {
	d := safetyDecision{Level: "deny", Reason: "지원하지 않는 도구"}
	if guarded(method) {
		if method == "tool.run_cmd" {
			d = executionPolicy(root, getStr(p, "command"), canIsolate())
		} else {
			d = filePolicy(root, method, getStr(p, "path"))
		}
	}
	token := getStr(p, "approval_ticket")
	delete(p, "approval_ticket")
	if d.Level == "deny" {
		return d, errors.New(d.Reason)
	}
	if d.Level == "safe" {
		return d, nil
	}
	data, err := json.Marshal([]any{root, method, p, d.Target, d.Reason})
	if err != nil {
		return d, err
	}
	sum := sha256.Sum256(data)
	now := time.Now()
	if preview {
		for k, v := range tickets {
			if now.After(v.expires) {
				delete(tickets, k)
			}
		}
		if len(tickets) >= 512 {
			return d, errors.New("승인 대기 요청이 너무 많습니다")
		}
		var buf [24]byte
		if _, err := rand.Read(buf[:]); err != nil {
			return d, err
		}
		d.Ticket = hex.EncodeToString(buf[:])
		tickets[d.Ticket] = approvalTicket{sum, now.Add(10 * time.Minute)}
		return d, nil
	}
	t, ok := tickets[token]
	delete(tickets, token)
	if !ok || now.After(t.expires) || t.digest != sum {
		return d, errors.New("사용자의 1회 승인이 필요합니다: " + d.Reason)
	}
	return d, nil
}

// Select the same mode used for approval. Never retry a failed sandbox
// invocation on the host. Direct reads never use a shell or login profiles.
func sandboxCommand(root, raw, script string, reviewed bool) (*exec.Cmd, error) {
	return buildCommand(root, raw, script, reviewed, canIsolate())
}

func buildCommand(root, raw, script string, reviewed, isolated bool) (*exec.Cmd, error) {
	d := executionPolicy(root, raw, isolated)
	if d.Level == "deny" || (d.Level == "ask" && !reviewed) {
		return nil, errors.New(d.Reason)
	}
	if !isolated {
		if reviewed {
			return exec.Command("/bin/bash", "-lc", script), nil
		}
		fields := strings.Fields(raw)
		cmd := exec.Command("/usr/bin/"+fields[0], fields[1:]...)
		cmd.Env = []string{"PATH=/usr/bin:/bin", "LANG=C.UTF-8"}
		return cmd, nil
	}
	args := []string{"--die-with-parent", "--new-session", "--unshare-pid", "--cap-drop", "ALL"}
	if reviewed {
		args = append(args, "--ro-bind", "/", "/", "--bind", root, root, "--dev", "/dev", "--proc", "/proc", "--chdir", root, "--", "/bin/bash", "-lc", script)
		return exec.Command(bwrap, args...), nil
	}
	fields := strings.Fields(raw)
	args = append(args, "--unshare-all", "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64", "--ro-bind", root, root, "--chdir", root, "--", "/usr/bin/"+fields[0])
	args = append(args, fields[1:]...)
	cmd := exec.Command(bwrap, args...)
	cmd.Env = []string{"PATH=/usr/bin", "LANG=C.UTF-8"}
	return cmd, nil
}
