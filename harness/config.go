package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
)

// UserConfig stores per-user personal settings in ~/.agent-harness/config.json (chmod 600).
type UserConfig struct {
	KnoxID            string `json:"knox_id"`
	DefaultWorkspace  string `json:"default_workspace,omitempty"`
	SessionStorageDir string `json:"session_storage_dir,omitempty"`
}

func buildUserConfigMap(cfg UserConfig, cfgPath string) map[string]any {
	dirPath, filePath, isDefault, err := resolveSessionStoragePaths(cfg.SessionStorageDir)
	var disk DiskSpaceInfo
	if err == nil && dirPath != "" {
		disk, _ = getDiskSpace(dirPath)
	}
	return map[string]any{
		"knox_id":               cfg.KnoxID,
		"default_workspace":     cfg.DefaultWorkspace,
		"session_storage_dir":   cfg.SessionStorageDir,
		"effective_session_dir": dirPath,
		"session_file_path":     filePath,
		"session_is_default":    isDefault,
		"disk":                  disk,
		"path":                  cfgPath,
	}
}

func userConfigPath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	dir := filepath.Join(home, ".agent-harness")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", err
	}
	return filepath.Join(dir, "config.json"), nil
}

func loadUserConfig() (UserConfig, string, error) {
	p, err := userConfigPath()
	if err != nil {
		return UserConfig{}, "", err
	}
	data, err := os.ReadFile(p)
	if err != nil {
		if os.IsNotExist(err) {
			return UserConfig{}, p, nil
		}
		return UserConfig{}, p, err
	}
	var cfg UserConfig
	if err := json.Unmarshal(data, &cfg); err != nil {
		return UserConfig{}, p, err
	}
	cfg.KnoxID = strings.TrimSpace(cfg.KnoxID)
	cfg.DefaultWorkspace = strings.TrimSpace(cfg.DefaultWorkspace)
	cfg.SessionStorageDir = strings.TrimSpace(cfg.SessionStorageDir)
	return cfg, p, nil
}

func saveUserConfig(params map[string]any) (map[string]any, error) {
	cur, p, err := loadUserConfig()
	if err != nil {
		// If corrupted, start clean while keeping the target path
		cur = UserConfig{}
		if p == "" {
			p, err = userConfigPath()
			if err != nil {
				return nil, err
			}
		}
	}

	if params != nil {
		if v, ok := params["knox_id"]; ok {
			if s, ok := v.(string); ok {
				s = strings.TrimSpace(s)
				if len(s) > 128 || strings.ContainsAny(s, "\r\n") {
					return nil, errors.New("유효하지 않은 KNOX ID 형식입니다")
				}
				cur.KnoxID = s
			}
		}
		if v, ok := params["default_workspace"]; ok {
			if s, ok := v.(string); ok {
				cur.DefaultWorkspace = strings.TrimSpace(s)
			}
		}
		if v, ok := params["session_storage_dir"]; ok {
			if s, ok := v.(string); ok {
				trimmed := strings.TrimSpace(s)
				if trimmed == "" {
					cur.SessionStorageDir = ""
				} else {
					expanded, expErr := expandUserStoragePath(trimmed)
					if expErr != nil {
						return nil, expErr
					}
					targetDir := expanded
					if strings.HasSuffix(strings.ToLower(expanded), ".json") {
						targetDir = filepath.Dir(expanded)
					}
					if err := os.MkdirAll(targetDir, 0o700); err != nil {
						return nil, formatStorageError("대화 저장 위치 생성", targetDir, err)
					}
					cur.SessionStorageDir = expanded
				}
			}
		}
	}

	raw, err := json.MarshalIndent(cur, "", "  ")
	if err != nil {
		return nil, err
	}
	raw = append(raw, '\n')

	tmp := p + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		_ = os.Remove(tmp)
		return nil, formatStorageError("개인 설정 저장", p, err)
	}
	if err := os.Rename(tmp, p); err != nil {
		_ = os.Remove(tmp)
		return nil, formatStorageError("개인 설정 반영", p, err)
	}
	return buildUserConfigMap(cur, p), nil
}
