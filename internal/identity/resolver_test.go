package identity

import "testing"

func TestGoldenFixturesResolver(t *testing.T) {
	season2 := 2

	t.Run("逆天邪神年番1 via Douban season anchor", func(t *testing.T) {
		ctx := WorkContext{
			WorkID:        "tv:235000",
			PrimaryTMDBID: 235000,
			Title:         "逆天邪神",
			Anchors: []ExternalAnchor{
				{
					ID:            "anc-douban-ntxs-2",
					PrimaryWorkID: "tv:235000",
					Provider:      ProviderDouban,
					ExternalID:    "36838657",
					Title:         "逆天邪神年番1",
					Aliases:       []string{"逆天邪神第二季"},
					MappedSeason:  &season2,
					Active:        true,
				},
			},
		}
		got := ResolveDeterministically(ctx, ResolveInput{
			SourceOrigin: "tg:guoman",
			RawText:      "逆天邪神年番1 第05集 4K HDR.mkv",
		})
		if !got.Matched || got.CanonicalEpisodeID != "tv:235000:S02E05" {
			t.Fatalf("unexpected result: %+v", got)
		}
		if got.MatchedAnchorID != "anc-douban-ntxs-2" {
			t.Fatalf("expected douban anchor id, got %s", got.MatchedAnchorID)
		}
	})

	t.Run("完美世界合集篇 blocked by tmdb_sibling", func(t *testing.T) {
		ctx := WorkContext{
			WorkID:        "tv:124000",
			PrimaryTMDBID: 124000,
			Title:         "完美世界",
			Siblings: []SiblingEntry{
				{SiblingTMDBID: 999001, Title: "完美世界合集篇", Marker: "合集篇", Role: SiblingBlocked},
			},
		}
		got := ResolveDeterministically(ctx, ResolveInput{
			SourceOrigin: "tg:guoman",
			RawText:      "完美世界合集篇 第12集 1080p.mkv",
		})
		if got.Matched {
			t.Fatalf("blocked sibling must never match primary work: %+v", got)
		}
	})

	t.Run("斩神 dual TMDB alias redirect", func(t *testing.T) {
		ctx := WorkContext{
			WorkID:        "tv:259231",
			PrimaryTMDBID: 259231,
			Title:         "斩神之凡尘神域",
			Anchors: []ExternalAnchor{
				{
					ID:            "anc-tmdb-zs2",
					PrimaryWorkID: "tv:259231",
					Provider:      ProviderTMDBAlias,
					ExternalID:    "326935",
					Title:         "斩神 第2季",
					Active:        true,
				},
			},
			Redirects: map[string]string{
				"tv:326935:S01E01": "tv:259231:S02E01",
			},
		}
		got := ResolveDeterministically(ctx, ResolveInput{
			SourceOrigin: "pansou",
			RawText:      "斩神 第2季 S01E01 2160p.mkv",
		})
		if !got.Matched || got.CanonicalEpisodeID != "tv:259231:S02E01" {
			t.Fatalf("expected redirect to primary S02E01, got %+v", got)
		}
	})

	t.Run("遮天 finite numbering segment accepts E179 and rejects E181", func(t *testing.T) {
		ctx := WorkContext{
			WorkID:        "tv:224839",
			PrimaryTMDBID: 224839,
			Title:         "遮天",
			Segments: []NumberingSegment{
				{
					ID:            "seg-zt-nianfan",
					WorkID:        "tv:224839",
					SourceOrigin:  "tg:guoman",
					SourceEpStart: 158,
					SourceEpEnd:   180,
					TargetSeason:  1,
					TargetEpStart: 158,
					Active:        true,
				},
			},
		}
		okRes := ResolveDeterministically(ctx, ResolveInput{
			SourceOrigin: "tg:guoman",
			RawText:      "遮天 EP179 4K.mkv",
		})
		if !okRes.Matched || okRes.CanonicalEpisodeID != "tv:224839:S01E179" {
			t.Fatalf("expected E179 match via finite segment, got %+v", okRes)
		}
	})
}

func TestNumberOnlyFilenamePositiveAndNegative(t *testing.T) {
	positives := []string{
		"S01E01.DDP5.1.Atmos.10bit.CHS-WEB.mkv",
		"EP05.2160p.WEB-DL.AV1.mkv",
		"第12集.1080p.mkv",
		"[08].1080p.flac.mkv",
	}
	for _, name := range positives {
		if !NumberOnlyFilename(name) {
			t.Errorf("expected NumberOnlyFilename(%q) = true", name)
		}
	}
	negatives := []string{
		"01.mkv",
		"1.mp4",
		"001.1080p.HEVC.AAC-Group.mkv",
		"Other Show S01E01.mkv",
		"2024.mkv",
		"1999.1080p.mkv",
		"2026.WEB-DL.mkv",
		"1080p.mkv",
		"Movie.2024.1080p.mkv",
		"01 Extra Feature.mkv",
	}
	for _, name := range negatives {
		if NumberOnlyFilename(name) {
			t.Errorf("expected NumberOnlyFilename(%q) = false", name)
		}
	}
}

