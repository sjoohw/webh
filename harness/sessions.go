package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

const (
	defaultSessionFileName = "sessions.json"
	maxSessionStateBytes   = 64 * 1024 * 1024 // 64 MB safety guard
	minDiskHeadroomBytes   = 64 * 1024        // 64 KB extra headroom beyond payload
)

func formatBytesHuman(b uint64) string {
	const (
		kb = 1024
		mb = 1024 * kb
		gb = 1024 * mb
	)
	switch {
	case b >= gb:
		return fmt.Sprintf("%.2f GB", float64(b)/float64(gb))
	case b >= mb:
		return fmt.Sprintf("%.1f MB", float64(b)/float64(mb))
	case b >= kb:
		return fmt.Sprintf("%.1f KB", float64(b)/float64(kb))
	default:
		return fmt.Sprintf("%d B", b)
	}
}

func formatStorageError(action, targetPath string, err error) error {
	if err == nil {
		return nil
	}
	if isDiskFullError(err) {
		return fmt.Errorf(
			"[DISK_FULL] %s 실패 — 저장 경로(%s)의 디스크 용량 또는 계정 Quota가 부족합니다. 설정에서 대화 저장 위치를 여유 공간이 있는 경로로 변경하거나 불필요한 파일을 정리해 주세요. (%v)",
			action,
			targetPath,
			err,
		)
	}
	if os.IsPermission(err) {
		return fmt.Errorf(
			"[PERMISSION] %s 실패 — 저장 경로(%s)에 쓰기 권한이 없습니다. 다른 경로를 선택해 주세요. (%v)",
			action,
			targetPath,
			err,
		)
	}
	return fmt.Errorf("%s 실패 (%s): %w", action, targetPath, err)
}

func expandUserStoragePath(raw string) (string, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return "", nil
	}
	if len(s) > 512 || strings.ContainsAny(s, "\r\n\x00") {
		return "", errors.New("유효하지 않은 저장 경로 형식입니다")
	}
	if s == "~" || strings.HasPrefix(s, "~/") || strings.HasPrefix(s, "~\\") {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", fmt.Errorf("홈 디렉토리 확인 실패: %w", err)
		}
		if s == "~" {
			s = home
		} else {
			s = filepath.Join(home, s[2:])
		}
	}
	if !filepath.IsAbs(s) {
		return "", errors.New("대화 저장 위치는 절대 경로(또는 ~/...)로 입력해 주세요")
	}
	return filepath.Clean(s), nil
}

func defaultSessionStorageDir() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".agent-harness", "sessions"), nil
}

func resolveSessionStoragePaths(overrideRaw string) (dirPath, filePath string, isDefault bool, err error) {
	raw := strings.TrimSpace(overrideRaw)
	if raw == "" {
		cfg, _, cfgErr := loadUserConfig()
		if cfgErr == nil {
			raw = strings.TrimSpace(cfg.SessionStorageDir)
		}
	}
	if raw == "" {
		defDir, defErr := defaultSessionStorageDir()
		if defErr != nil {
			return "", "", true, defErr
		}
		return defDir, filepath.Join(defDir, defaultSessionFileName), true, nil
	}
	expanded, expErr := expandUserStoragePath(raw)
	if expErr != nil {
		return "", "", false, expErr
	}
	if strings.HasSuffix(strings.ToLower(expanded), ".json") {
		return filepath.Dir(expanded), expanded, false, nil
	}
	return expanded, filepath.Join(expanded, defaultSessionFileName), false, nil
}

func inspectStorageDiskSpace(rawDir string) (map[string]any, error) {
	dirPath, filePath, isDefault, err := resolveSessionStoragePaths(rawDir)
	if err != nil {
		return nil, err
	}
	disk, _ := getDiskSpace(dirPath)
	dirExists := false
	if st, statErr := os.Stat(dirPath); statErr == nil && st.IsDir() {
		dirExists = true
	}
	var fileSize int64
	if st, statErr := os.Stat(filePath); statErr == nil && !st.IsDir() {
		fileSize = st.Size()
	}
	return map[string]any{
		"dir":        dirPath,
		"file_path":  filePath,
		"is_default": isDefault,
		"dir_exists": dirExists,
		"file_bytes": fileSize,
		"disk":       disk,
	}, nil
}

