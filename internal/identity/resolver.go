package identity

import (
	"regexp"
	"strconv"
	"strings"
)

// WorkContext holds the immutable read snapshot of a primary work and its anchors/rules
// used by the deterministic Resolver (zero external I/O).
type WorkContext struct {
	WorkID        string             `json:"work_id"`
	Year          int                `json:"year,omitempty"`
	MediaType     string             `json:"media_type,omitempty"`
	PrimaryTMDBID int                `json:"primary_tmdb_id"`
	Title         string             `json:"title"`
	OriginalTitle string             `json:"original_title"`
	Anchors       []ExternalAnchor   `json:"anchors"`
	Siblings      []SiblingEntry     `json:"siblings"`
	Segments      []NumberingSegment `json:"segments"`
	Redirects     map[string]string  `json:"redirects"`
}

type SiblingEntry struct {
	SiblingTMDBID int         `json:"sibling_tmdb_id"`
	Title         string      `json:"title"`
	Marker        string      `json:"marker"`
	Role          SiblingRole `json:"role"`
}

// ResolveInput is the unified finite parsing boundary shared by captions,
// torrent manifests, 115 real filenames, and inventory scans.
type ResolveInput struct {
	SourceOrigin string `json:"source_origin"`
	RawText      string `json:"raw_text"`
	SourceTMDBID int    `json:"source_tmdb_id,omitempty"`
}

type ResolveResult struct {
	Matched            bool         `json:"matched"`
	WorkID             string       `json:"work_id,omitempty"`
	CanonicalEpisodeID string       `json:"canonical_episode_id,omitempty"`
	Coord              EpisodeCoord `json:"coord,omitempty"`
	MatchedAnchorID    string       `json:"matched_anchor_id,omitempty"`
	Confidence         float64      `json:"confidence"`
	Reason             string       `json:"reason"`
}

var (
	reSeasonEp  = regexp.MustCompile(`(?i)\bS(\d{1,2})\s*E(\d{1,4})\b`)
	reChineseEp = regexp.MustCompile(`第\s*(\d{1,4})\s*[集话話]`)
	reEpPrefix  = regexp.MustCompile(`(?i)(?:\bEP?|\s-\s)\s*(\d{1,4})\b`)
	reBracketEp = regexp.MustCompile(`\[(\d{1,4})\]`)
)

const releaseTokens = `(?:[ ._-]+(?:\d{3,4}p|4k|hdr10?|hevc|[hx]26[45]|10bit|8bit|av1|avc|dv|web|dl|webrip|bluray|bdrip|remux|aac|ac3|eac3|ddp|ddp5\.1|dd5\.1|dts|atmos|flac|2\.0|5\.1|7\.1|60fps|24fps|chs|cht|zh|cn))*(?:-[a-z0-9]+)?\.[a-z0-9]+$`

var numberOnly = regexp.MustCompile(`(?i)^(?:S\d{1,2}[\s._-]*E\d{1,4}|EP?\d{1,4}|第\s*\d{1,4}\s*[集话話]|\[\d{1,4}\])` + releaseTokens)
var bareEpisodeName = regexp.MustCompile(`(?i)^(\d{1,4})` + releaseTokens)
var reSeasonOnly = regexp.MustCompile(`(?i)(?:(?:^|[^a-z0-9])(?:season[\s._-]*|S)(\d{1,2})(?:[^a-z0-9]|$)|第\s*(\d{1,2})\s*季)`)
var movieYear = regexp.MustCompile(`(?:^|[^0-9])((?:19|20)\d{2})(?:[^0-9]|$)`)
var movieLeadingTag = regexp.MustCompile(`^(?:\[[^\]]+\]|【[^】]+】)[\s._-]*`)
var movieExtraToken = regexp.MustCompile(`(?i)(?:预告|花絮|特辑|先导|片花|(?:^|[^a-z0-9])(?:trailer|teaser|sample|featurette|pv)(?:[^a-z0-9]|$))`)
var movieSuffix = regexp.MustCompile(`(?i)^(?:(?:19|20)\d{2}|(?:480|720|1080|2160|4320)p|4k|8k|web(?:dl|rip)?|uhd|bluray|blu-ray|bd(?:rip|1080p|720p|2160p)?|hdrip|dvd(?:rip)?|remux|hdr10?|dv|imax|hevc|[hx]26[45]|av1|10bit|8bit|aac|dts|atmos|flac|mkv|mp4|avi|mov|iso|ts|m2ts)(?:[^a-z0-9]|$)`)