func TestBareEpisodeFilenameAndParentResolution(t *testing.T) {
	for name, wantEp := range map[string]int{
		"01.mkv":                       1,
		"1.mp4":                        1,
		"001.1080p.HEVC.AAC-Group.mkv": 1,
	} {
		ep, ok := BareEpisodeFilename(name)
		if !ok || ep != wantEp {
			t.Errorf("BareEpisodeFilename(%q) = (%d, %v), want (%d, true)", name, ep, ok, wantEp)
		}
	}
	for _, name := range []string{"2024.mkv", "1999.1080p.mkv", "00.mkv", "Other Show 01.mkv"} {
		if ep, ok := BareEpisodeFilename(name); ok {
			t.Errorf("BareEpisodeFilename(%q) = (%d, true), want false", name, ep)
		}
	}

	season2 := 2
	zangHai := WorkContext{WorkID: "tv:1001", PrimaryTMDBID: 1001, Title: "藏海传", MediaType: "tv"}
	if got := ResolveParentWithBareEpisode(zangHai, "pansou", "/藏海传", "01.mkv"); !got.Matched || got.CanonicalEpisodeID != "tv:1001:S01E01" {
		t.Fatalf("/藏海传/01.mkv got %+v", got)
	}
	if got := ResolveParentWithBareEpisode(zangHai, "pansou", "/藏海传", "2024.mkv"); got.Matched {
		t.Fatalf("year filename must not match: %+v", got)
	}
	if got := ResolveParentWithBareEpisode(zangHai, "pansou", "/其他剧", "01.mkv"); got.Matched {
		t.Fatalf("competing title must not match: %+v", got)
	}

	show := WorkContext{WorkID: "tv:1002", PrimaryTMDBID: 1002, Title: "剧名", MediaType: "tv"}
	if got := ResolveParentWithBareEpisode(show, "pansou", "/剧名/Season 2", "05.1080p.HEVC.AAC-HDS.mkv"); !got.Matched || got.CanonicalEpisodeID != "tv:1002:S02E05" {
		t.Fatalf("/剧名/Season 2/05 got %+v", got)
	}

	ntxs := WorkContext{
		WorkID:        "tv:235000",
		PrimaryTMDBID: 235000,
		Title:         "逆天邪神",
		MediaType:     "tv",
		Anchors: []ExternalAnchor{{
			ID: "anc-douban", PrimaryWorkID: "tv:235000", Provider: ProviderDouban,
			ExternalID: "36838657", Title: "逆天邪神年番1", MappedSeason: &season2, Active: true,
		}},
	}
	if got := ResolveParentWithBareEpisode(ntxs, "tg:guoman", "/逆天邪神年番1", "05.mkv"); !got.Matched || got.CanonicalEpisodeID != "tv:235000:S02E05" {
		t.Fatalf("douban anchor bare ep got %+v", got)
	}

	wanmei := WorkContext{
		WorkID: "tv:124000", PrimaryTMDBID: 124000, Title: "完美世界", MediaType: "tv",
		Siblings: []SiblingEntry{{SiblingTMDBID: 999001, Title: "完美世界合集篇", Marker: "合集篇", Role: SiblingBlocked}},
	}
	if got := ResolveParentWithBareEpisode(wanmei, "tg:guoman", "/完美世界合集篇", "01.mkv"); got.Matched {
		t.Fatalf("blocked sibling must reject bare ep: %+v", got)
	}

	movie := WorkContext{WorkID: "movie:555", PrimaryTMDBID: 555, Title: "电影", MediaType: "movie"}
	if got := ResolveParentWithBareEpisode(movie, "pansou", "/电影", "01.mkv"); got.Matched {
		t.Fatalf("movie work must reject bare ep: %+v", got)
	}
}

func TestParentNumberingRequiresDirectWorkAndConsistentSeason(t *testing.T) {
	w := WorkContext{WorkID: "tv:123", Title: "示例剧", MediaType: "tv"}
	for _, p := range []string{"/示例剧/花絮", "/示例剧/S01/S02", "/示例剧/Season 0", "/示例剧与其他作品合集/无关剧/Season 2", "/其他剧/示例剧/Extras", "/示例剧/S1/S1"} {
		if got := ResolveParentWithBareEpisode(w, "tg", p, "01.mkv"); got.Matched {
			t.Errorf("ambiguous path %q: %+v", p, got)
		}
		if got := ResolveParentWithNumberedEpisode(w, "tg", p, "S01E01.mkv"); got.Matched {
			t.Errorf("ambiguous numbered path %q: %+v", p, got)
		}
	}
	if got := ResolveParentWithNumberedEpisode(w, "tg", "/示例剧/Season 2", "S01E01.mkv"); got.Matched {
		t.Fatalf("contradictory season: %+v", got)
	}
	if got := ResolveParentWithNumberedEpisode(w, "tg", "/示例剧/Season 2", "EP05.mkv"); !got.Matched || got.CanonicalEpisodeID != "tv:123:S02E05" {
		t.Fatalf("valid path: %+v", got)
	}
}

