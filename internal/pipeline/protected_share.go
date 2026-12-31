package pipeline

import (
	"context"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/identity"
)

// In a historically held work we cannot safely act on an inferred first
// episode, a range/pack, or an aliased numbering scheme. Require one explicit
// native coordinate and only familiar technical suffixes in the observed
// provider file name. The ordinary identity resolver must independently agree.
var explicitSingle = regexp.MustCompile(`(?i)^[ ._-]+(?:[12][0-9]{3}[ ._-]+)?S([0-9]{1,3})E([0-9]{1,4})(?:[ ._-]+(?:[0-9]{3,4}p|4k|uhd|hdr10|hdr|sdr|hevc|avc|x26[45]|h26[45]|10bit|8bit|web|webdl|dl|bluray))*\.(?:mkv|mp4|avi|mov|ts|m2ts|wmv|flv|webm)$`)

func protectedShareCoordinate(w identity.WorkContext, source string, f storage.RemoteFile) (string, bool) {
	if f.IsDir || !isVideoFileName(f.Name) || strings.ContainsAny(f.Name, "/\\\x00") {
		return "", false
	}
	if w.MediaType == "movie" {
		result := identity.ResolveDeterministically(w, identity.ResolveInput{SourceOrigin: source, RawText: f.Name})
		return result.CanonicalEpisodeID, result.Matched && result.CanonicalEpisodeID != ""
	}
	for _, title := range []string{w.Title, w.OriginalTitle} {
		if title == "" || len(f.Name) <= len(title) || !strings.EqualFold(f.Name[:len(title)], title) {
			continue
		}
		m := explicitSingle.FindStringSubmatch(f.Name[len(title):])
		if len(m) != 3 {
			continue
		}
		sn, se := strconv.Atoi(m[1])
		en, ee := strconv.Atoi(m[2])
		if se != nil || ee != nil || sn <= 0 || en <= 0 {
			continue
		}
		expected := identity.CanonicalEpisodeID(w.WorkID, identity.EpisodeCoord{Season: sn, Episode: en})
		resolved := identity.ResolveDeterministically(w, identity.ResolveInput{SourceOrigin: source, RawText: f.Name})
		if resolved.Matched && resolved.CanonicalEpisodeID == expected {
			return expected, true
		}
	}
	return "", false
}

func ManualCoordinate(w identity.WorkContext, f storage.RemoteFile) (string, bool) {
	return protectedShareCoordinate(w, "manual", f)
}

func (e *Executor) InspectShare(ctx context.Context, link string) ([]storage.RemoteFile, error) {
	reader, ok := e.acquirer.(interface {
		InspectShare(context.Context, string) ([]storage.RemoteFile, error)
	})
	if !ok || e.coord == nil {
		return nil, storage.ErrShareSelectionUnproven
	}
	var files []storage.RemoteFile
	err := e.coord.Do(ctx, pan115.PriorityP05Express, func(c context.Context) error {
		var err error
		files, err = reader.InspectShare(c, link)
		return err
	})
	return files, err
}

func selectProtectedFiles(ctx context.Context, req BatchExecutionRequest, files []storage.RemoteFile, validate func(context.Context, EpisodeOrderTarget) error) ([]string, error) {
	// Use only observed, leaf IDs. Pick at most one version per authorized
	// coordinate so a bundled share cannot smuggle unrelated episodes.
	candidates := append([]storage.RemoteFile(nil), files...)
	sort.SliceStable(candidates, func(i, j int) bool { return candidates[i].SizeBytes > candidates[j].SizeBytes })
	chosen := map[string]bool{}
	ids := []string{}
	for _, f := range candidates {
		ep, ok := protectedShareCoordinate(req.WorkCtx, req.SourceOrigin, f)
		if !ok || chosen[ep] {
			continue
		}
		t, wanted := req.Targets[ep]
		if !wanted || t.CanonicalEpisodeID != ep {
			continue
		}
		if len(req.SelectedFiles) > 0 {
			expected, ok := req.SelectedFiles[ep]
			if !ok || expected.RemoteID != f.RemoteID || expected.Name != f.Name || expected.SizeBytes != f.SizeBytes {
				continue
			}
		}
		if err := validate(ctx, t); err != nil {
			return nil, err
		}
		ids = append(ids, f.RemoteID)
		chosen[ep] = true
	}
	// Never submit only a subset of the frozen target set under the same
	// idempotency key. Wait for a share with exact safely selectable files.
	if len(chosen) == 0 || len(chosen) != len(req.Targets) {
		return nil, storage.ErrShareSelectionUnproven
	}
	return ids, nil
}
