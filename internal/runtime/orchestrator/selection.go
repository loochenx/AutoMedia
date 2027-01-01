package orchestrator

import (
	"cmp"
	"encoding/json"
	"regexp"
	"slices"
	"strings"

	"automedia/internal/adapter/pansou"
)

// Preference matches are title/source claims, not media probe results. They do
// not change identity, eligibility, authorization, or manual source selection.
type sourcePolicy struct {
	PreferredSource string
	Resolution      string
	Quality         string
}

func readSourcePolicy(source, quality string) sourcePolicy {
	var s struct{ PreferredSource string }
	var q struct{ Resolution, Quality string }
	_ = json.Unmarshal([]byte(source), &s)
	_ = json.Unmarshal([]byte(quality), &q)
	return sourcePolicy{s.PreferredSource, q.Resolution, q.Quality}
}

var specPatterns = map[string]*regexp.Regexp{
	"4K":           regexp.MustCompile(`(?i)\b(4k|2160p|uhd)\b`),
	"1080P":        regexp.MustCompile(`(?i)\b1080p\b`),
	"720P":         regexp.MustCompile(`(?i)\b720p\b`),
	"HEVC":         regexp.MustCompile(`(?i)\b(hevc|[hx][. -]?265)\b`),
	"AVC":          regexp.MustCompile(`(?i)\b(avc|[hx][. -]?264)\b`),
	"DOLBY VISION": regexp.MustCompile(`(?i)\b(dv|dovi|dolby[ .-]?vision)\b`),
	"HDR":          regexp.MustCompile(`(?i)\b(hdr|hdr10)\b`),
	"SDR":          regexp.MustCompile(`(?i)\bsdr\b`),
}

func hasSpec(label, title string) bool {
	p := specPatterns[strings.ToUpper(strings.TrimSpace(label))]
	return p != nil && p.MatchString(strings.ReplaceAll(title, "_", " "))
}
func sourceFamily(origin string) string {
	parts := strings.FieldsFunc(strings.ToLower(origin), func(r rune) bool { return !(r >= 'a' && r <= 'z' || r >= '0' && r <= '9') })
	for _, s := range parts {
		switch s {
		case "tg", "telegram":
			return "telegram"
		case "rss", "torznab", "pansou":
			return s
		}
	}
	if strings.TrimSpace(origin) == "盘搜" {
		return "pansou"
	}
	return ""
}

type score struct {
	source, resolution, quality int
	reasons                     []string
}

func (p sourcePolicy) score(h pansou.ResourceHit) score {
	var s score
	if p.PreferredSource != "" && sourceFamily(h.Source) == strings.ToLower(p.PreferredSource) {
		s.source = 1
		s.reasons = append(s.reasons, "来源")
	}
	if hasSpec(p.Resolution, h.Title) {
		s.resolution = 1
		s.reasons = append(s.reasons, p.Resolution)
	}
	for _, q := range strings.FieldsFunc(p.Quality, func(r rune) bool { return r == ',' || r == '，' }) {
		if hasSpec(q, h.Title) {
			s.quality++
			s.reasons = append(s.reasons, strings.TrimSpace(q))
		}
	}
	return s
}
func (p sourcePolicy) explain(h pansou.ResourceHit) string {
	s := p.score(h)
	if len(s.reasons) != 0 {
		return "来源/标题命中：" + strings.Join(s.reasons, "、")
	}
	if p.PreferredSource != "" || p.Resolution != "" || p.Quality != "" {
		return "无偏好证据，作为备选"
	}
	return "未设偏好，同级按资源键排序"
}
func (p sourcePolicy) rank(hits []pansou.ResourceHit) {
	type scored struct {
		h pansou.ResourceHit
		s score
	}
	a := make([]scored, len(hits))
	for i, h := range hits {
		a[i] = scored{h, p.score(h)}
	}
	slices.SortFunc(a, func(a, b scored) int {
		return cmp.Or(
			cmp.Compare(b.s.source, a.s.source),
			cmp.Compare(b.s.resolution, a.s.resolution),
			cmp.Compare(b.s.quality, a.s.quality),
			cmp.Compare(a.h.Link, b.h.Link),
			cmp.Compare(a.h.Source, b.h.Source),
			cmp.Compare(a.h.Provider, b.h.Provider),
			cmp.Compare(a.h.SourceID, b.h.SourceID),
			cmp.Compare(a.h.Title, b.h.Title),
			cmp.Compare(a.h.Password, b.h.Password),
			cmp.Compare(a.h.PublishedAt, b.h.PublishedAt),
			cmp.Compare(a.h.LinkType, b.h.LinkType),
			cmp.Compare(a.h.WorkTitle, b.h.WorkTitle),
		)
	})
	for i, v := range a {
		hits[i] = v.h
	}
}

// Bounded by the executor's existing five-candidate cap. This records local
// dispatch decisions, not external acceptance, file identity, or verification.
type candidateAttempt struct {
	ResourceID string `json:"resource_id"`
	Basis      string `json:"basis"`
}
type selectionTrace struct {
	policy   sourcePolicy
	manual   bool
	attempts []candidateAttempt
}

func (t *selectionTrace) record(workID string, hit pansou.ResourceHit) {
	why := "人工指定"
	if !t.manual {
		why = t.policy.explain(hit)
	}
	t.attempts = append(t.attempts, candidateAttempt{resourceIDFor(workID, hit.Link), why})
}