func TestScopedNumberingAndExplicitSeasonContradictions(t *testing.T) {
	w := WorkContext{WorkID: "tv:123", Title: "示例剧"}
	w.Segments = []NumberingSegment{{ID: "scoped", Active: true, SourceOrigin: "channel-A", SourceEpStart: 1, SourceEpEnd: 2, TargetSeason: 2, TargetEpStart: 1}}
	for _, origin := range []string{"", "channel-B"} {
		if got := ResolveDeterministically(w, ResolveInput{SourceOrigin: origin, RawText: "示例剧 S01E01"}); !got.Matched || got.CanonicalEpisodeID != "tv:123:S01E01" {
			t.Fatalf("wrong provenance %q: %+v", origin, got)
		}
	}
	if got := ResolveDeterministically(w, ResolveInput{SourceOrigin: "channel-A", RawText: "示例剧 第1集"}); !got.Matched || got.CanonicalEpisodeID != "tv:123:S02E01" {
		t.Fatalf("matching scoped evidence: %+v", got)
	}
	if got := ResolveDeterministically(w, ResolveInput{SourceOrigin: "channel-A", RawText: "示例剧 S01E01"}); got.Matched {
		t.Fatalf("unproven explicit season rewrite: %+v", got)
	}
	w.Segments = append(w.Segments, NumberingSegment{ID: "conflict", Active: true, SourceOrigin: "channel-A", SourceEpStart: 1, SourceEpEnd: 2, TargetSeason: 3, TargetEpStart: 1})
	if got := ResolveDeterministically(w, ResolveInput{SourceOrigin: "channel-A", RawText: "示例剧 第1集"}); got.Matched {
		t.Fatalf("conflicting segments: %+v", got)
	}
	season2 := 2
	w.Segments = nil
	w.Anchors = []ExternalAnchor{{ID: "anchor", Title: "示例剧年番", Active: true, MappedSeason: &season2}}
	if got := ResolveDeterministically(w, ResolveInput{RawText: "示例剧年番 S03E01"}); got.Matched {
		t.Fatalf("mapped anchor conflicts: %+v", got)
	}
	if got := ResolveDeterministically(w, ResolveInput{RawText: "示例剧 S00E01"}); got.Matched {
		t.Fatalf("special season: %+v", got)
	}
	if got := ResolveDeterministically(w, ResolveInput{RawText: "示例剧 第2季 S03E01"}); got.Matched {
		t.Fatalf("textual season conflicts: %+v", got)
	}
	if got := ResolveDeterministically(w, ResolveInput{RawText: "［GM-Team］［国漫］示例剧第2季］［2026］［36］［HEVC］［GB］［4K］"}); !got.Matched || got.CanonicalEpisodeID != "tv:123:S02E36" {
		t.Fatalf("Chinese season/episode caption: %+v", got)
	}
}

func TestScopedRuleWithoutSourceDoesNotInferUnknownCoordinate(t *testing.T) {
	w := WorkContext{WorkID: "tv:1", Title: "剧名", Segments: []NumberingSegment{{ID: "channel-alias", Active: true, SourceOrigin: "tg:trusted", SourceEpStart: 1, SourceEpEnd: 5, TargetSeason: 2, TargetEpStart: 1}}}
	if got := ResolveDeterministically(w, ResolveInput{RawText: "剧名 第1集"}); got.Matched {
		t.Fatalf("missing origin guessed numbering: %+v", got)
	}
}

func TestAliasRedirectWithVerifiedMigratedCoordinate(t *testing.T) {
	w := WorkContext{WorkID: "tv:1", Title: "剧名", Anchors: []ExternalAnchor{{ID: "alias", Provider: ProviderTMDBAlias, Title: "剧名别名", ExternalID: "2", Active: true}}, Redirects: map[string]string{"tv:2:S01E01": "migrated-native-id"}}
	if got := ResolveDeterministically(w, ResolveInput{RawText: "剧名别名 S01E01"}); got.Matched {
		t.Fatalf("unverified target ID accepted: %+v", got)
	}
	w.RedirectCoordinates = map[string]EpisodeCoord{"migrated-native-id": {Season: 2, Episode: 3}}
	if got := ResolveDeterministically(w, ResolveInput{RawText: "剧名别名 S01E01"}); !got.Matched || got.CanonicalEpisodeID != "migrated-native-id" || got.Coord != (EpisodeCoord{Season: 2, Episode: 3}) {
		t.Fatalf("verified redirected coordinate omitted: %+v", got)
	}
}
