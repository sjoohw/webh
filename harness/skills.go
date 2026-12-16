package main

import (
	"bytes"
	"encoding/base64"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"unicode/utf8"
)

const (
	maxSkillFiles      = 50
	maxSkillFileBytes  = 1 * 1024 * 1024 // 1 MB per companion file
	maxSkillTotalBytes = 5 * 1024 * 1024 // 5 MB uncompressed total per skill
)

// Allow Unicode letters (including Korean), digits, dot, underscore, hyphen — consistent with server slugify.
var safeSlugRe = regexp.MustCompile(`^[\p{L}\p{N}._-]+$`)

type LocalSkillMeta struct {
	Domain      string   `json:"domain,omitempty"`
	Slug        string   `json:"slug"`
	Title       string   `json:"title"`
	Description string   `json:"description"`
	Tags        []string `json:"tags"`
	Files       []string `json:"files,omitempty"`
}

type skillFileInput struct {
	Path       string
	ContentB64 string
}

func localSkillsDir() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	dir := filepath.Join(home, ".agent-harness", "skills")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", err
	}
	return dir, nil
}

func sanitizeSlug(raw string) (string, error) {
	slug := strings.TrimSpace(raw)
	if strings.HasSuffix(strings.ToLower(slug), ".md") {
		slug = slug[:len(slug)-3]
	}
	if slug == "" || slug == "." || slug == ".." || strings.Contains(slug, "..") || !safeSlugRe.MatchString(slug) {
		return "", errors.New("유효하지 않은 스킬 슬러그입니다 (문자/숫자/._- 만 허용)")
	}
	return slug, nil
}

func sanitizeSkillRelPath(raw string) (string, error) {
	s := strings.TrimSpace(strings.ReplaceAll(raw, "\\", "/"))
	if s == "" || strings.ContainsRune(s, 0) {
		return "", errors.New("유효하지 않은 부속 파일 경로입니다")
	}
	if strings.HasPrefix(s, "/") || (len(s) >= 2 && s[1] == ':') {
		return "", fmt.Errorf("절대 경로는 허용되지 않습니다: %s", raw)
	}
	for strings.HasPrefix(s, "./") {
		s = s[2:]
	}
	rawParts := strings.Split(s, "/")
	parts := make([]string, 0, len(rawParts))
	for _, p := range rawParts {
		if p == "" {
			continue
		}
		if p == "." || p == ".." {
			return "", fmt.Errorf("상위 디렉토리 참조(..)는 허용되지 않습니다: %s", raw)
		}
		parts = append(parts, p)
	}
	if len(parts) == 0 {
		return "", errors.New("유효하지 않은 부속 파일 경로입니다")
	}
	cleaned := path.Clean(strings.Join(parts, "/"))
	if cleaned == "." || cleaned == ".." || strings.HasPrefix(cleaned, "../") || strings.HasPrefix(cleaned, "/") {
		return "", fmt.Errorf("허용되지 않는 부속 파일 경로입니다: %s", raw)
	}
	if len(cleaned) > 240 {
		return "", errors.New("부속 파일 경로가 너무 깁니다")
	}
	if strings.EqualFold(cleaned, "SKILL.md") {
		return "", errors.New("SKILL.md는 부속 파일 경로로 사용할 수 없습니다")
	}
	return cleaned, nil
}

func parseSkillFilesParam(raw any) ([]skillFileInput, error) {
	if raw == nil {
		return nil, nil
	}
	arr, ok := raw.([]any)
	if !ok {
		return nil, errors.New("files 파라미터 형식이 올바르지 않습니다")
	}
	out := make([]skillFileInput, 0, len(arr))
	for _, elem := range arr {
		m, ok := elem.(map[string]any)
		if !ok {
			return nil, errors.New("files 항목 형식이 올바르지 않습니다")
		}
		out = append(out, skillFileInput{
			Path:       getStr(m, "path"),
			ContentB64: getStr(m, "content_b64"),
		})
	}
	return out, nil
}

func findDirSkillMd(skillDir string) (string, bool) {
	for _, name := range []string{"SKILL.md", "skill.md"} {
		p := filepath.Join(skillDir, name)
		if info, err := os.Stat(p); err == nil && !info.IsDir() {
			return p, true
		}
	}
	entries, err := os.ReadDir(skillDir)
	if err != nil {
		return "", false
	}
	for _, e := range entries {
		if !e.IsDir() && strings.EqualFold(e.Name(), "skill.md") {
			return filepath.Join(skillDir, e.Name()), true
		}
	}
	return "", false
}

func collectCompanionFiles(skillDir, mainMdName string) []string {
	files := make([]string, 0)
	_ = filepath.WalkDir(skillDir, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if d.IsDir() {
			if p != skillDir && (d.Name() == ".git" || d.Name() == "__pycache__") {
				return fs.SkipDir
			}
			return nil
		}
		if d.Type()&os.ModeSymlink != 0 {
			return nil
		}
		rel, err := filepath.Rel(skillDir, p)
		if err != nil {
			return nil
		}
		relSlash := filepath.ToSlash(rel)
		if strings.EqualFold(relSlash, mainMdName) {
			return nil
		}
		files = append(files, relSlash)
		return nil
	})
	sort.Strings(files)
	return files
}