// NumberOnlyFilename permits folder evidence only for filenames without a competing title
// whose episode coordinate is directly extractable by ResolveDeterministically.
func NumberOnlyFilename(name string) bool { return numberOnly.MatchString(strings.TrimSpace(name)) }

// BareEpisodeFilename parses strictly numeric episode filenames (e.g. "01.mkv", "001.1080p-Group.mkv")
// while rejecting 4-digit years (19xx/20xx) and zero.
func BareEpisodeFilename(name string) (int, bool) {
	m := bareEpisodeName.FindStringSubmatch(strings.TrimSpace(name))
	if m == nil {
		return 0, false
	}
	bare := m[1]
	if len(bare) == 4 && (strings.HasPrefix(bare, "19") || strings.HasPrefix(bare, "20")) {
		return 0, false
	}
	ep, err := strconv.Atoi(bare)
	if err != nil || ep <= 0 {
		return 0, false
	}
	return ep, true
}

func stripLeadingReleaseTags(s string) string {
	s = strings.TrimSpace(s)
	for {
		next := movieLeadingTag.ReplaceAllString(s, "")
		if next == s {
			return s
		}
		s = strings.TrimSpace(next)
	}
}

func matchTitlePrefix(raw, titleKey string) (string, bool) {
	if titleKey == "" {
		return "", false
	}
	if normalizeTitle(raw) == titleKey {
		return "", true
	}
	for i, r := range raw {
		if !strings.ContainsRune(" ._-([（【", r) {
			continue
		}
		prefix := normalizeTitle(raw[:i])
		if len(prefix) > len(titleKey) {
			break
		}
		if prefix != titleKey {
			continue
		}
		return strings.TrimLeft(raw[i:], " ._-([（【"), true
	}
	return "", false
}

// Require a complete movie title before accepting release metadata.
func movieMatches(ctx WorkContext, raw string, anchor *ExternalAnchor) bool {
	titles := []string{ctx.Title, ctx.OriginalTitle}
	if anchor != nil {
		titles = append(titles, anchor.Title)
		titles = append(titles, anchor.Aliases...)
	}
	orig := strings.TrimSpace(raw)
	raw = stripLeadingReleaseTags(orig)
	if leading := strings.TrimSpace(orig[:len(orig)-len(raw)]); leading != "" {
		if movieExtraToken.MatchString(leading) {
			return false
		}
		if ctx.Year > 0 {
			if y := movieYear.FindStringSubmatch(leading); len(y) > 1 && y[1] != strconv.Itoa(ctx.Year) {
				return false
			}
		}
	}
	for _, title := range titles {
		key := normalizeTitle(title)
		if key == "" {
			continue
		}
		tail, ok := matchTitlePrefix(raw, key)
		if !ok {
			continue
		}
		if tail == "" {
			return true
		}
		// Allow bilingual titles such as "流浪地球.The.Wandering.Earth.2019.1080p.mkv".
		for _, alt := range titles {
			altKey := normalizeTitle(alt)
			if altKey == "" || altKey == key {
				continue
			}
			if altTail, altOk := matchTitlePrefix(tail, altKey); altOk {
				tail = altTail
				if tail == "" {
					return true
				}
				break
			}
		}
		if movieExtraToken.MatchString(tail) {
			continue
		}
		if y := movieYear.FindStringSubmatch(tail); len(y) > 1 && ctx.Year > 0 && y[1] != strconv.Itoa(ctx.Year) {
			continue
		}
		if movieSuffix.MatchString(tail) {
			return true
		}
	}
	return false
}

