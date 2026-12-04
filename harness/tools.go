package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

const (
	maxReadBytes    = 2 * 1024 * 1024 // 2 MB
	maxCmdOutBytes  = 256 * 1024      // 256 KB
	maxSymlinkDepth = 40
)

// resolveSafePath resolves symlinks (including dangling symlinks) and guarantees
// the resolved target stays strictly within workspaceRoot.
func resolveSafePath(workspaceRoot, relPath string) (string, error) {
	if strings.TrimSpace(workspaceRoot) == "" {
		return "", errors.New("workspace_path가 설정되지 않았습니다")
	}

	absRoot, err := filepath.Abs(workspaceRoot)
	if err != nil {
		return "", err
	}
	realRoot, err := filepath.EvalSymlinks(absRoot)
	if err != nil {
		return "", fmt.Errorf("유효하지 않은 workspace_path (%s): %w", absRoot, err)
	}

	cleanRel := filepath.Clean(relPath)
	var candidate string
	if filepath.IsAbs(cleanRel) {
		candidate = cleanRel
	} else {
		candidate = filepath.Join(realRoot, cleanRel)
	}

	resolved, err := resolvePathFollowDangling(candidate)
	if err != nil {
		return "", err
	}
	if !isSubpath(realRoot, resolved) {
		return "", fmt.Errorf("보안 차단: workspace_path(%s) 외부 경로 접근 불가", realRoot)
	}
	return resolved, nil
}

// resolvePathFollowDangling resolves existing paths and dangling/chained symlinks
// so a symlink pointing to a non-existent path outside workspaceRoot cannot bypass checks.
func resolvePathFollowDangling(target string) (string, error) {
	curTarget := filepath.Clean(target)
	for depth := 0; depth < maxSymlinkDepth; depth++ {
		if realTarget, err := filepath.EvalSymlinks(curTarget); err == nil {
			return realTarget, nil
		}

		// Walk up to detect either a dangling symlink component or the deepest existing ancestor.
		cur := curTarget
		var tail []string
		rewritten := false

		for {
			if fi, lerr := os.Lstat(cur); lerr == nil {
				if fi.Mode()&os.ModeSymlink != 0 {
					linkDest, err := os.Readlink(cur)
					if err != nil {
						return "", err
					}
					if !filepath.IsAbs(linkDest) {
						linkDest = filepath.Join(filepath.Dir(cur), linkDest)
					}
					parts := append([]string{filepath.Clean(linkDest)}, tail...)
					curTarget = filepath.Clean(filepath.Join(parts...))
					rewritten = true
					break
				}
				// Existing non-symlink ancestor found; resolve it and re-attach remaining tail.
				realAncestor, err := filepath.EvalSymlinks(cur)
				if err != nil {
					return "", err
				}
				parts := append([]string{realAncestor}, tail...)
				return filepath.Clean(filepath.Join(parts...)), nil
			}

			parent := filepath.Dir(cur)
			if parent == cur {
				return "", errors.New("상위 경로를 해석할 수 없습니다")
			}
			tail = append([]string{filepath.Base(cur)}, tail...)
			cur = parent
		}

		if !rewritten {
			break
		}
	}
	return "", errors.New("심볼릭 링크 순환 또는 최대 해석 깊이를 초과했습니다")
}

func isSubpath(root, target string) bool {
	rel, err := filepath.Rel(root, target)
	if err != nil {
		return false
	}
	if rel == "." {
		return true
	}
	return rel != ".." && !strings.HasPrefix(rel, ".."+string(os.PathSeparator))
}

func toolReadFile(workspaceRoot, relPath string) (map[string]any, error) {
	safePath, err := resolveSafePath(workspaceRoot, relPath)
	if err != nil {
		return nil, err
	}
	info, err := os.Stat(safePath)
	if err != nil {
		return nil, err
	}
	if info.IsDir() {
		return nil, errors.New("디렉토리는 read_file로 읽을 수 없습니다 (list_dir을 사용하세요)")
	}
	data, err := os.ReadFile(safePath)
	if err != nil {
		return nil, err
	}
	truncated := false
	if len(data) > maxReadBytes {
		data = data[:maxReadBytes]
		truncated = true
	}
	return map[string]any{
		"path":      safePath,
		"size":      info.Size(),
		"truncated": truncated,
		"content":   string(data),
	}, nil
}

func toolWriteFile(workspaceRoot, relPath, content string) (map[string]any, error) {
	safePath, err := resolveSafePath(workspaceRoot, relPath)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Dir(safePath), 0o755); err != nil {
		return nil, err
	}
	if err := os.WriteFile(safePath, []byte(content), 0o644); err != nil {
		return nil, err
	}
	return map[string]any{
		"path":          safePath,
		"bytes_written": len(content),
	}, nil
}

