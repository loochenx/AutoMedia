package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"

	"automedia/internal/catalogrecovery"
	"automedia/internal/migration"
	"automedia/internal/storage/schema"
)

func main() {
	v6DB := flag.String("v6-db", "", "path to existing AutoMedia v6.8 SQLite database (opened strictly read-only)")
	v7Dir := flag.String("v7-dir", "data/v7-shadow", "target directory for v7.0 core.db and runtime.db")
	dryRun := flag.Bool("dry-run", true, "audit v6.8 database without writing v7.0 files")
	mediaRoot := flag.String("media-root", "", "read-only v6 STRM directory for signed path verification")
	localRoot := flag.String("local-root", "/media", "container STRM root")
	cloudRoot := flag.String("cloud-root", "/Media", "115 library root")
	signingKey := flag.String("signing-key", "", "existing v6 strm-sign.key")
	catalogOnly := flag.Bool("catalog-only", false, "compare offline v6 backup against an existing v7 core snapshot; never enqueue work")
	cutoff := flag.String("catalog-as-of", "", "archive capture time in RFC3339 with timezone (required for --catalog-only)")
	missingOnly := flag.Bool("missing-only", false, "existing-catalog repair: include only exact missing episodes, never inventory")
	expected := flag.Int("expected-count", 0, "independently approved number of missing records")
	planOut := flag.String("write-manifest", "", "preview only: create review manifest (new file; no overwrite)")
	planIn := flag.String("manifest", "", "exact reviewed missing-only manifest")
	planSum := flag.String("manifest-sha256", "", "digest independently recorded when approving the manifest")
	flag.Parse()
	fail := func(msg string) { fmt.Fprintln(os.Stderr, msg); os.Exit(2) }
	if *catalogOnly {
		if !*missingOnly || *expected <= 0 {
			fail("--catalog-only requires --missing-only and --expected-count > 0")
		}
		if (*planIn == "") != (*planSum == "") || (*planOut != "" && (*planIn != "" || !*dryRun)) || (!*dryRun && *planIn == "") {
			fail("use --write-manifest with dry-run; supply --manifest and --manifest-sha256 to compare or apply")
		}
	} else if *missingOnly || *expected != 0 || *planIn != "" || *planOut != "" || *planSum != "" {
		fail("missing-only repair flags require --catalog-only")
	}

	if *v6DB == "" {
		fmt.Fprintln(os.Stderr, "usage: automedia-migrate --v6-db <path> [--v7-dir <dir>] [--dry-run=true|false]")
		os.Exit(2)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()

	var captured time.Time
	if *cutoff != "" {
		var err error
		captured, err = time.Parse(time.RFC3339, *cutoff)
		if err != nil || schema.CanonicalCreationTime(*cutoff) == "" || captured.After(time.Now()) {
			fmt.Fprintln(os.Stderr, "invalid source snapshot time")
			os.Exit(2)
		}
	}
	if *catalogOnly {
		opts := catalogrecovery.MissingOptions{Expected: *expected, ApprovedSHA256: *planSum}
		if *planIn != "" {
			b, err := os.ReadFile(*planIn)
			if err != nil {
				fail(err.Error())
			}
			opts.Approved = b
		}
		r, err := catalogrecovery.ExistingMissing(ctx, *v6DB, *v7Dir, *dryRun, captured, opts)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		if *planOut != "" {
			raw, err := r.Manifest.Bytes()
			if err != nil {
				fail(err.Error())
			}
			if err = publishManifest(*planOut, bytes.NewReader(raw)); err != nil {
				fail(err.Error())
			}
		}
		if err = json.NewEncoder(os.Stdout).Encode(r); err != nil {
			fail(err.Error())
		}
		return
	}
	var media *migration.MediaPaths
	if *mediaRoot != "" || *signingKey != "" {
		media = &migration.MediaPaths{Mount: *mediaRoot, Local: *localRoot, Cloud: *cloudRoot, Key: *signingKey}
	}
	report, err := migration.ImportV6At(ctx, *v6DB, *v7Dir, *dryRun, media, captured)
	if err != nil {
		fmt.Fprintf(os.Stderr, "migration failed: %v\n", err)
		os.Exit(1)
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(report)
}

// Publish complete bytes under a fresh name. A failed write/sync/close cannot
// leave a partial destination; a competing publisher cannot replace the winner.
func publishManifest(path string, source io.Reader) error {
	f, err := os.CreateTemp(filepath.Dir(path), ".am-missing-manifest-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	defer f.Close()
	if _, err = io.Copy(f, source); err != nil {
		return err
	}
	if err = f.Sync(); err != nil {
		return err
	}
	if err = f.Close(); err != nil {
		return err
	}
	return os.Link(f.Name(), path)
}