func matchWorkTitleOrAnchor(ctx WorkContext, norm string) (matchedAnchor *ExternalAnchor, blockReason string, titleMatched bool) {
	// 1. Sibling guard: reject blocked repack/compilation siblings (e.g. 完美世界合集篇).
	for _, sib := range ctx.Siblings {
		if sib.Role != SiblingBlocked {
			continue
		}
		if sib.Title != "" && strings.Contains(norm, normalizeTitle(sib.Title)) {
			return nil, "blocked_sibling:" + sib.Title, false
		}
		if sib.Marker != "" && strings.Contains(norm, normalizeTitle(sib.Marker)) {
			return nil, "blocked_sibling_marker:" + sib.Marker, false
		}
	}

	// 2. Match work title or active external anchors (tmdb_alias / douban / bangumi).
	for i := range ctx.Anchors {
		a := &ctx.Anchors[i]
		if !a.Active {
			continue
		}
		if a.Title != "" && strings.Contains(norm, normalizeTitle(a.Title)) {
			return a, "", true
		}
		for _, alias := range a.Aliases {
			if alias != "" && strings.Contains(norm, normalizeTitle(alias)) {
				return a, "", true
			}
		}
	}
	if (ctx.Title != "" && strings.Contains(norm, normalizeTitle(ctx.Title))) ||
		(ctx.OriginalTitle != "" && strings.Contains(norm, normalizeTitle(ctx.OriginalTitle))) {
		return nil, "", true
	}
	return nil, "", false
}

func resolveEpisodeCoord(ctx WorkContext, sourceOrigin string, matchedAnchor *ExternalAnchor, rawSeason, rawEp int) ResolveResult {
	// 4. Check finite numbering segments first (strict bounds, no unbounded offset).
	var seasonPtr *int
	if rawSeason > 0 {
		s := rawSeason
		seasonPtr = &s
	}
	for _, seg := range ctx.Segments {
		if !seg.Active {
			continue
		}
		if seg.SourceOrigin != "" && sourceOrigin != "" && seg.SourceOrigin != sourceOrigin {
			continue
		}
		if coord, err := seg.Resolve(seasonPtr, rawEp); err == nil {
			epID := CanonicalEpisodeID(ctx.WorkID, coord)
			canon, rErr := ResolveRedirect(epID, ctx.Redirects)
			if rErr != nil {
				return ResolveResult{Reason: rErr.Error()}
			}
			return ResolveResult{
				Matched:            true,
				WorkID:             ctx.WorkID,
				CanonicalEpisodeID: canon,
				Coord:              coord,
				Confidence:         0.95,
				Reason:             "finite_segment:" + seg.ID,
			}
		}
	}

	// 5. Apply Douban/External season anchor when raw text has no explicit season or matches alias season.
	resolvedSeason := rawSeason
	anchorID := ""
	if matchedAnchor != nil {
		anchorID = matchedAnchor.ID
		if matchedAnchor.MappedSeason != nil && *matchedAnchor.MappedSeason > 0 {
			resolvedSeason = *matchedAnchor.MappedSeason
		}
	}
	if resolvedSeason <= 0 {
		resolvedSeason = 1
	}

	coord := EpisodeCoord{Season: resolvedSeason, Episode: rawEp}
	// If matched via a secondary TMDB alias, first check episode_redirect from the alias namespace.
	candidateID := CanonicalEpisodeID(ctx.WorkID, coord)
	if matchedAnchor != nil && matchedAnchor.Provider == ProviderTMDBAlias && matchedAnchor.ExternalID != "" {
		aliasID := CanonicalEpisodeID("tv:"+matchedAnchor.ExternalID, EpisodeCoord{Season: maxInt(rawSeason, 1), Episode: rawEp})
		if canon, err := ResolveRedirect(aliasID, ctx.Redirects); err == nil && canon != aliasID {
			return ResolveResult{
				Matched:            true,
				WorkID:             ctx.WorkID,
				CanonicalEpisodeID: canon,
				Coord:              coord,
				MatchedAnchorID:    anchorID,
				Confidence:         0.96,
				Reason:             "tmdb_alias_redirect",
			}
		}
	}

	canon, err := ResolveRedirect(candidateID, ctx.Redirects)
	if err != nil {
		return ResolveResult{Reason: err.Error()}
	}
	return ResolveResult{
		Matched:            true,
		WorkID:             ctx.WorkID,
		CanonicalEpisodeID: canon,
		Coord:              coord,
		MatchedAnchorID:    anchorID,
		Confidence:         0.90,
		Reason:             "direct_or_anchor_match",
	}
}

func isMovieWork(ctx WorkContext) bool {
	return strings.EqualFold(strings.TrimSpace(ctx.MediaType), "movie") || strings.HasPrefix(ctx.WorkID, "movie:")
}

