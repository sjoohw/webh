package main

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
)

const (
	maxReadBytes      = 2 * 1024 * 1024 // 2 MB (UI full file preview)
	maxLLMReadBytes   = 32 * 1024       // 32 KB safe default cap for LLM read_file
	maxLLMRangeBytes  = 48 * 1024       // 48 KB cap for explicit start/end/tail range
	maxLLMRangeLines  = 400
	defaultHeadLines  = 120
	defaultTailLines  = 120
	maxGrepMatchesCap = 100
	maxGrepLineChars  = 500
	maxCmdOutBytes    = 256 * 1024 // 256 KB
	maxSymlinkDepth   = 40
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

func formatNumberedLines(lines []string, firstLineNo int, maxBytes int) (string, int, bool) {
	var b strings.Builder
	included := 0
	truncated := false
	for i, ln := range lines {
		entry := fmt.Sprintf("%d: %s", firstLineNo+i, ln)
		if i > 0 {
			entry = "\n" + entry
		}
		if b.Len()+len(entry) > maxBytes {
			truncated = true
			break
		}
		b.WriteString(entry)
		included++
	}
	return b.String(), included, truncated
}

func toolReadFile(workspaceRoot, relPath string, startLine, endLine, tailLines int, full bool) (map[string]any, error) {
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

	// Full preview mode for WebUI file viewer modal (up to 2 MB)
	if full {
		f, err := os.Open(safePath)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		data, err := io.ReadAll(io.LimitReader(f, maxReadBytes+1))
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

	// Stream line-by-line so even huge (>50MB) .lis files never OOM or blow LLM context
	f, err := os.Open(safePath)
	if err != nil {
		return nil, err
	}
	defer f.Close()

	br := bufio.NewReaderSize(f, 64*1024)
	hasRange := startLine > 0 || endLine > 0
	if tailLines > 0 {
		if tailLines > maxLLMRangeLines {
			tailLines = maxLLMRangeLines
		}
		ring := make([]string, 0, tailLines)
		totalLines := 0
		for {
			line, rerr := br.ReadString('\n')
			if len(line) > 0 {
				totalLines++
				clean := strings.TrimRight(line, "\r\n")
				if len(ring) < tailLines {
					ring = append(ring, clean)
				} else {
					copy(ring, ring[1:])
					ring[len(ring)-1] = clean
				}
			}
			if rerr != nil {
				break
			}
		}
		firstNo := totalLines - len(ring) + 1
		if firstNo < 1 {
			firstNo = 1
		}
		content, inc, cut := formatNumberedLines(ring, firstNo, maxLLMRangeBytes)
		return map[string]any{
			"path":        safePath,
			"size":        info.Size(),
			"total_lines": totalLines,
			"start_line":  firstNo,
			"end_line":    firstNo + inc - 1,
			"truncated":   cut || firstNo > 1,
			"content":     content,
		}, nil
	}

	if hasRange {
		if startLine < 1 {
			startLine = 1
		}
		if endLine <= 0 || endLine < startLine {
			endLine = startLine + maxLLMRangeLines - 1
		}
		if endLine-startLine+1 > maxLLMRangeLines {
			endLine = startLine + maxLLMRangeLines - 1
		}
		selected := make([]string, 0, endLine-startLine+1)
		totalLines := 0
		for {
			line, rerr := br.ReadString('\n')
			if len(line) > 0 {
				totalLines++
				if totalLines >= startLine && totalLines <= endLine {
					selected = append(selected, strings.TrimRight(line, "\r\n"))
				}
			}
			if rerr != nil {
				break
			}
		}
		content, inc, cut := formatNumberedLines(selected, startLine, maxLLMRangeBytes)
		actualEnd := startLine + inc - 1
		if inc == 0 {
			actualEnd = startLine - 1
		}
		return map[string]any{
			"path":        safePath,
			"size":        info.Size(),
			"total_lines": totalLines,
			"start_line":  startLine,
			"end_line":    actualEnd,
			"truncated":   cut || actualEnd < totalLines,
			"content":     content,
		}, nil
	}

	// Default LLM read without range: return entire file if small (<=250 lines & <=32KB),
	// otherwise return safe head (120 lines) + tail (120 lines) preview + grep/range hint.
	head := make([]string, 0, defaultHeadLines+defaultTailLines+10)
	tailRing := make([]string, 0, defaultTailLines)
	totalLines := 0
	totalBytes := 0
	exceeded := false

	for {
		line, rerr := br.ReadString('\n')
		if len(line) > 0 {
			totalLines++
			clean := strings.TrimRight(line, "\r\n")
			totalBytes += len(clean) + 1
			if !exceeded && totalLines <= defaultHeadLines+defaultTailLines && totalBytes <= maxLLMReadBytes {
				head = append(head, clean)
			} else {
				exceeded = true
			}
			if len(tailRing) < defaultTailLines {
				tailRing = append(tailRing, clean)
			} else {
				copy(tailRing, tailRing[1:])
				tailRing[len(tailRing)-1] = clean
			}
		}
		if rerr != nil {
			break
		}
	}

	if !exceeded {
		content, _, _ := formatNumberedLines(head, 1, maxLLMReadBytes)
		return map[string]any{
			"path":        safePath,
			"size":        info.Size(),
			"total_lines": totalLines,
			"start_line":  1,
			"end_line":    totalLines,
			"truncated":   false,
			"content":     content,
		}, nil
	}

	headSlice := head
	if len(headSlice) > defaultHeadLines {
		headSlice = headSlice[:defaultHeadLines]
	}
	headText, headInc, _ := formatNumberedLines(headSlice, 1, maxLLMReadBytes/2)
	tailFirst := totalLines - len(tailRing) + 1
	if tailFirst <= headInc {
		tailFirst = headInc + 1
		skip := tailFirst - (totalLines - len(tailRing) + 1)
		if skip > 0 && skip < len(tailRing) {
			tailRing = tailRing[skip:]
		}
	}
	tailText, _, _ := formatNumberedLines(tailRing, tailFirst, maxLLMReadBytes/2)
	omitted := tailFirst - headInc - 1
	if omitted < 0 {
		omitted = 0
	}
	combined := fmt.Sprintf(
		"%s\n\n... [%d lines omitted (total %d lines, %d bytes) — use grep_file(path, pattern) or read_file(path, start_line, end_line / tail_lines) to inspect specific sections] ...\n\n%s",
		headText, omitted, totalLines, info.Size(), tailText,
	)
	return map[string]any{
		"path":        safePath,
		"size":        info.Size(),
		"total_lines": totalLines,
		"truncated":   true,
		"hint":        "파일이 커서 앞/끝 일부만 표시했습니다. grep_file로 키워드 줄 번호를 찾은 뒤 read_file(start_line, end_line) 또는 tail_lines로 필요한 구간만 읽으세요.",
		"content":     combined,
	}, nil
}

func truncateLineForGrep(s string) string {
	if len(s) <= maxGrepLineChars {
		return s
	}
	return s[:maxGrepLineChars] + "...(truncated)"
}

func toolGrepFile(workspaceRoot, relPath, pattern string, ignoreCase bool, contextLines, maxMatches int) (map[string]any, error) {
	if strings.TrimSpace(pattern) == "" {
		return nil, errors.New("검색할 pattern이 비어 있습니다")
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
		return nil, errors.New("디렉토리는 grep_file로 검색할 수 없습니다")
	}
	if contextLines < 0 {
		contextLines = 0
	}
	if contextLines > 5 {
		contextLines = 5
	}
	if maxMatches <= 0 {
		maxMatches = 40
	}
	if maxMatches > maxGrepMatchesCap {
		maxMatches = maxGrepMatchesCap
	}

	expr := pattern
	if ignoreCase {
		expr = "(?i)" + expr
	}
	re, err := regexp.Compile(expr)
	if err != nil {
		// Fall back to literal match if user/LLM passed unescaped regex metachars like "**error**"
		escaped := regexp.QuoteMeta(pattern)
		if ignoreCase {
			escaped = "(?i)" + escaped
		}
		re = regexp.MustCompile(escaped)
	}

	f, err := os.Open(safePath)
	if err != nil {
		return nil, err
	}
	defer f.Close()

	type pendingMatch struct {
		lineNo int
		text   string
		before []string
		after  []string
		need   int
	}

	br := bufio.NewReaderSize(f, 64*1024)
	prevBuf := make([]string, 0, contextLines)
	results := make([]*pendingMatch, 0)
	totalLines := 0
	totalMatchCount := 0
	truncated := false

	for {
		line, rerr := br.ReadString('\n')
		if len(line) > 0 {
			totalLines++
			clean := truncateLineForGrep(strings.TrimRight(line, "\r\n"))

			for _, pm := range results {
				if pm.need > 0 {
					pm.after = append(pm.after, fmt.Sprintf("%d: %s", totalLines, clean))
					pm.need--
				}
			}

			if re.MatchString(clean) {
				totalMatchCount++
				if len(results) < maxMatches {
					bef := make([]string, len(prevBuf))
					copy(bef, prevBuf)
					results = append(results, &pendingMatch{
						lineNo: totalLines,
						text:   fmt.Sprintf("%d: %s", totalLines, clean),
						before: bef,
						after:  make([]string, 0, contextLines),
						need:   contextLines,
					})
				} else {
					truncated = true
				}
			}

			if contextLines > 0 {
				entry := fmt.Sprintf("%d: %s", totalLines, clean)
				if len(prevBuf) < contextLines {
					prevBuf = append(prevBuf, entry)
				} else {
					copy(prevBuf, prevBuf[1:])
					prevBuf[len(prevBuf)-1] = entry
				}
			}
		}
		if rerr != nil {
			break
		}
	}

	outMatches := make([]map[string]any, 0, len(results))
	for _, pm := range results {
		item := map[string]any{
			"line": pm.lineNo,
			"text": pm.text,
		}
		if len(pm.before) > 0 {
			item["before"] = pm.before
		}
		if len(pm.after) > 0 {
			item["after"] = pm.after
		}
		outMatches = append(outMatches, item)
	}

	return map[string]any{
		"path":        safePath,
		"pattern":     pattern,
		"total_lines": totalLines,
		"match_count": totalMatchCount,
		"shown_count": len(outMatches),
		"truncated":   truncated,
		"matches":     outMatches,
	}, nil
}

func toolWriteFile(workspaceRoot, relPath, content string, reviewed bool) (map[string]any, error) {
	safePath, err := resolveSafePath(workspaceRoot, relPath)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Dir(safePath), 0o755); err != nil {
		return nil, err
	}
	flags := os.O_WRONLY | os.O_CREATE | syscall.O_NOFOLLOW
	if reviewed {
		flags |= os.O_TRUNC
	} else {
		flags |= os.O_EXCL
	}
	f, err := os.OpenFile(safePath, flags, 0644)
	if err != nil {
		return nil, err
	}
	_, err = f.WriteString(content)
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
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

func cleanNotifyText(s string, maxLen int) string {
	cleaned := strings.Join(strings.Fields(strings.TrimSpace(s)), " ")
	runes := []rune(cleaned)
	if len(runes) > maxLen {
		return string(runes[:maxLen]) + "…"
	}
	return cleaned
}

// toolDesktopNotify sends a native Linux desktop notification (notify-send / zenity)
// so notifications work over plain HTTP intranet URLs and even when the browser is minimized.
func toolDesktopNotify(title, body string, urgent bool) (map[string]any, error) {
	if strings.TrimSpace(os.Getenv("DISPLAY")) == "" && strings.TrimSpace(os.Getenv("WAYLAND_DISPLAY")) == "" {
		return map[string]any{"sent": false, "reason": "no_display"}, nil
	}
	t := cleanNotifyText(title, 120)
	if t == "" {
		t = "SPICEmate"
	}
	b := cleanNotifyText(body, 280)

	if notifyPath, err := exec.LookPath("notify-send"); err == nil {
		urgency := "normal"
		expireMs := "6000"
		if urgent {
			urgency = "critical"
			expireMs = "10000"
		}
		go func() {
			ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, notifyPath, "-a", "SPICEmate", "-u", urgency, "-t", expireMs, "--", t, b)
			_ = cmd.Run()
		}()
		return map[string]any{"sent": true, "backend": "notify-send"}, nil
	}

	if zenityPath, err := exec.LookPath("zenity"); err == nil {
		text := t
		if b != "" {
			text = t + "\n" + b
		}
		go func() {
			ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, zenityPath, "--notification", "--text="+text)
			_ = cmd.Run()
		}()
		return map[string]any{"sent": true, "backend": "zenity"}, nil
	}

	return map[string]any{"sent": false, "reason": "no_notifier"}, nil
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

func toolRunCmd(parentCtx context.Context, workspaceRoot, command string, timeoutSec int, reviewed bool) (map[string]any, error) {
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

	// Run via login shell so user EDA environment variables (.bashrc / modules) are inherited.
	// If LSF tools (bjobs) are not yet in PATH (common in non-login GUI launches or csh/tcsh setups),
	// quietly source standard/user env scripts before executing the command.
	const lsfEnvPrelude = `if ! command -v bjobs >/dev/null 2>&1; then for _wh_f in "$HOME/.agent-harness/env.sh" "${LSF_ENVDIR:+$LSF_ENVDIR/profile.lsf}" /etc/profile.d/*lsf*.sh; do [ -n "$_wh_f" ] && [ -r "$_wh_f" ] && . "$_wh_f" >/dev/null 2>&1 || true; done; fi` + "\n"
	cmd, err := sandboxCommand(realRoot, command, lsfEnvPrelude+command, reviewed)
	if err != nil {
		return nil, err
	}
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
