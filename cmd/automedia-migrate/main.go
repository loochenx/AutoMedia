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
	flag.Parse()

	if *v6DB == "" {
		fmt.Fprintln(os.Stderr, "usage: automedia-migrate --v6-db <path> [--v7-dir <dir>] [--dry-run=true|false]")
		os.Exit(2)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()

	report, err := migration.RunV6ShadowMigration(ctx, *v6DB, *v7Dir, *dryRun)
	if err != nil {
		fmt.Fprintf(os.Stderr, "migration failed: %v\n", err)
		os.Exit(1)
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(report)
}
