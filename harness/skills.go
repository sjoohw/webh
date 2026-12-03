package main

import (
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

// Allow Unicode letters (including Korean), digits, dot, underscore, hyphen — consistent with server slugify.
var safeSlugRe = regexp.MustCompile(`^[\p{L}\p{N}._-]+$`)

type LocalSkillMeta struct {
	Slug        string   `json:"slug"`
	Title       string   `json:"title"`
	Description string   `json:"description"`
	Tags        []string `json:"tags"`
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
	slug = strings.TrimSuffix(slug, ".md")
	if slug == "" || slug == "." || slug == ".." || strings.Contains(slug, "..") || !safeSlugRe.MatchString(slug) {
		return "", errors.New("유효하지 않은 스킬 슬러그입니다 (문자/숫자/._- 만 허용)")
	}
	return slug, nil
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
	out := make([]LocalSkillMeta, 0)
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(strings.ToLower(e.Name()), ".md") {
			continue
		}
		slug := strings.TrimSuffix(e.Name(), ".md")
		data, err := os.ReadFile(filepath.Join(dir, e.Name()))
		if err != nil {
			continue
		}
		meta := parseFrontmatterLite(string(data), slug)
		meta.Slug = slug // filename is canonical key for load_skill
		out = append(out, meta)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Slug < out[j].Slug })
	return out, nil
}

func readLocalSkill(slug string) (map[string]any, error) {
	clean, err := sanitizeSlug(slug)
	if err != nil {
		return nil, err
	}
	dir, err := localSkillsDir()
	if err != nil {
		return nil, err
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
	}, nil
}

func saveLocalSkill(slug, contentMd string) (map[string]any, error) {
	clean, err := sanitizeSlug(slug)
	if err != nil {
		return nil, err
	}
	dir, err := localSkillsDir()
	if err != nil {
		return nil, err
	}
	target := filepath.Join(dir, clean+".md")
	tmp := target + ".tmp"
	if err := os.WriteFile(tmp, []byte(contentMd), 0o600); err != nil {
		return nil, err
	}
	if err := os.Rename(tmp, target); err != nil {
		_ = os.Remove(tmp)
		return nil, err
	}
	return map[string]any{
		"slug": clean,
		"path": target,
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
	target := filepath.Join(dir, clean+".md")
	if err := os.Remove(target); err != nil {
		return nil, err
	}
	return map[string]any{"deleted": clean}, nil
}
