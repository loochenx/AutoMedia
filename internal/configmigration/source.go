package configmigration

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"io"
	"strings"
)

const maxProjectionBytes = 8 << 20
const maxRows = 20000

// ReadSource is for a trusted offline collector. tx must be a read transaction
// on an immutable, checkpointed v6.8 snapshot whose DB digest was verified by
// the caller. SQLite rows below are projections, not a new full DB importer.
// refs is an authenticated presence-only index, not the contents of secrets.json.
func ReadSource(ctx context.Context, tx *sql.Tx, config []byte, refs map[string]bool, e Evidence, zone string) (Source, error) {
	if tx == nil || !e.valid() || !safeZone(zone) || len(config) > maxProjectionBytes || hash(config) != e.ConfigSHA256 {
		return Source{}, ErrEvidence
	}
	selected := map[string]bool{}
	for k, v := range refs {
		if AllowedCredentialRef(k) {
			selected[k] = v
		}
	}
	rb, _ := json.Marshal(selected)
	if hash(rb) != e.CredentialIndexSHA256 {
		return Source{}, ErrEvidence
	}
	var m map[string]json.RawMessage
	if !unambiguousJSON(config) || json.Unmarshal(config, &m) != nil || m == nil {
		return Source{}, ErrInput
	}
	s := Source{Evidence: e, Config: map[string]json.RawMessage{}, CredentialPresence: selected, ScheduleZone: zone}
	for k, v := range m {
		if !AllowedConfigKey(k) {
			s.OtherConfigFields++
			continue
		}
		if k == "httpProxy" {
			var val string
			if json.Unmarshal(v, &val) == nil && val != "" {
				v = json.RawMessage(`"configured"`)
			}
		}
		s.Config[k] = v
	}
	run := func(q string, one func(*sql.Rows) error) error {
		rows, err := tx.QueryContext(ctx, q)
		if err != nil {
			return ErrEvidence
		}
		defer rows.Close()
		for n := 0; rows.Next(); n++ {
			if n >= maxRows {
				return ErrInput
			}
			if err := one(rows); err != nil {
				return ErrInput
			}
		}
		if rows.Err() != nil {
			return ErrEvidence
		}
		return nil
	}
	err := run(`SELECT id,channel_id,title,coalesce(username,''),kind,coalesce(category,''),trust_score,enabled
 FROM telegram_channel ORDER BY id`, func(rows *sql.Rows) error {
		var v Channel
		var flag bool
		if err := rows.Scan(&v.ID, &v.Peer, &v.Title, &v.Username, &v.Kind, &v.Category, &v.Trust, &flag); err != nil {
			return err
		}
		v.Enabled = flag
		s.Channels = append(s.Channels, v)
		return nil
	})
	if err != nil {
		return Source{}, err
	}
	err = run(`SELECT id,name,kind,enabled,length(trim(credential_ref))>0,token_configured,enclosure_enabled FROM external_source ORDER BY id`,
		func(rows *sql.Rows) error {
			var v Feed
			if err := rows.Scan(&v.ID, &v.Name, &v.Kind, &v.Enabled, &v.HasPrivateReference, &v.TokenConfigured, &v.EnclosureEnabled); err != nil {
				return err
			}
			s.Feeds = append(s.Feeds, v)
			return nil
		})
	if err != nil {
		return Source{}, err
	}
	err = run(`SELECT id,cron,enabled FROM automation_schedule ORDER BY id`, func(rows *sql.Rows) error {
		var v Schedule
		if err := rows.Scan(&v.ID, &v.Cron, &v.Enabled); err != nil {
			return err
		}
		s.Schedules = append(s.Schedules, v)
		return nil
	})
	if err != nil {
		return Source{}, err
	}
	err = run(`SELECT root_id,interval_seconds,enabled FROM asset_scan_schedule ORDER BY root_id`, func(rows *sql.Rows) error {
		var v Inventory
		if err := rows.Scan(&v.RootID, &v.EverySeconds, &v.Enabled); err != nil {
			return err
		}
		s.Inventories = append(s.Inventories, v)
		return nil
	})
	if err != nil {
		return Source{}, err
	}
	return s, nil
}

// ReadEnvelope accepts a normalized private/offline projection, not raw
// secrets.json and not an apply request. Reject duplicate keys (including
// nested ones) rather than interpreting a different value from the reviewer.
func ReadEnvelope(r io.Reader) (Source, Target, error) {
	data, err := io.ReadAll(io.LimitReader(r, maxProjectionBytes+1))
	if err != nil || len(data) > maxProjectionBytes || !unambiguousJSON(data) {
		return Source{}, Target{}, ErrInput
	}
	var e struct {
		Source Source
		Target Target
	}
	d := json.NewDecoder(bytes.NewReader(data))
	d.DisallowUnknownFields()
	if err := d.Decode(&e); err != nil {
		return Source{}, Target{}, ErrInput
	}
	for k := range e.Source.Config {
		if !AllowedConfigKey(k) {
			return Source{}, Target{}, ErrInput
		}
	}
	for k := range e.Source.CredentialPresence {
		if !AllowedCredentialRef(k) {
			return Source{}, Target{}, ErrInput
		}
	}
	return e.Source, e.Target, nil
}

// DecodeProjectionObject rejects duplicate/case-aliased keys and trailing or
// excessively nested input before decoding a privately reviewed JSON object.
func DecodeProjectionObject(b []byte, dst any) error {
	trim := bytes.TrimSpace(b)
	if len(b) > maxProjectionBytes || len(trim) == 0 || trim[0] != '{' || !unambiguousJSON(b) {
		return ErrInput
	}
	d := json.NewDecoder(bytes.NewReader(b))
	d.DisallowUnknownFields()
	if err := d.Decode(dst); err != nil {
		return ErrInput
	}
	return nil
}

func unambiguousJSON(data []byte) bool {
	d := json.NewDecoder(bytes.NewReader(data))
	d.UseNumber()
	var visit func(int) bool
	visit = func(depth int) bool {
		if depth > 64 {
			return false
		}
		tok, err := d.Token()
		if err != nil {
			return false
		}
		switch tok {
		case json.Delim('{'):
			seen := map[string]bool{}
			for d.More() {
				k, err := d.Token()
				name, ok := k.(string)
				name = strings.ToLower(name)
				if err != nil || !ok || seen[name] || !visit(depth+1) {
					return false
				}
				seen[name] = true
			}
			end, err := d.Token()
			return err == nil && end == json.Delim('}')
		case json.Delim('['):
			for d.More() {
				if !visit(depth + 1) {
					return false
				}
			}
			end, err := d.Token()
			return err == nil && end == json.Delim(']')
		}
		return true
	}
	if !visit(0) {
		return false
	}
	_, err := d.Token()
	return err == io.EOF
}