func parseFrontmatterLite(md string, fallbackSlug string) LocalSkillMeta {
	meta := LocalSkillMeta{
		Slug:  fallbackSlug,
		Title: fallbackSlug,
		Tags:  []string{},
	}
	trimmed := strings.TrimPrefix(md, "\ufeff")
	if !strings.HasPrefix(trimmed, "---") {
		return meta
	}
	lines := strings.Split(trimmed, "\n")
	if len(lines) < 3 {
		return meta
	}
	for i := 1; i < len(lines); i++ {
		line := strings.TrimSpace(lines[i])
		if line == "---" {
			break
		}
		idx := strings.Index(line, ":")
		if idx <= 0 {
			continue
		}
		k := strings.ToLower(strings.TrimSpace(line[:idx]))
		v := strings.Trim(strings.TrimSpace(line[idx+1:]), `"'`)
		switch k {
		case "name":
			if v != "" {
				meta.Slug = v
			}
		case "title":
			if v != "" {
				meta.Title = v
			}
		case "domain":
			meta.Domain = strings.ToLower(v)
		case "description":
			meta.Description = v
		case "tags":
			v = strings.TrimPrefix(v, "[")
			v = strings.TrimSuffix(v, "]")
			for _, part := range strings.Split(v, ",") {
				t := strings.Trim(strings.TrimSpace(part), `"'`)
				if t != "" {
					meta.Tags = append(meta.Tags, t)
				}
			}
		}
	}
	return meta
}

func listLocalSkillMeta() ([]LocalSkillMeta, error) {
	dir, err := localSkillsDir()
	if err != nil {
		return nil, err
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	bySlug := make(map[string]LocalSkillMeta)
	isDirSkill := make(map[string]bool)

	for _, e := range entries {
		name := e.Name()
		if strings.HasPrefix(name, ".") {
			continue
		}
		if e.IsDir() {
			skillDir := filepath.Join(dir, name)
			mdPath, ok := findDirSkillMd(skillDir)
			if !ok {
				continue
			}
			data, err := os.ReadFile(mdPath)
			if err != nil {
				continue
			}
			meta := parseFrontmatterLite(string(data), name)
			meta.Slug = name
			meta.Files = collectCompanionFiles(skillDir, filepath.Base(mdPath))
			bySlug[name] = meta
			isDirSkill[name] = true
			continue
		}
		if !strings.HasSuffix(strings.ToLower(name), ".md") {
			continue
		}
		slug := name[:len(name)-3]
		if isDirSkill[slug] {
			continue
		}
		data, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil {
			continue
		}
		meta := parseFrontmatterLite(string(data), slug)
		meta.Slug = slug // filename is canonical key for load_skill
		bySlug[slug] = meta
	}

	out := make([]LocalSkillMeta, 0, len(bySlug))
	for _, m := range bySlug {
		out = append(out, m)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Slug < out[j].Slug })
	return out, nil
}

func readLocalSkill(slug, relPath string) (map[string]any, error) {
	clean, err := sanitizeSlug(slug)
	if err != nil {
		return nil, err
	}
	dir, err := localSkillsDir()
	if err != nil {
		return nil, err
	}

	skillDir := filepath.Join(dir, clean)
	dirInfo, dirErr := os.Stat(skillDir)
	isDir := dirErr == nil && dirInfo.IsDir()

	if strings.TrimSpace(relPath) != "" {
		cleanRel, err := sanitizeSkillRelPath(relPath)
		if err != nil {
			return nil, err
		}
		if !isDir {
			return nil, errors.New("이 스킬에는 부속 파일이 없습니다")
		}
		safePath, err := resolveSafePath(skillDir, filepath.FromSlash(cleanRel))
		if err != nil {
			return nil, err
		}
		info, err := os.Stat(safePath)
		if err != nil {
			return nil, err
		}
		if info.IsDir() {
			return nil, errors.New("디렉토리는 읽을 수 없습니다")
		}
		if info.Size() > maxSkillFileBytes {
			return nil, errors.New("부속 파일 크기가 허용 한도(1MB)를 초과했습니다")
		}
		data, err := os.ReadFile(safePath)
		if err != nil {
			return nil, err
		}
		isText := bytes.IndexByte(data, 0) < 0 && utf8.Valid(data)
		res := map[string]any{
			"slug":    clean,
			"path":    cleanRel,
			"size":    info.Size(),
			"is_text": isText,
		}
		if isText {
			res["content"] = string(data)
		} else {
			res["content_b64"] = base64.StdEncoding.EncodeToString(data)
		}
		return res, nil
	}

	if isDir {
		if mdPath, ok := findDirSkillMd(skillDir); ok {
			data, err := os.ReadFile(mdPath)
			if err != nil {
				return nil, err
			}
			meta := parseFrontmatterLite(string(data), clean)
			files := collectCompanionFiles(skillDir, filepath.Base(mdPath))
			return map[string]any{
				"slug":        clean,
				"title":       meta.Title,
				"description": meta.Description,
				"content_md":  string(data),
				"files":       files,
				"skill_dir":   skillDir,
			}, nil
		}
	}

	data, err := os.ReadFile(filepath.Join(dir, clean+".md"))
	if err != nil {
		return nil, err
	}
	meta := parseFrontmatterLite(string(data), clean)
	return map[string]any{
		"slug":        clean,
		"title":       meta.Title,
		"description": meta.Description,
		"content_md":  string(data),
		"files":       []string{},
	}, nil
}

