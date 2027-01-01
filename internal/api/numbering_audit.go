package api

import (
	"database/sql"
	"encoding/json"
	"net/http"
	"regexp"
	"strconv"
	"strings"
)

// Only a single explicit coordinate following the exact work title, and known technical
// suffixes, qualify. Packs, conflicting coordinates, free-form numbers and URLs do not.
var sourceSingleSuffix = regexp.MustCompile(`(?i)^[ ._-]+(?:[12][0-9]{3}[ ._-]+)?S([0-9]{1,3})E([0-9]{1,4})(?:[ ._-]+(?:[0-9]{3,4}p|4k|uhd|hdr10|hdr|sdr|hevc|avc|x26[45]|h26[45]|10bit|8bit|web|dl|webdl|bluray))*(?:\.(?:mkv|mp4|avi|mov|ts|m2ts|wmv|webm))?$`)
var exactBinding = regexp.MustCompile(`^S([0-9]{1,3})E([0-9]{1,4})$`)

func explicitSource(title string, names ...string) (int, int, bool) {
	if strings.ContainsAny(title, "/\\\x00") {
		return 0, 0, false
	}
	for _, n := range names {
		if n == "" || len(n) >= len(title) || !strings.EqualFold(title[:len(n)], n) {
			continue
		}
		m := sourceSingleSuffix.FindStringSubmatch(title[len(n):])
		if len(m) != 3 {
			continue
		}
		s, _ := strconv.Atoi(m[1])
		e, _ := strconv.Atoi(m[2])
		if s > 0 && e > 0 {
			return s, e, true
		}
	}
	return 0, 0, false
}

type auditAsset struct {
	Asset, Work, Ep, Order, Transfer, Remote, Account, Title, Original string
	Season, Episode                                                    int
}

func (s *Server) handleNumberingAudit(w http.ResponseWriter, r *http.Request) {
	limit, offset, ok := evidencePage(w, r, 30)
	if !ok {
		return
	}
	if s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		numberReadError(w)
		return
	}
	ctx := r.Context()
	rows, e := s.store.Core.ReadDB().QueryContext(ctx, `SELECT a.id,a.work_id,a.episode_id,coalesce(p.order_id,''),coalesce(p.transfer_id,''),a.remote_id,coalesce(p.account_binding,''),w.title,w.original_title,m.season_number,m.episode_number
 FROM media_asset a JOIN media_episode m ON m.id=a.episode_id AND m.work_id=a.work_id JOIN media_work w ON w.id=a.work_id AND w.media_type='tv'
 LEFT JOIN asset_delivery_receipt p ON p.asset_id=a.id AND p.work_id=a.work_id AND p.episode_id=a.episode_id AND p.provider=a.provider AND p.provider='pan115' AND p.remote_id=a.remote_id AND p.remote_path=a.remote_path AND p.strm_path=a.strm_path
 WHERE a.status='active' ORDER BY a.id`)
	if e != nil {
		numberReadError(w)
		return
	}
	defer rows.Close()
	runtime, e := s.store.Runtime.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if e != nil {
		numberReadError(w)
		return
	}
	defer runtime.Rollback()
	items := []map[string]any{}
	checked, unknown, total := 0, 0, 0
	batch := []auditAsset{}
	flush := func() error {
		if len(batch) == 0 {
			return nil
		}
		data, err := json.Marshal(batch)
		if err != nil {
			return err
		}
		// Join the exact receipt, order, account, transfer and immutable remote file ID.
		// The formal name is system-generated and is never evidence for the source name.
		obs, err := runtime.QueryContext(ctx, `SELECT CAST(b.key AS INTEGER),min(json_extract(f.value,'$.name'))
 FROM json_each(?) b JOIN transfer_execution t ON t.id=json_extract(b.value,'$.Transfer') AND t.provider='pan115'
 JOIN acquisition_order o ON o.id=json_extract(b.value,'$.Order') AND o.work_id=json_extract(b.value,'$.Work') AND o.canonical_episode_id=json_extract(b.value,'$.Ep')
 JOIN order_transfer_link l ON l.order_id=o.id AND l.transfer_id=t.id
 JOIN json_each(CASE WHEN json_valid(t.received_files_json) THEN t.received_files_json ELSE '[]' END) f
 WHERE t.isolated_dir_cid NOT IN ('','0') AND json_extract(CASE WHEN json_valid(t.permit_json) THEN t.permit_json ELSE '{}' END,'$.account')=json_extract(b.value,'$.Account')
 AND json_extract(CASE WHEN f.type='object' THEN f.value ELSE '{}' END,'$.id')=json_extract(b.value,'$.Remote')
 GROUP BY b.key HAVING count(*)=1 AND min(json_extract(f.value,'$.isDir'))=0 AND min(json_extract(f.value,'$.state'))='received' AND min(json_type(f.value,'$.name'))='text' ORDER BY CAST(b.key AS INTEGER)`, string(data))
		if err != nil {
			return err
		}
		defer obs.Close()
		compared := 0
		for obs.Next() {
			var i int
			var name string
			if err = obs.Scan(&i, &name); err != nil {
				return err
			}
			a := batch[i]
			sn, en, valid := explicitSource(name, a.Title, a.Original)
			if !valid {
				continue
			}
			compared++
			if sn == a.Season && en == a.Episode {
				continue
			}
			if total >= offset && len(items) < limit {
				items = append(items, map[string]any{"assetId": a.Asset, "taskId": a.Order, "title": a.Title, "declaredSeason": sn, "declaredEpisode": en, "outputSeason": a.Season, "episode": a.Episode})
			}
			total++
		}
		if err = obs.Err(); err != nil {
			return err
		}
		checked += compared
		unknown += len(batch) - compared
		batch = batch[:0]
		return nil
	}
	for rows.Next() {
		var a auditAsset
		if e = rows.Scan(&a.Asset, &a.Work, &a.Ep, &a.Order, &a.Transfer, &a.Remote, &a.Account, &a.Title, &a.Original, &a.Season, &a.Episode); e != nil {
			numberReadError(w)
			return
		}
		if a.Order == "" || a.Account == "" || a.Season <= 0 || a.Episode <= 0 {
			unknown++
			continue
		}
		batch = append(batch, a)
		if len(batch) == 100 {
			if e = flush(); e != nil {
				numberReadError(w)
				return
			}
		}
	}
	if rows.Err() != nil || flush() != nil || runtime.Commit() != nil {
		numberReadError(w)
		return
	}
	state := "checked"
	if checked == 0 {
		state = "unverified"
	} else if unknown > 0 {
		state = "partial"
	}
	WriteJSON(w, 200, map[string]any{"state": state, "checked": checked, "unverified": unknown, "total": total, "items": items})
}
func numberReadError(w http.ResponseWriter) { problem(w, 503, "暂时无法核对本地编号记录") }
