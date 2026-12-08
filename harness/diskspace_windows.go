//go:build windows

package main

import (
	"os"
	"path/filepath"
	"strings"
)

// DiskSpaceInfo describes filesystem free/total space for a storage directory.
type DiskSpaceInfo struct {
	Available     bool    `json:"available"`
	CheckedDir    string  `json:"checked_dir"`
	TotalBytes    uint64  `json:"total_bytes"`
	AvailBytes    uint64  `json:"avail_bytes"`
	UsedBytes     uint64  `json:"used_bytes"`
	UsedPercent   float64 `json:"used_percent"`
	LowSpace      bool    `json:"low_space"`
	CriticalSpace bool    `json:"critical_space"`
}

func findExistingAncestorDir(targetPath string) string {
	clean := filepath.Clean(strings.TrimSpace(targetPath))
	if clean == "" || clean == "." {
		return ""
	}
	cur := clean
	for i := 0; i < 64; i++ {
		st, err := os.Stat(cur)
		if err == nil {
			if st.IsDir() {
				return cur
			}
			return filepath.Dir(cur)
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			break
		}
		cur = parent
	}
	return ""
}

func getDiskSpace(targetPath string) (DiskSpaceInfo, error) {
	dir := findExistingAncestorDir(targetPath)
	return DiskSpaceInfo{
		Available:  false,
		CheckedDir: dir,
	}, nil
}

func isDiskFullError(err error) bool {
	if err == nil {
		return false
	}
	low := strings.ToLower(err.Error())
	return strings.Contains(low, "no space left") ||
		strings.Contains(low, "disk quota exceeded") ||
		strings.Contains(low, "not enough space") ||
		strings.Contains(low, "disk full")
}
