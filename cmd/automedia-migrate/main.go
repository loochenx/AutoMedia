package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"time"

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
	flag.Parse()

	if *v6DB == "" {
		fmt.Fprintln(os.Stderr, "usage: automedia-migrate --v6-db <path> [--v7-dir <dir>] [--dry-run=true|false]")
		os.Exit(2)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()

	var media *migration.MediaPaths
	if *mediaRoot != "" || *signingKey != "" {
		media = &migration.MediaPaths{Mount: *mediaRoot, Local: *localRoot, Cloud: *cloudRoot, Key: *signingKey}
	}
	report, err := migration.ImportV6(ctx, *v6DB, *v7Dir, *dryRun, media)
	if err != nil {
		fmt.Fprintf(os.Stderr, "migration failed: %v\n", err)
		os.Exit(1)
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(report)
}