// ResolveDeterministically maps any caption/filename to a canonical episode ID
// using only observed anchors, blocked sibling guards, finite numbering segments,
// and active redirects.
func ResolveDeterministically(ctx WorkContext, in ResolveInput) ResolveResult {
	norm := normalizeTitle(in.RawText)
	if norm == "" {
		return ResolveResult{Reason: "empty_input"}
	}

	matchedAnchor, blockReason, titleMatched := matchWorkTitleOrAnchor(ctx, norm)
	if blockReason != "" {
		return ResolveResult{Reason: blockReason}
	}
	if !titleMatched {
		return ResolveResult{Reason: "title_mismatch"}
	}

	// 2b. Movies map deterministically to S00E00 without requiring SxxExx numbering.
	if isMovieWork(ctx) {
		if !movieMatches(ctx, in.RawText, matchedAnchor) {
			return ResolveResult{Reason: "movie_identity_ambiguous"}
		}
		coord := EpisodeCoord{Season: 0, Episode: 0}
		canon := CanonicalEpisodeID(ctx.WorkID, coord)
		anchorID := ""
		if matchedAnchor != nil {
			anchorID = matchedAnchor.ID
		}
		return ResolveResult{
			Matched:            true,
			WorkID:             ctx.WorkID,
			CanonicalEpisodeID: canon,
			Coord:              coord,
			MatchedAnchorID:    anchorID,
			Confidence:         0.92,
			Reason:             "movie_title_match",
		}
	}

	// 3. Extract raw season/episode coordinates.
	rawSeason, rawEp, ok := extractCoord(in.RawText)
	if !ok {
		return ResolveResult{Reason: "episode_not_found"}
	}
	return resolveEpisodeCoord(ctx, in.SourceOrigin, matchedAnchor, rawSeason, rawEp)
}

// ResolveParentWithBareEpisode resolves a strictly numeric episode filename (e.g. "01.mkv")
// using its real parent directory path inside a share for title/season/anchor evidence.
func ResolveParentWithBareEpisode(ctx WorkContext, sourceOrigin, parentPath, fileName string) ResolveResult {
	if isMovieWork(ctx) {
		return ResolveResult{Reason: "bare_episode_not_applicable"}
	}
	rawEp, ok := BareEpisodeFilename(fileName)
	if !ok {
		return ResolveResult{Reason: "bare_episode_not_applicable"}
	}
	parent := strings.TrimSpace(parentPath)
	if parent == "" || parent == "." || parent == "/" {
		return ResolveResult{Reason: "title_mismatch"}
	}
	norm := normalizeTitle(parent)
	if norm == "" {
		return ResolveResult{Reason: "title_mismatch"}
	}
	matchedAnchor, blockReason, titleMatched := matchWorkTitleOrAnchor(ctx, norm)
	if blockReason != "" {
		return ResolveResult{Reason: blockReason}
	}
	if !titleMatched {
		return ResolveResult{Reason: "title_mismatch"}
	}
	rawSeason := 0
	if m := reSeasonOnly.FindStringSubmatch(parent); len(m) == 3 {
		if m[1] != "" {
			rawSeason, _ = strconv.Atoi(m[1])
		} else if m[2] != "" {
			rawSeason, _ = strconv.Atoi(m[2])
		}
	}
	return resolveEpisodeCoord(ctx, sourceOrigin, matchedAnchor, rawSeason, rawEp)
}

func extractCoord(text string) (season int, episode int, ok bool) {
	if m := reSeasonEp.FindStringSubmatch(text); len(m) == 3 {
		s, _ := strconv.Atoi(m[1])
		e, _ := strconv.Atoi(m[2])
		return s, e, e > 0
	}
	if m := reChineseEp.FindStringSubmatch(text); len(m) == 2 {
		e, _ := strconv.Atoi(m[1])
		return 0, e, e > 0
	}
	if m := reEpPrefix.FindStringSubmatch(text); len(m) == 2 {
		e, _ := strconv.Atoi(m[1])
		return 0, e, e > 0
	}
	if m := reBracketEp.FindStringSubmatch(text); len(m) == 2 {
		e, _ := strconv.Atoi(m[1])
		return 0, e, e > 0
	}
	return 0, 0, false
}

func normalizeTitle(s string) string {
	s = strings.ToLower(strings.TrimSpace(s))
	replacer := strings.NewReplacer(" ", "", ".", "", "_", "", "-", "", "：", "", ":", "", "《", "", "》", "")
	return replacer.Replace(s)
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}
