package api

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"

	"automedia/internal/adapter/pansou"
)

func tgEvidenceDigest(title, link, code, kind string) string {
	raw, _ := json.Marshal([]string{title, link, code, kind})
	return fmt.Sprintf("%x", sha256.Sum256(raw))
}

// Only accept a recovered access code if it is derivable from the exact
// origin payload whose digest excluded an access code. The original proof
// remains immutable, and an arbitrary later edit never creates provenance.
func matchesTGEvidence(digest string, hit pansou.ResourceHit) bool {
	if digest == tgEvidenceDigest(hit.Title, hit.Link, hit.Password, hit.LinkType) {
		return true
	}
	return hit.Password != "" && hit.Password == extractAccessCodeFromURLOrTitle(hit.Link, hit.Title) &&
		digest == tgEvidenceDigest(hit.Title, hit.Link, "", hit.LinkType)
}
func tgChannelIdentity(ch persistedTelegramChannel) string {
	raw, _ := json.Marshal([]any{ch.ChannelID, ch.NumericID, ch.CreatedAt})
	return fmt.Sprintf("%x", sha256.Sum256(raw))
}
func tgSourceName(ch persistedTelegramChannel) string {
	if ch.Username != "" {
		return "tg:@" + ch.Username
	}
	return "tg:" + ch.Title
}

// Subscription discovery consumes existing local evidence only; it does not
// start a Telegram RPC, history read or channel sync.
func (s *Server) telegramCatalog(ctx context.Context, title string) (hits []pansou.ResourceHit, configured bool, err error) {
	if s.store == nil || s.store.Runtime == nil {
		return nil, false, nil
	}
	session, e := s.telegramUserClient().SyncSession()
	if e != nil {
		return nil, false, nil
	}
	owner := tgOwner(session)
	err = session.WithCurrent(func() error {
		channels, e := s.telegramChannels(ctx)
		if e != nil {
			return e
		}
		byID := map[string]persistedTelegramChannel{}
		var allowedIDs []string
		for _, ch := range channels {
			if !ch.Enabled || ch.owner != owner || ch.CreatedAt == "" {
				continue
			}
			byID[ch.ID] = ch
			allowedIDs = append(allowedIDs, ch.ID)
		}
		configured = len(allowedIDs) > 0
		if !configured || title == "" {
			return nil
		}
		ids, _ := json.Marshal(allowedIDs)
		// A username/time interval is not account provenance. Old index rows
		// remain browsable but cannot enter automatic candidate selection
		// without the exact binding from an authorized normal synchronization.
		rows, e := s.store.Runtime.ReadDB().QueryContext(ctx, `
 SELECT r.title,r.share_url,r.access_code,r.link_type,r.source_name,r.published_at,
        a.channel_key,a.channel_identity,a.evidence_digest
 FROM discovered_resource r JOIN telegram_resource_origin a ON a.resource_id=r.id AND a.owner=? AND a.channel_key IN (SELECT value FROM json_each(?))
 WHERE r.provider='telegram' AND r.work_id='' AND instr(lower(r.title),lower(?))>0
 ORDER BY r.published_at DESC,r.id,a.channel_key LIMIT 200`, owner, string(ids), title)
		if e != nil {
			return e
		}
		defer rows.Close()
		for rows.Next() {
			var h pansou.ResourceHit
			var key, channelIdentity, digest string
			if e = rows.Scan(&h.Title, &h.Link, &h.Password, &h.LinkType, &h.Source, &h.PublishedAt, &key, &channelIdentity, &digest); e != nil {
				return e
			}
			ch, allowed := byID[key]
			if !allowed || channelIdentity != tgChannelIdentity(ch) || !matchesTGEvidence(digest, h) {
				continue
			}
			h.Provider = "telegram"
			h.Source = tgSourceName(ch)
			h.SourceID = ch.ID
			h.SourceBinding = owner
			if strings.TrimSpace(h.Link) == "" {
				continue
			}
			hits = append(hits, h)
		}
		return rows.Err()
	})
	return hits, configured, err
}