func saveLocalSkill(slug, contentMd string, files []skillFileInput) (map[string]any, error) {
	clean, err := sanitizeSlug(slug)
	if err != nil {
		return nil, err
	}
	dir, err := localSkillsDir()
	if err != nil {
		return nil, err
	}

	if len(files) == 0 {
		target := filepath.Join(dir, clean+".md")
		tmp := target + ".tmp"
		if err := os.WriteFile(tmp, []byte(contentMd), 0o600); err != nil {
			return nil, err
		}
		if err := os.Rename(tmp, target); err != nil {
			_ = os.Remove(tmp)
			return nil, err
		}
		_ = os.RemoveAll(filepath.Join(dir, clean))
		return map[string]any{
			"slug":       clean,
			"path":       target,
			"file_count": 0,
		}, nil
	}

	if len(files) > maxSkillFiles {
		return nil, fmt.Errorf("부속 파일은 최대 %d개까지 저장할 수 있습니다", maxSkillFiles)
	}

	type decodedFile struct {
		rel  string
		data []byte
	}
	decoded := make([]decodedFile, 0, len(files))
	seen := make(map[string]bool, len(files))
	totalBytes := len(contentMd)

	for _, f := range files {
		cleanRel, err := sanitizeSkillRelPath(f.Path)
		if err != nil {
			return nil, err
		}
		low := strings.ToLower(cleanRel)
		if seen[low] {
			return nil, fmt.Errorf("중복된 부속 파일 경로입니다: %s", cleanRel)
		}
		seen[low] = true

		raw, err := base64.StdEncoding.DecodeString(f.ContentB64)
		if err != nil {
			return nil, fmt.Errorf("부속 파일(%s) base64 디코딩 실패: %w", cleanRel, err)
		}
		if len(raw) > maxSkillFileBytes {
			return nil, fmt.Errorf("부속 파일(%s) 크기가 1MB를 초과했습니다", cleanRel)
		}
		totalBytes += len(raw)
		if totalBytes > maxSkillTotalBytes {
			return nil, errors.New("스킬 전체 용량이 5MB를 초과했습니다")
		}
		decoded = append(decoded, decodedFile{rel: cleanRel, data: raw})
	}

	tmpDir := filepath.Join(dir, fmt.Sprintf(".tmp-%s-%d", clean, os.Getpid()))
	_ = os.RemoveAll(tmpDir)
	if err := os.MkdirAll(tmpDir, 0o700); err != nil {
		return nil, err
	}
	cleanupTmp := func() { _ = os.RemoveAll(tmpDir) }

	if err := os.WriteFile(filepath.Join(tmpDir, "SKILL.md"), []byte(contentMd), 0o600); err != nil {
		cleanupTmp()
		return nil, err
	}
	for _, df := range decoded {
		dst := filepath.Join(tmpDir, filepath.FromSlash(df.rel))
		if err := os.MkdirAll(filepath.Dir(dst), 0o700); err != nil {
			cleanupTmp()
			return nil, err
		}
		if err := os.WriteFile(dst, df.data, 0o600); err != nil {
			cleanupTmp()
			return nil, err
		}
	}

	targetDir := filepath.Join(dir, clean)
	_ = os.Remove(filepath.Join(dir, clean+".md"))
	_ = os.RemoveAll(targetDir)
	if err := os.Rename(tmpDir, targetDir); err != nil {
		cleanupTmp()
		return nil, err
	}

	return map[string]any{
		"slug":       clean,
		"path":       targetDir,
		"file_count": len(decoded),
	}, nil
}

func deleteLocalSkill(slug string) (map[string]any, error) {
	clean, err := sanitizeSlug(slug)
	if err != nil {
		return nil, err
	}
	dir, err := localSkillsDir()
	if err != nil {
		return nil, err
	}

	removed := false
	dirPath := filepath.Join(dir, clean)
	if info, err := os.Stat(dirPath); err == nil && info.IsDir() {
		if err := os.RemoveAll(dirPath); err != nil {
			return nil, err
		}
		removed = true
	}
	filePath := filepath.Join(dir, clean+".md")
	if _, err := os.Stat(filePath); err == nil {
		if err := os.Remove(filePath); err != nil {
			return nil, err
		}
		removed = true
	}
	if !removed {
		return nil, os.ErrNotExist
	}
	return map[string]any{"deleted": clean}, nil
}
