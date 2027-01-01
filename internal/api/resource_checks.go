package api

import (
	"automedia/internal/adapter/pansou"
	"automedia/internal/resourcehealth"
	"context"
	"database/sql"
	"errors"
)

// Never let an unsolicited URL or conflicting reply label some other resource.
// All health writes and catalog projections commit together on runtime.db.
func (s *Server) recordLinkChecks(ctx context.Context, results []pansou.LinkCheck, ids map[string]string, version *resourcehealth.Version) (accepted []pansou.LinkCheck, available, dead int, err error) {
	seen := make(map[string]bool)
	err = s.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		for _, r := range results {
			id, ok := ids[r.URL]
			if !ok {
				continue
			}
			if seen[r.URL] {
				return errors.New("链接检查返回了重复结果")
			}
			seen[r.URL] = true
			state, e := resourcehealth.Observe(c, tx, r.URL, id, r.State, r.CacheHit || !r.CacheReported, version)
			if e != nil {
				return e
			}
			if state == resourcehealth.Dead && r.State != "bad" && r.State != "dead" && r.State != "invalid" {
				r.State = "dead"
				r.Summary = "保留已确认的链接失效记录"
			}
			accepted = append(accepted, r)
			if state == "available" {
				available++
			}
			if state == resourcehealth.Dead {
				dead++
			}
		}
		return nil
	})
	return
}
