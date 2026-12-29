package identity

import "testing"

func TestResolveMovieReturnsS00E00(t *testing.T) {
	ctx := WorkContext{
		WorkID:        "movie:12345",
		Title:         "沙丘2",
		OriginalTitle: "Dune Part Two",
		MediaType:     "movie",
	}
	res := ResolveDeterministically(ctx, ResolveInput{
		RawText: "沙丘2.2024.2160p.HDR.mkv",
	})
	if !res.Matched {
		t.Fatalf("expected movie match, got reason=%s", res.Reason)
	}
	if res.Coord.Season != 0 || res.Coord.Episode != 0 {
		t.Fatalf("expected S00E00 for movie, got S%02dE%02d", res.Coord.Season, res.Coord.Episode)
	}
}

func TestMovieReleaseIdentity(t *testing.T) {
	ctx := WorkContext{WorkID: "movie:1", Title: "流浪地球", OriginalTitle: "The Wandering Earth", Year: 2019}
	cases := map[string]bool{
		"流浪地球.2019.1080p.mkv":                     true,
		"流浪地球.The.Wandering.Earth.2019.1080p.mkv": true,
		"[阳光电影] 流浪地球.2019.1080p.mkv":              true,
		"流浪地球.IMAX.2019.2160p.mkv":                true,
		"流浪地球.BD1080P.国语中字.mkv":                   true,
		"流浪地球.x265.10bit.mkv":                     true,
		"流浪地球2.2023.mkv":                          false,
		"流浪地球.2.mkv":                              false,
		"流浪地球 (2023).mkv":                         false,
		"(2023) 流浪地球.1080p.mkv":                   false,
		"[2023] 流浪地球.1080p.mkv":                   false,
		"流浪地球.预告.mkv":                             false,
		"流浪地球.2019.预告.mkv":                        false,
		"流浪地球.2019.Trailer.1080p.mkv":             false,
		"流浪地球.2019.花絮.mkv":                        false,
		"[预告] 流浪地球.2019.1080p.mkv":                false,
		"【花絮】流浪地球.2019.1080p.mkv":                 false,
	}
	for name, want := range cases {
		if got := ResolveDeterministically(ctx, ResolveInput{RawText: name}); got.Matched != want {
			t.Errorf("%q: want=%v got=%+v", name, want, got)
		}
	}
}

func TestMovieTitleContainingYear(t *testing.T) {
	bladeRunner := WorkContext{WorkID: "movie:335984", Title: "银翼杀手2049", OriginalTitle: "Blade Runner 2049", Year: 2017}
	for name, want := range map[string]bool{
		"Blade.Runner.2049.2017.2160p.BluRay.mkv": true,
		"银翼杀手2049.2017.1080p.mkv":                 true,
		"Blade.Runner.2049.1080p.mkv":             true,
		"Blade.Runner.2049.2022.1080p.mkv":        false,
		"[2022] Blade.Runner.2049.1080p.mkv":      false,
	} {
		if got := ResolveDeterministically(bladeRunner, ResolveInput{RawText: name}); got.Matched != want {
			t.Errorf("%q: want=%v got=%+v", name, want, got)
		}
	}

	m1917 := WorkContext{WorkID: "movie:530915", Title: "1917", OriginalTitle: "1917", Year: 2019}
	for name, want := range map[string]bool{
		"1917.2019.1080p.BluRay.mkv": true,
		"1917.2021.1080p.mkv":        false,
	} {
		if got := ResolveDeterministically(m1917, ResolveInput{RawText: name}); got.Matched != want {
			t.Errorf("%q: want=%v got=%+v", name, want, got)
		}
	}
}

func TestNumberOnlyFilenameMatchesExtractableEpisodeFormats(t *testing.T) {
	for name, want := range map[string]bool{
		"S01E02.mkv":     true,
		"EP01.1080p.mp4": true,
		"第03集.mkv":       true,
		"[04].mkv":       true,
		"2024.mkv":       false,
		"01.mkv":         false,
		"其他剧.S01E02.mkv": false,
		"流浪地球.2019.mkv":  false,
	} {
		if got := NumberOnlyFilename(name); got != want {
			t.Errorf("NumberOnlyFilename(%q) = %v, want %v", name, got, want)
		}
	}
}
