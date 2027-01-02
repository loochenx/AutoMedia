package identity

import (
	"regexp"
	"strconv"
	"strings"
)

// WorkContext holds the immutable read snapshot of a primary work and its anchors/rules
// used by the deterministic Resolver (zero external I/O).
type WorkContext struct {
	WorkID              string                  `json:"work_id"`
	Year                int                     `json:"year,omitempty"`
	MediaType           string                  `json:"media_type,omitempty"`
	PrimaryTMDBID       int                     `json:"primary_tmdb_id"`
	Title               string                  `json:"title"`
	OriginalTitle       string                  `json:"original_title"`
	Anchors             []ExternalAnchor        `json:"anchors"`
	Siblings            []SiblingEntry          `json:"siblings"`
	Segments            []NumberingSegment      `json:"segments"`
	Redirects           map[string]string       `json:"redirects"`
	RedirectCoordinates map[string]EpisodeCoord `json:"redirect_coordinates,omitempty"`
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
var strictSeasonFolder = regexp.MustCompile(`(?i)^(?:(?:season[\s._-]*|S)(\d{1,2})|第\s*(\d{1,2})\s*季)$`)
var reSeasonOnly = regexp.MustCompile(`(?i)(?:(?:^|[^a-z0-9])(?:season[\s._-]*|S)(\d{1,2})(?:[^a-z0-9]|$)|第\s*(\d{1,2})\s*季)`)
var movieYear = regexp.MustCompile(`(?:^|[^0-9])((?:19|20)\d{2})(?:[^0-9]|$)`)
var movieLeadingTag = regexp.MustCompile(`^(?:\[[^\]]+\]|【[^】]+】)[\s._-]*`)
var movieExtraToken = regexp.MustCompile(`(?i)(?:预告|花絮|特辑|特典|先导|片花|番外|(?:^|[^a-z0-9])(?:trailer|teaser|sample|featurette|pv|specials?|extras?)(?:[^a-z0-9]|$))`)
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
	// Select the most specific known alias rather than whichever row sorts first.
	var best *ExternalAnchor
	bestLen := 0
	ambiguous := false
	for i := range ctx.Anchors {
		a := &ctx.Anchors[i]
		if !a.Active {
			continue
		}
		for _, title := range append([]string{a.Title}, a.Aliases...) {
			key := normalizeTitle(title)
			if key == "" || !strings.Contains(norm, key) {
				continue
			}
			if len(key) > bestLen {
				best, bestLen, ambiguous = a, len(key), false
			} else if len(key) == bestLen && best.ID != a.ID {
				ambiguous = true
			}
		}
	}
	for _, title := range []string{ctx.Title, ctx.OriginalTitle} {
		key := normalizeTitle(title)
		if len(key) > bestLen && strings.Contains(norm, key) {
			return nil, "", true
		}
	}
	if ambiguous {
		return nil, "ambiguous_work_anchor", false
	}
	if best != nil {
		return best, "", true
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
	// An explicit alias coordinate redirect is stronger than inferred season labels.
	anchorID := ""
	if matchedAnchor != nil {
		anchorID = matchedAnchor.ID
		if matchedAnchor.Provider == ProviderTMDBAlias && matchedAnchor.ExternalID != "" {
			aliasID := CanonicalEpisodeID("tv:"+matchedAnchor.ExternalID, EpisodeCoord{Season: maxInt(rawSeason, 1), Episode: rawEp})
			canon, err := ResolveRedirect(aliasID, ctx.Redirects)
			if err != nil {
				return ResolveResult{Reason: err.Error()}
			}
			if canon != aliasID {
				coord, ok := sameWorkCoordinate(ctx, canon)
				if !ok {
					return ResolveResult{Reason: "redirect_target_unproven"}
				}
				return ResolveResult{Matched: true, WorkID: ctx.WorkID, CanonicalEpisodeID: canon, Coord: coord, MatchedAnchorID: anchorID, Confidence: 0.96, Reason: "tmdb_alias_redirect"}
			}
		}
	}
	// Never turn a missing provenance into a wildcard channel, nor silently
	// choose between distinct applicable numbering rules.
	var segmentResult *ResolveResult
	for _, seg := range ctx.Segments {
		if !seg.Active {
			continue
		}
		if seg.SourceOrigin != "" && sourceOrigin == "" && rawSeason == 0 {
			if _, err := seg.Resolve(seasonPtr, rawEp); err == nil {
				return ResolveResult{Reason: "numbering_source_unproven"}
			}
		}
		if seg.SourceOrigin != "" && seg.SourceOrigin != sourceOrigin {
			continue
		}
		coord, err := seg.Resolve(seasonPtr, rawEp)
		if err != nil {
			continue
		}
		if coord.Season <= 0 || coord.Episode <= 0 || (rawSeason > 0 && rawSeason != coord.Season && seg.SourceSeason == nil) {
			return ResolveResult{Reason: "numbering_season_conflict"}
		}
		if matchedAnchor != nil && matchedAnchor.MappedSeason != nil && *matchedAnchor.MappedSeason > 0 && coord.Season != *matchedAnchor.MappedSeason {
			return ResolveResult{Reason: "numbering_season_conflict"}
		}
		canon, err := ResolveRedirect(CanonicalEpisodeID(ctx.WorkID, coord), ctx.Redirects)
		if err != nil {
			return ResolveResult{Reason: err.Error()}
		}
		canonicalCoord, ok := sameWorkCoordinate(ctx, canon)
		if !ok {
			return ResolveResult{Reason: "redirect_target_unproven"}
		}
		if segmentResult != nil && segmentResult.CanonicalEpisodeID != canon {
			return ResolveResult{Reason: "conflicting_numbering_segments"}
		}
		r := ResolveResult{Matched: true, WorkID: ctx.WorkID, CanonicalEpisodeID: canon, Coord: canonicalCoord, Confidence: 0.95, Reason: "finite_segment:" + seg.ID}
		segmentResult = &r
	}
	if segmentResult != nil {
		return *segmentResult
	}
	resolvedSeason := rawSeason
	if matchedAnchor != nil && matchedAnchor.MappedSeason != nil && *matchedAnchor.MappedSeason > 0 {
		if rawSeason > 0 && rawSeason != *matchedAnchor.MappedSeason {
			return ResolveResult{Reason: "anchor_season_conflict"}
		}
		resolvedSeason = *matchedAnchor.MappedSeason
	}
	if resolvedSeason <= 0 {
		resolvedSeason = 1
	}
	coord := EpisodeCoord{Season: resolvedSeason, Episode: rawEp}
	candidateID := CanonicalEpisodeID(ctx.WorkID, coord)
	canon, err := ResolveRedirect(candidateID, ctx.Redirects)
	if err != nil {
		return ResolveResult{Reason: err.Error()}
	}
	canonicalCoord, ok := sameWorkCoordinate(ctx, canon)
	if !ok {
		return ResolveResult{Reason: "redirect_target_unproven"}
	}
	return ResolveResult{
		Matched:            true,
		WorkID:             ctx.WorkID,
		CanonicalEpisodeID: canon,
		Coord:              canonicalCoord,
		MatchedAnchorID:    anchorID,
		Confidence:         0.90,
		Reason:             "direct_or_anchor_match",
	}
}

func sameWorkCoordinate(ctx WorkContext, episodeID string) (EpisodeCoord, bool) {
	// Loaded redirect targets carry actual coordinates, including migrated
	// episode IDs that are not formatted from their coordinates.
	if coord, found := ctx.RedirectCoordinates[episodeID]; found {
		return coord, coord.Season > 0 && coord.Episode > 0
	}
	workID := ctx.WorkID
	prefix := workID + ":"
	if !strings.HasPrefix(episodeID, prefix) {
		return EpisodeCoord{}, false
	}
	season, ep, ok := extractCoord(strings.TrimPrefix(episodeID, prefix))
	c := EpisodeCoord{Season: season, Episode: ep}
	return c, ok && season > 0 && CanonicalEpisodeID(workID, c) == episodeID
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

	if movieExtraToken.MatchString(in.RawText) {
		return ResolveResult{Reason: "episode_extra"}
	}
	// 3. Extract raw season/episode coordinates.
	text := strings.NewReplacer("［", "[", "］", "]", "【", "[", "】", "]").Replace(in.RawText)
	rawSeason, rawEp, ok := extractCoord(text)
	if !ok {
		return ResolveResult{Reason: "episode_not_found"}
	}
	explicit := reSeasonEp.FindAllStringSubmatch(text, -1)
	if len(explicit) != 0 {
		if rawSeason <= 0 {
			return ResolveResult{Reason: "episode_special_season"}
		}
		for _, match := range explicit {
			season, _ := strconv.Atoi(match[1])
			ep, _ := strconv.Atoi(match[2])
			if season != rawSeason || ep != rawEp {
				return ResolveResult{Reason: "episode_coordinate_conflict"}
			}
		}
	}
	// A title's textual season is used when there is no SxxExx coordinate.
	// A mapped alias with an explicit coordinate is dealt with by its redirect.
	if len(explicit) == 0 {
		season, found, conflict := seasonEvidence(text)
		if conflict || (found && season <= 0) {
			return ResolveResult{Reason: "episode_season_conflict"}
		}
		if found {
			rawSeason = season
		}
	} else {
		// Remove explicit SxxExx first so a different textual season cannot
		// contradict it unless an approved alias coordinate redirect resolves it.
		season, found, conflict := seasonEvidence(reSeasonEp.ReplaceAllString(text, " "))
		if conflict || (found && (season <= 0 || season != rawSeason)) {
			r := resolveEpisodeCoord(ctx, in.SourceOrigin, matchedAnchor, rawSeason, rawEp)
			if !r.Matched || r.Reason != "tmdb_alias_redirect" || conflict || season <= 0 || (found && season != r.Coord.Season) {
				return ResolveResult{Reason: "episode_season_conflict"}
			}
			return r
		}
	}
	return resolveEpisodeCoord(ctx, in.SourceOrigin, matchedAnchor, rawSeason, rawEp)
}

// ResolveParentWithBareEpisode resolves a strictly numeric episode filename (e.g. "01.mkv")
// using its real parent directory path inside a share for title/season/anchor evidence.
func ResolveParentWithBareEpisode(ctx WorkContext, sourceOrigin, parentPath, fileName string) ResolveResult {
	rawEp, ok := BareEpisodeFilename(fileName)
	if !ok {
		return ResolveResult{Reason: "bare_episode_not_applicable"}
	}
	return resolveParentEpisode(ctx, sourceOrigin, parentPath, 0, rawEp)
}

// ResolveParentWithNumberedEpisode accepts a purely coordinate-based filename
// only within an exact title folder and optional explicit season directory.
func ResolveParentWithNumberedEpisode(ctx WorkContext, sourceOrigin, parentPath, fileName string) ResolveResult {
	if !NumberOnlyFilename(fileName) {
		return ResolveResult{Reason: "numbered_episode_not_applicable"}
	}
	season, ep, ok := extractCoord(fileName)
	if !ok || (reSeasonEp.MatchString(fileName) && season <= 0) {
		return ResolveResult{Reason: "episode_coordinate_unproven"}
	}
	return resolveParentEpisode(ctx, sourceOrigin, parentPath, season, ep)
}

func seasonEvidence(s string) (int, bool, bool) {
	season := 0
	found := false
	for _, m := range reSeasonOnly.FindAllStringSubmatch(s, -1) {
		token := m[1]
		if token == "" {
			token = m[2]
		}
		n, _ := strconv.Atoi(token)
		if found && n != season {
			return season, true, true
		}
		season, found = n, true
	}
	return season, found, false
}

func resolveParentEpisode(ctx WorkContext, sourceOrigin, parentPath string, season, ep int) ResolveResult {
	if isMovieWork(ctx) || ep <= 0 || strings.ContainsAny(parentPath, "\\\x00") {
		return ResolveResult{Reason: "parent_identity_unproven"}
	}
	parent := strings.Trim(strings.TrimSpace(parentPath), "/")
	if parent == "" {
		return ResolveResult{Reason: "title_mismatch"}
	}
	parts := strings.Split(parent, "/")
	for _, part := range parts {
		if part == "" || part == "." || part == ".." || movieExtraToken.MatchString(part) {
			return ResolveResult{Reason: "parent_identity_unproven"}
		}
		if _, reason, _ := matchWorkTitleOrAnchor(ctx, normalizeTitle(part)); reason != "" {
			return ResolveResult{Reason: reason}
		}
	}
	titleIndex := len(parts) - 1
	if m := strictSeasonFolder.FindStringSubmatch(parts[titleIndex]); m != nil {
		token := m[1]
		if token == "" {
			token = m[2]
		}
		folderSeason, _ := strconv.Atoi(token)
		if folderSeason <= 0 || (season > 0 && season != folderSeason) {
			return ResolveResult{Reason: "parent_season_conflict"}
		}
		season = folderSeason
		titleIndex--
	}
	if titleIndex < 0 {
		return ResolveResult{Reason: "title_mismatch"}
	}
	for _, ancestor := range parts[:titleIndex] {
		if strictSeasonFolder.MatchString(ancestor) {
			return ResolveResult{Reason: "parent_season_conflict"}
		}
	}

	titleKey := normalizeTitle(parts[titleIndex])
	// Only the immediate work folder (or its direct season child) is evidence.
	// A broader collection's title must never confer identity on descendants.
	var anchor *ExternalAnchor
	for i := range ctx.Anchors {
		a := &ctx.Anchors[i]
		if !a.Active {
			continue
		}
		for _, label := range append([]string{a.Title}, a.Aliases...) {
			if key := normalizeTitle(label); key != "" && key == titleKey {
				if anchor != nil && anchor.ID != a.ID {
					return ResolveResult{Reason: "ambiguous_parent_anchor"}
				}
				anchor = a
				break
			}
		}
	}
	if anchor == nil && titleKey != normalizeTitle(ctx.Title) && (ctx.OriginalTitle == "" || titleKey != normalizeTitle(ctx.OriginalTitle)) {
		return ResolveResult{Reason: "title_mismatch"}
	}
	if folderSeason, found, conflict := seasonEvidence(parts[titleIndex]); conflict || (found && (folderSeason <= 0 || (season > 0 && folderSeason != season))) {
		return ResolveResult{Reason: "parent_season_conflict"}
	} else if found {
		season = folderSeason
	}
	return resolveEpisodeCoord(ctx, sourceOrigin, anchor, season, ep)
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
	ep := 0
	for _, m := range reBracketEp.FindAllStringSubmatch(text, -1) {
		e, _ := strconv.Atoi(m[1])
		if e <= 0 || (len(m[1]) == 4 && e >= 1900 && e <= 2099) {
			continue
		}
		if ep != 0 && ep != e {
			return 0, 0, false
		}
		ep = e
	}
	if ep > 0 {
		return 0, ep, true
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
