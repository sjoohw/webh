package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

const maxPersonalAgentsMdBytes = 32 * 1024 // 32 KB

func personalAgentsMdPath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	dir := filepath.Join(home, ".agent-harness")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", formatStorageError("개인 설정 폴더 생성", dir, err)
	}
	return filepath.Join(dir, "AGENTS.md"), nil
}

func loadPersonalAgentsMd() (map[string]any, error) {
	p, err := personalAgentsMdPath()
	if err != nil {
		return nil, err
	}
	raw, err := os.ReadFile(p)
	if err != nil {
		if os.IsNotExist(err) {
			return map[string]any{
				"exists":     false,
				"content":    "",
				"path":       p,
				"size_bytes": 0,
			}, nil
		}
		return nil, formatStorageError("개인 AGENTS.md 읽기", p, err)
	}
	text := string(raw)
	return map[string]any{
		"exists":     true,
		"content":    text,
		"path":       p,
		"size_bytes": len(raw),
	}, nil
}

func savePersonalAgentsMd(content string) (map[string]any, error) {
	p, err := personalAgentsMdPath()
	if err != nil {
		return nil, err
	}
	if strings.TrimSpace(content) == "" {
		if rmErr := os.Remove(p); rmErr != nil && !os.IsNotExist(rmErr) {
			return nil, formatStorageError("개인 AGENTS.md 삭제", p, rmErr)
		}
		return map[string]any{
			"saved":      true,
			"exists":     false,
			"content":    "",
			"path":       p,
			"size_bytes": 0,
		}, nil
	}
	raw := []byte(content)
	if len(raw) > maxPersonalAgentsMdBytes {
		return nil, fmt.Errorf(
			"개인 AGENTS.md 크기(%s)가 최대 제한(%s)을 초과했습니다.",
			formatBytesHuman(uint64(len(raw))),
			formatBytesHuman(uint64(maxPersonalAgentsMdBytes)),
		)
	}
	dir := filepath.Dir(p)
	if disk, dErr := getDiskSpace(dir); dErr == nil && disk.Available {
		needed := uint64(len(raw)) + 8*1024
		if disk.AvailBytes < needed {
			return nil, fmt.Errorf(
				"[DISK_FULL] %s 저장 실패 — 남은 용량이 부족합니다 (남은 용량: %s).",
				p,
				formatBytesHuman(disk.AvailBytes),
			)
		}
	}
	tmp := p + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		_ = os.Remove(tmp)
		return nil, formatStorageError("개인 AGENTS.md 저장", p, err)
	}
	if err := os.Rename(tmp, p); err != nil {
		_ = os.Remove(tmp)
		return nil, formatStorageError("개인 AGENTS.md 반영", p, err)
	}
	return map[string]any{
		"saved":      true,
		"exists":     true,
		"content":    content,
		"path":       p,
		"size_bytes": len(raw),
	}, nil
}
