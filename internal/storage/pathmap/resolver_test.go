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
