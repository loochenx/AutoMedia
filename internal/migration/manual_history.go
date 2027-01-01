package migration

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"unicode"
)

// ManualHistoryRow is a read-only, redacted v6 receipt; it never grants
// provider, directory or replacement authority.
type ManualHistoryRow struct{ ID, Status, Summary, Digest string }
type oldPreview struct {
	Files   []oldPreviewFile `json:"files"`
	ApplyID string           `json:"applyJobId"`
}
type oldPreviewFile struct {
	FileID string `json:"fileId"`
	Status string `json:"status"`
	Source struct {
		Path string `json:"path"`
	} `json:"source"`
	Plan struct {
		CloudPath string `json:"cloudPath"`
	} `json:"plan"`
	Recycle []string          `json:"recycle"`
	Result  *oldPreviewResult `json:"result"`
}
type oldPreviewResult struct{ FileID, Status, ActualPath string }

func historyStatus(s string) string {
	switch s {
	case "queued", "running", "completed", "succeeded", "failed", "cancelled", "ready", "skipped", "imported", "needs_identification", "unknown_remote", "recycle", "partial", "pending", "moving", "organized", "blocked", "unsupported", "unverified", "selection_required":
		return s
	default:
		return "unverified"
	}
}
func historyPath(s string) string {
	// A displayed historical path is not a link, pickcode, cookie or secret.
	// Reject URI/query/token-like inputs instead of guessing redaction.
	if len(s) > 2048 || strings.ContainsAny(s, "?&#=@") || strings.Contains(s, ":") || strings.IndexFunc(s, unicode.IsControl) >= 0 {
		return ""
	}
	return s
}
func CollectManualHistory(ctx context.Context, src *sql.DB) ([]ManualHistoryRow, error) {
	var table int
	if err := src.QueryRowContext(ctx, `SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='job_run'`).Scan(&table); err != nil {
		return nil, err
	}
	if table == 0 {
		return []ManualHistoryRow{}, nil
	}
	rows, err := src.QueryContext(ctx, `SELECT id,state,COALESCE(metadata_json,'') FROM job_run WHERE kind='temp_import_preview' ORDER BY id`)
	if err != nil {
		return nil, err
	}
	type rawRow struct{ ID, State, Raw string }
	all := []rawRow{}
	for rows.Next() {
		var q rawRow
		if err = rows.Scan(&q.ID, &q.State, &q.Raw); err != nil {
			rows.Close()
			return nil, err
		}
		all = append(all, q)
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return nil, err
	}
	out := []ManualHistoryRow{}
	for _, q := range all {
		if q.ID == "" || len(q.ID) > 160 || strings.ContainsAny(q.ID, "/\\?&#=@:") || strings.IndexFunc(q.ID, unicode.IsControl) >= 0 {
			return nil, errors.New("invalid legacy preview identifier")
		}
		var data oldPreview
		rec := ManualHistoryRow{ID: q.ID, Status: "ready", Summary: "{}"}
		sum := sha256.Sum256([]byte(q.ID + "\x00" + q.State + "\x00" + q.Raw))
		rec.Digest = hex.EncodeToString(sum[:])
		if json.Unmarshal([]byte(q.Raw), &data) != nil || data.Files == nil {
			rec.Status = "missing"
			out = append(out, rec)
			continue
		}
		apply := map[string]oldPreviewResult{}
		num := map[string]int{}
		if data.ApplyID != "" {
			var resultRaw string
			er := src.QueryRowContext(ctx, `SELECT COALESCE(metadata_json,'') FROM job_run WHERE id=? AND kind='temp_import_apply'`, data.ApplyID).Scan(&resultRaw)
			if er != nil && !errors.Is(er, sql.ErrNoRows) {
				return nil, er
			}
			if er == nil {
				var m struct{ Files []oldPreviewResult }
				if json.Unmarshal([]byte(resultRaw), &m) == nil {
					for _, r := range m.Files {
						num[r.FileID]++
						apply[r.FileID] = r
					}
				}
				combined := sha256.Sum256([]byte(rec.Digest + "\x00" + resultRaw))
				rec.Digest = hex.EncodeToString(combined[:])
			}
		}
		fileCount := map[string]int{}
		for _, f := range data.Files {
			fileCount[f.FileID]++
		}
		items := []map[string]any{}
		for i, f := range data.Files {
			r := f.Result
			if f.FileID != "" && fileCount[f.FileID] == 1 && num[f.FileID] == 1 {
				a := apply[f.FileID]
				r = &a
			}
			recycle := []string{}
			for _, p := range f.Recycle {
				if p = historyPath(p); p != "" {
					recycle = append(recycle, p)
				}
			}
			item := map[string]any{"fileId": fmt.Sprintf("historical-%d", i+1), "source": map[string]string{"path": historyPath(f.Source.Path)}, "status": historyStatus(f.Status), "recycle": recycle}
			if p := historyPath(f.Plan.CloudPath); p != "" {
				item["plan"] = map[string]string{"cloudPath": p}
			}
			if r != nil {
				item["result"] = map[string]string{"status": historyStatus(r.Status), "actualPath": historyPath(r.ActualPath)}
			}
			items = append(items, item)
		}
		b, err := json.Marshal(map[string]any{"state": historyStatus(q.State), "items": items})
		if err != nil {
			return nil, err
		}
		rec.Summary = string(b)
		out = append(out, rec)
	}
	return out, nil
}

// ApplyManualHistory is intended only for a stopped, independently reviewed
// copy of runtime.db. Existing evidence is never overwritten.
func ApplyManualHistory(ctx context.Context, tx *sql.Tx, rows []ManualHistoryRow) error {
	for _, r := range rows {
		_, err := tx.ExecContext(ctx, `INSERT OR IGNORE INTO manual_import_history(id,status,summary_json,source_digest) VALUES(?,?,?,?)`, r.ID, r.Status, r.Summary, r.Digest)
		if err != nil {
			return err
		}
		var actual ManualHistoryRow
		if err = tx.QueryRowContext(ctx, `SELECT id,status,summary_json,source_digest FROM manual_import_history WHERE id=?`, r.ID).Scan(&actual.ID, &actual.Status, &actual.Summary, &actual.Digest); err != nil {
			return err
		}
		if actual != r {
			return errors.New("historical receipt differs; no overwrite allowed")
		}
	}
	return nil
}
