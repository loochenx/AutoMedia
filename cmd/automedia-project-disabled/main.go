// Rehearses four exact legacy projections. The helper never writes the source
// or production databases. The parent consumes the private pipe locally on the
// NAS, never logs its body.
package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	_ "modernc.org/sqlite"
	"net/url"
	"os"
	"path/filepath"
	"time"
)

var projections = []string{
	"select id,channel_id,title,coalesce(username,''),kind,coalesce(category,''),trust_score,enabled from telegram_channel",
	"select id,name,kind,enabled,address,credential_ref,token_configured,enclosure_enabled from external_source",
	"select id,cron,enabled from automation_schedule",
	"select root_id,interval_seconds,enabled from asset_scan_schedule",
}

func project(path string, out io.Writer) error {
	fail := errors.New("unsupported cold backup")
	if !filepath.IsAbs(path) {
		return fail
	}
	a, e := filepath.EvalSymlinks(path)
	if e != nil || a != path {
		return fail
	}
	f, e := os.Stat(path)
	if e != nil || !f.Mode().IsRegular() {
		return fail
	}
	for _, suffix := range []string{"-wal", "-journal"} {
		s, e := os.Lstat(path + suffix)
		if e == nil && (!s.Mode().IsRegular() || s.Size() != 0) || e != nil && !os.IsNotExist(e) {
			return fail
		}
	}
	u := url.URL{Scheme: "file", Path: path, RawQuery: "mode=ro&immutable=1&_pragma=query_only(1)&_pragma=trusted_schema(0)"}
	d, e := sql.Open("sqlite", u.String())
	if e != nil {
		return fail
	}
	defer d.Close()
	d.SetMaxOpenConns(1)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	tx, e := d.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if e != nil {
		return fail
	}
	defer tx.Rollback()
	var ok string
	if e := tx.QueryRowContext(ctx, "PRAGMA quick_check").Scan(&ok); e != nil || ok != "ok" {
		return fail
	}
	fk, e := tx.QueryContext(ctx, "PRAGMA foreign_key_check")
	if e != nil {
		return fail
	}
	issue := fk.Next() || fk.Err() != nil
	fk.Close()
	if issue {
		return fail
	}
	all := [][][]any{}
	for i, q := range projections {
		rows, e := tx.QueryContext(ctx, q)
		if e != nil {
			return fail
		}
		cols, e := rows.Columns()
		if e != nil {
			rows.Close()
			return fail
		}
		group := [][]any{}
		for rows.Next() {
			v := make([]any, len(cols))
			p := make([]any, len(v))
			for j := range v {
				p[j] = &v[j]
			}
			if rows.Scan(p...) != nil {
				rows.Close()
				return fail
			}
			group = append(group, v)
			if len(group) > []int{19, 5, 3, 1}[i] {
				rows.Close()
				return fail
			}
		}
		if rows.Err() != nil || rows.Close() != nil {
			return fail
		}
		all = append(all, group)
	}
	return json.NewEncoder(out).Encode(all)
}
func main() {
	if len(os.Args) == 4 && (os.Args[1] == "target-actual" || os.Args[1] == "cold-preview" || os.Args[1] == "cold-build") {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
		defer cancel()
		if e := actualTarget(ctx, os.Args[1], os.Args[2], os.Args[3], os.Stdin, os.Stdout); e != nil {
			os.Stderr.WriteString("actual mount, frozen snapshot or approval invalid\n")
			os.Exit(2)
		}
		return
	}
	st, e := os.Stdout.Stat()
	if e != nil || st.Mode()&os.ModeNamedPipe == 0 || len(os.Args) != 2 || project(os.Args[1], os.Stdout) != nil {
		os.Stderr.WriteString("cold backup projection not available\n")
		os.Exit(1)
	}
}
