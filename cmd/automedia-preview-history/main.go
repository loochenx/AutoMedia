// Offline, opt-in projection of v6 preview history into a stopped v7 copy.
// Does not load application configuration, provider clients or credentials.
package main

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"flag"
	"fmt"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"

	"automedia/internal/migration"
	"automedia/internal/storage/schema"
	_ "modernc.org/sqlite"
)

func inspect(f string) (string, error) {
	p, err := filepath.Abs(f)
	if err != nil {
		return "", err
	}
	st, err := os.Lstat(p)
	if err != nil || !st.Mode().IsRegular() {
		return "", fmt.Errorf("expected a cold regular database file")
	}
	for _, suffix := range []string{"-wal", "-shm", "-journal"} {
		if _, err := os.Lstat(p + suffix); !os.IsNotExist(err) {
			return "", fmt.Errorf("SQLite sidecar exists; use a stopped copy")
		}
	}
	h := sha256.New()
	r, err := os.Open(p)
	if err != nil {
		return "", err
	}
	defer r.Close()
	if _, err = io.Copy(h, r); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}
func dbURL(p, query string) string {
	abs, _ := filepath.Abs(p)
	return (&url.URL{Scheme: "file", Path: abs, RawQuery: query}).String()
}
func check(ctx context.Context, d *sql.DB) error {
	var result string
	err := d.QueryRowContext(ctx, "PRAGMA quick_check").Scan(&result)
	if err != nil || result != "ok" {
		return fmt.Errorf("database integrity not verified")
	}
	return nil
}
func run(ctx context.Context, src, srcSHA, target, targetSHA string) error {
	if src == "" || len(srcSHA) != 64 {
		return fmt.Errorf("source cold copy and approved sha256 required")
	}
	sum, err := inspect(src)
	if err != nil || sum != strings.ToLower(srcSHA) {
		return fmt.Errorf("source digest mismatch")
	}
	s, err := sql.Open("sqlite", dbURL(src, "mode=ro&immutable=1"))
	if err != nil {
		return err
	}
	defer s.Close()
	if err = check(ctx, s); err != nil {
		return err
	}
	rows, err := migration.CollectManualHistory(ctx, s)
	if err != nil {
		return err
	}
	if again, e := inspect(src); e != nil || again != sum {
		return fmt.Errorf("source copy changed")
	}
	missing := 0
	for _, r := range rows {
		if r.Status == "missing" {
			missing++
		}
	}
	if target == "" {
		fmt.Printf("read-only preview: %d records, %d missing details\n", len(rows), missing)
		return nil
	}
	sumT, err := inspect(target)
	if err != nil || len(targetSHA) != 64 || sumT != strings.ToLower(targetSHA) || sumT == sum {
		return fmt.Errorf("destination cold copy digest mismatch")
	}
	a, _ := os.Stat(src)
	b, _ := os.Stat(target)
	if a == nil || b == nil || os.SameFile(a, b) {
		return fmt.Errorf("source and destination must be distinct copies")
	}
	d, err := sql.Open("sqlite", dbURL(target, "mode=rw"))
	if err != nil {
		return err
	}
	defer d.Close()
	if err = check(ctx, d); err != nil {
		return err
	}
	var schemaCount int
	if err = d.QueryRowContext(ctx, `SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('job_run','transfer_execution','acquisition_order')`).Scan(&schemaCount); err != nil || schemaCount != 3 {
		return fmt.Errorf("destination is not v7 runtime.db")
	}
	tx, err := d.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, schema.RuntimeManualReview); err != nil {
		return err
	}
	if err = migration.ApplyManualHistory(ctx, tx, rows); err != nil {
		return err
	}
	if err = tx.Commit(); err != nil {
		return err
	}
	if err = check(ctx, d); err != nil {
		return err
	}
	fmt.Printf("copied historical records: %d, missing details: %d\n", len(rows), missing)
	return nil
}
func main() {
	src := flag.String("source-copy", "", "authorized closed v6 database copy")
	sum := flag.String("source-sha256", "", "independently recorded SHA-256")
	target := flag.String("target-copy", "", "optional closed v7 runtime copy, never live database")
	destSum := flag.String("target-sha256", "", "exact destination copy SHA-256")
	flag.Parse()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	if err := run(ctx, *src, *sum, *target, *destSum); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
