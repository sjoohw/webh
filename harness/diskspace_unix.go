//go:build !windows

package main

import (
	"errors"
	"math"
	"os"
	"path/filepath"
	"strings"
	"syscall"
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

const (
	diskLowSpaceBytes      uint64 = 100 * 1024 * 1024 // 100 MB
	diskCriticalSpaceBytes uint64 = 20 * 1024 * 1024  // 20 MB
)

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
	if dir == "" {
		return DiskSpaceInfo{Available: false}, errors.New("상위 디렉토리를 찾을 수 없습니다")
	}
	var st syscall.Statfs_t
	if err := syscall.Statfs(dir, &st); err != nil {
		return DiskSpaceInfo{Available: false, CheckedDir: dir}, err
	}
	bsize := uint64(st.Bsize)
	if st.Bsize <= 0 {
		bsize = 4096
	}
	total := st.Blocks * bsize
	avail := st.Bavail * bsize
	free := st.Bfree * bsize
	var used uint64
	if total >= free {
		used = total - free
	}
	usedPct := 0.0
	if total > 0 {
		usedPct = math.Round((float64(used)/float64(total))*1000.0) / 10.0
	}
	return DiskSpaceInfo{
		Available:     true,
		CheckedDir:    dir,
		TotalBytes:    total,
		AvailBytes:    avail,
		UsedBytes:     used,
		UsedPercent:   usedPct,
		LowSpace:      avail < diskLowSpaceBytes,
		CriticalSpace: avail < diskCriticalSpaceBytes,
	}, nil
}

func isDiskFullError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, syscall.ENOSPC) || errors.Is(err, syscall.EDQUOT) {
		return true
	}
	low := strings.ToLower(err.Error())
	return strings.Contains(low, "no space left") ||
		strings.Contains(low, "disk quota exceeded") ||
		strings.Contains(low, "quota exceeded") ||
		strings.Contains(low, "enospc") ||
		strings.Contains(low, "edquot")
}
