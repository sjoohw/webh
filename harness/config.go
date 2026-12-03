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
	KnoxID           string `json:"knox_id"`
	DefaultWorkspace string `json:"default_workspace,omitempty"`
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
	}

	raw, err := json.MarshalIndent(cur, "", "  ")
	if err != nil {
		return nil, err
	}
	raw = append(raw, '\n')

	tmp := p + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return nil, err
	}
	if err := os.Rename(tmp, p); err != nil {
		_ = os.Remove(tmp)
		return nil, err
	}
	return map[string]any{
		"knox_id":           cur.KnoxID,
		"default_workspace": cur.DefaultWorkspace,
		"path":              p,
	}, nil
}
