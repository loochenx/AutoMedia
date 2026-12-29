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
