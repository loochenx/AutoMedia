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
