package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"time"

	"automedia/internal/catalogrecovery"
	"automedia/internal/migration"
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
	flag.Parse()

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
		if err != nil || captured.After(time.Now()) {
			fmt.Fprintln(os.Stderr, "invalid source snapshot time")
			os.Exit(2)
		}
	}
	if *catalogOnly {
		r, err := catalogrecovery.Existing(ctx, *v6DB, *v7Dir, *dryRun, captured)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		json.NewEncoder(os.Stdout).Encode(r)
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