func toolListDir(workspaceRoot, relPath string) (map[string]any, error) {
	if strings.TrimSpace(relPath) == "" {
		relPath = "."
	}
	safePath, err := resolveSafePath(workspaceRoot, relPath)
	if err != nil {
		return nil, err
	}
	entries, err := os.ReadDir(safePath)
	if err != nil {
		return nil, err
	}
	items := make([]map[string]any, 0, len(entries))
	for _, e := range entries {
		var sz int64
		if info, err := e.Info(); err == nil {
			sz = info.Size()
		}
		items = append(items, map[string]any{
			"name":   e.Name(),
			"is_dir": e.IsDir(),
			"size":   sz,
		})
	}
	return map[string]any{
		"path":  safePath,
		"items": items,
	}, nil
}

func toolOpenGedit(workspaceRoot, relPath string) (map[string]any, error) {
	if strings.TrimSpace(relPath) == "" {
		return nil, errors.New("열 파일 경로가 비어 있습니다")
	}
	safePath, err := resolveSafePath(workspaceRoot, relPath)
	if err != nil {
		return nil, err
	}
	info, err := os.Stat(safePath)
	if err != nil {
		return nil, err
	}
	if info.IsDir() {
		return nil, errors.New("디렉토리는 gedit으로 열 수 없습니다")
	}
	if strings.TrimSpace(os.Getenv("DISPLAY")) == "" && strings.TrimSpace(os.Getenv("WAYLAND_DISPLAY")) == "" {
		return nil, errors.New("GUI 디스플레이(DISPLAY)가 설정되지 않아 gedit을 실행할 수 없습니다")
	}
	geditPath, err := exec.LookPath("gedit")
	if err != nil {
		return nil, errors.New("시스템에서 gedit 명령어를 찾을 수 없습니다")
	}

	cmd := exec.Command(geditPath, "--", safePath)
	cmd.Dir = filepath.Dir(safePath)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("gedit 실행 실패: %w", err)
	}
	pid := 0
	if cmd.Process != nil {
		pid = cmd.Process.Pid
	}
	go func() { _ = cmd.Wait() }()

	return map[string]any{
		"opened": true,
		"path":   safePath,
		"pid":    pid,
	}, nil
}

type limitedBuffer struct {
	buf       bytes.Buffer
	limit     int
	truncated bool
}

func (l *limitedBuffer) Write(p []byte) (int, error) {
	origLen := len(p)
	remain := l.limit - l.buf.Len()
	if remain <= 0 {
		l.truncated = true
		return origLen, nil
	}
	if len(p) > remain {
		l.buf.Write(p[:remain])
		l.truncated = true
	} else {
		l.buf.Write(p)
	}
	return origLen, nil
}

func toolRunCmd(parentCtx context.Context, workspaceRoot, command string, timeoutSec int) (map[string]any, error) {
	if strings.TrimSpace(command) == "" {
		return nil, errors.New("실행할 명령어가 비어 있습니다")
	}
	realRoot, err := resolveSafePath(workspaceRoot, ".")
	if err != nil {
		return nil, err
	}
	if timeoutSec <= 0 {
		timeoutSec = 60
	}
	if timeoutSec > 600 {
		timeoutSec = 600
	}

	ctx, cancel := context.WithTimeout(parentCtx, time.Duration(timeoutSec)*time.Second)
	defer cancel()

	// Run via login shell so user EDA environment variables (.bashrc / modules) are inherited
	cmd := exec.Command("bash", "-lc", command)
	cmd.Dir = realRoot
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	stdout := &limitedBuffer{limit: maxCmdOutBytes}
	stderr := &limitedBuffer{limit: maxCmdOutBytes}
	cmd.Stdout = stdout
	cmd.Stderr = stderr

	if err := cmd.Start(); err != nil {
		return nil, err
	}

	done := make(chan error, 1)
	go func() {
		done <- cmd.Wait()
	}()

	timedOut := false
	cancelled := false
	var runErr error
	select {
	case runErr = <-done:
	case <-ctx.Done():
		if errors.Is(parentCtx.Err(), context.Canceled) {
			cancelled = true
		} else {
			timedOut = true
		}
		if cmd.Process != nil {
			_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGTERM)
			select {
			case runErr = <-done:
			case <-time.After(300 * time.Millisecond):
				_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
				runErr = <-done
			}
		} else {
			runErr = <-done
		}
	}

	exitCode := 0
	if runErr != nil {
		if exitErr, ok := runErr.(*exec.ExitError); ok {
			exitCode = exitErr.ExitCode()
		} else {
			exitCode = -1
		}
	}

	return map[string]any{
		"exit_code": exitCode,
		"timed_out": timedOut,
		"cancelled": cancelled,
		"stdout":    stdout.buf.String(),
		"stderr":    stderr.buf.String(),
		"truncated": stdout.truncated || stderr.truncated,
	}, nil
}
