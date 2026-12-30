package pathmap

import (
	"errors"
	"testing"
)

func TestPathResolverAndMigrationPreview(t *testing.T) {
	r, err := NewResolver(Config{
		CloudLibraryRoot: "/Media",
		CloudTempRoot:    "/MediaTemp",
		CloudRecycleRoot: "/MediaRecycle",
		LocalSTRMRoot:    "/strm",
		EmbyMediaRoot:    "/emby/strm",
	})
	if err != nil {
		t.Fatalf("NewResolver failed: %v", err)
	}

	if got := r.IsolatedTempDir("tr-001"); got != "/MediaTemp/_am_job_tr-001" {
		t.Fatalf("IsolatedTempDir = %s", got)
	}

	strm, err := r.CloudToLocalSTRM("/Media/剧集/繁花/S01E01.mkv")
	if err != nil || strm != "/strm/剧集/繁花/S01E01.strm" {
		t.Fatalf("CloudToLocalSTRM = (%s, %v)", strm, err)
	}

	emby, err := r.LocalSTRMToEmby(strm)
	if err != nil || emby != "/emby/strm/剧集/繁花/S01E01.strm" {
		t.Fatalf("LocalSTRMToEmby = (%s, %v)", emby, err)
	}

	if _, err := r.CloudToLocalSTRM("/Other/foo.mkv"); !errors.Is(err, ErrOutsideRoot) {
		t.Fatalf("expected ErrOutsideRoot, got %v", err)
	}

	impact, err := PreviewMigration(Config{
		CloudLibraryRoot: "/MediaV2",
		CloudTempRoot:    "/MediaTemp",
		LocalSTRMRoot:    "/strm",
	}, []string{"/Media/a.mkv", "/MediaV2/b.mkv"})
	if err != nil {
		t.Fatalf("PreviewMigration failed: %v", err)
	}
	if impact.AffectedSTRMs != 1 || len(impact.UnmappablePaths) != 1 {
		t.Fatalf("unexpected impact: %+v", impact)
	}
}

func TestBoundLegacyLocalDirectory(t *testing.T) {
	r, err := NewResolver(Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: "/media"})
	if err != nil {
		t.Fatal(err)
	}
	cloud := "/Media/剧集/示例 (2025) [tmdbid=42]/Season 1/"
	local := "/media/剧集/示例 (2025) {tmdb-42}/Season 1/"
	binding, err := r.LocalBinding(cloud+"E1.mp4", local+"E1.strm", 42)
	if err != nil || binding != 42 {
		t.Fatal(binding, err)
	}
	if got, err := r.DeliverySTRM(cloud+"E2.mkv", binding); err != nil || got != local+"E2.strm" {
		t.Fatal(got, err)
	}
	if got, err := r.DeliverySTRM(cloud+"E2.mkv", 0); err != nil || got != "/media/剧集/示例 (2025) [tmdbid=42]/Season 1/E2.strm" {
		t.Fatal(got, err)
	}
	for _, bad := range []string{"剧集/示例/E1.strm", cloud + "E1.strm", cloud + "../Season 1/E1.mp4", "/Other/E1.mp4", cloud + "E2.mp4"} {
		if _, err := r.LocalBinding(bad, local+"E1.strm", 42); err == nil {
			t.Fatal("accepted", bad)
		}
	}
	if _, err := r.LocalBinding(cloud+"E1.mp4", local+"E1.strm", 43); err == nil {
		t.Fatal("wrong TMDB ID accepted")
	}
}
