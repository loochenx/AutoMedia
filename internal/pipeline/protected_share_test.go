package pipeline

import (
	"automedia/internal/adapter/storage"
	"automedia/internal/identity"
	"context"
	"errors"
	"reflect"
	"testing"
)

func TestProtectedShareSelectsExactProviderLeafTargets(t *testing.T) {
	const id = "tv:12:S01E01"
	req := BatchExecutionRequest{WorkCtx: identity.WorkContext{WorkID: "tv:12", Title: "Fixture"}, Targets: map[string]EpisodeOrderTarget{id: {CanonicalEpisodeID: id}}}
	validate := func(context.Context, EpisodeOrderTarget) error { return nil }
	good := storage.RemoteFile{RemoteID: "100", Name: "Fixture.S01E01.2160p.mkv", SizeBytes: 2000}
	cases := []storage.RemoteFile{
		{RemoteID: "2", Name: "Fixture.S01E02.mkv"},
		{RemoteID: "3", Name: "Fixture.S01E01-S01E02.mkv"},
		{RemoteID: "4", Name: "Fixture.S01E01E02.mkv"},
		{RemoteID: "5", Name: "Fixture.S01E01-02.mkv"},
		{RemoteID: "6", Name: "Fixture.S01E01.合集.mkv"},
		{RemoteID: "7", Name: "FixtureOther.S01E01.mkv"},
		{RemoteID: "8", Name: "Fixture.S01E01.mkv", IsDir: true},
		{RemoteID: "9", Name: "Fixture/S01E01.mkv"},
	}
	for _, bad := range cases {
		bad.SizeBytes = 9000
		got, err := selectProtectedFiles(context.Background(), req, []storage.RemoteFile{bad}, validate)
		if !errors.Is(err, storage.ErrShareSelectionUnproven) || len(got) != 0 {
			t.Errorf("ambiguous/unwanted file selected: %+v %v %v", bad, got, err)
		}
		got, err = selectProtectedFiles(context.Background(), req, []storage.RemoteFile{bad, good}, validate)
		if err != nil || !reflect.DeepEqual(got, []string{"100"}) {
			t.Errorf("real exact leaf not preserved when other content exists: %+v %v %v", bad, got, err)
		}
	}
	req.Targets["tv:12:S01E03"] = EpisodeOrderTarget{CanonicalEpisodeID: "tv:12:S01E03"}
	if got, err := selectProtectedFiles(context.Background(), req, []storage.RemoteFile{good}, validate); !errors.Is(err, storage.ErrShareSelectionUnproven) || len(got) != 0 {
		t.Fatalf("shrunk frozen target set %v %v", got, err)
	}
	good3 := storage.RemoteFile{RemoteID: "300", Name: "Fixture.S01E03.mkv"}
	if got, err := selectProtectedFiles(context.Background(), req, []storage.RemoteFile{good, good3}, validate); err != nil || len(got) != 2 {
		t.Fatalf("safe complete set not accepted: %v %v", got, err)
	}
}