func loadSessionState(overrideDir string) (map[string]any, error) {
	dirPath, filePath, isDefault, err := resolveSessionStoragePaths(overrideDir)
	if err != nil {
		return nil, err
	}
	disk, _ := getDiskSpace(dirPath)
	raw, err := os.ReadFile(filePath)
	if err != nil {
		if os.IsNotExist(err) {
			return map[string]any{
				"exists":     false,
				"dir":        dirPath,
				"path":       filePath,
				"is_default": isDefault,
				"size_bytes": 0,
				"disk":       disk,
			}, nil
		}
		return nil, formatStorageError("대화 세션 읽기", filePath, err)
	}
	var parsed map[string]any
	if jsonErr := json.Unmarshal(raw, &parsed); jsonErr != nil {
		// Corrupted or truncated JSON (e.g. previous OS disk-full crash) -> report cleanly without crashing WebUI
		return map[string]any{
			"exists":       false,
			"corrupted":    true,
			"error_detail": fmt.Sprintf("저장된 세션 파일(%s)이 손상되어 불러오지 못했습니다: %v", filePath, jsonErr),
			"dir":          dirPath,
			"path":         filePath,
			"is_default":   isDefault,
			"size_bytes":   len(raw),
			"disk":         disk,
		}, nil
	}
	return map[string]any{
		"exists":     true,
		"data":       parsed,
		"dir":        dirPath,
		"path":       filePath,
		"is_default": isDefault,
		"size_bytes": len(raw),
		"disk":       disk,
	}, nil
}

func saveSessionState(data any, overrideDir string) (map[string]any, error) {
	if data == nil {
		return nil, errors.New("저장할 세션 데이터가 비어 있습니다")
	}
	dirPath, filePath, isDefault, err := resolveSessionStoragePaths(overrideDir)
	if err != nil {
		return nil, err
	}
	raw, err := json.Marshal(data)
	if err != nil {
		return nil, fmt.Errorf("세션 JSON 직렬화 실패: %w", err)
	}
	if len(raw) > maxSessionStateBytes {
		return nil, fmt.Errorf(
			"[SIZE_LIMIT] 대화 세션 크기(%s)가 최대 저장 한도(%s)를 초과했습니다. 오래된 세션을 정리해 주세요.",
			formatBytesHuman(uint64(len(raw))),
			formatBytesHuman(uint64(maxSessionStateBytes)),
		)
	}

	// Pre-flight disk space check before attempting mkdir/write so full quota gives instant clear error
	if diskBefore, dErr := getDiskSpace(dirPath); dErr == nil && diskBefore.Available {
		needed := uint64(len(raw)) + minDiskHeadroomBytes
		if diskBefore.AvailBytes < needed {
			return nil, fmt.Errorf(
				"[DISK_FULL] 저장 경로(%s)의 남은 용량이 부족합니다 (남은 용량: %s, 필요: %s). 설정에서 대화 저장 위치를 여유 공간이 있는 경로로 변경하거나 파일을 정리해 주세요.",
				dirPath,
				formatBytesHuman(diskBefore.AvailBytes),
				formatBytesHuman(needed),
			)
		}
	}

	if err := os.MkdirAll(dirPath, 0o700); err != nil {
		return nil, formatStorageError("대화 저장 폴더 생성", dirPath, err)
	}

	tmpPath := filePath + ".tmp"
	if err := os.WriteFile(tmpPath, raw, 0o600); err != nil {
		_ = os.Remove(tmpPath)
		return nil, formatStorageError("대화 세션 저장", filePath, err)
	}
	if err := os.Rename(tmpPath, filePath); err != nil {
		_ = os.Remove(tmpPath)
		return nil, formatStorageError("대화 세션 반영", filePath, err)
	}

	diskAfter, _ := getDiskSpace(dirPath)
	return map[string]any{
		"saved":      true,
		"dir":        dirPath,
		"path":       filePath,
		"is_default": isDefault,
		"size_bytes": len(raw),
		"disk":       diskAfter,
	}, nil
}
