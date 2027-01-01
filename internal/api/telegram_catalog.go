package api

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"
	"time"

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
		byLabel := map[string]persistedTelegramChannel{}
		labels := map[string]int{}
		var allowedIDs, activeLabels []string
		for _, ch := range channels {
			label := tgSourceName(ch)
			labels[label]++
			if !ch.Enabled || ch.owner != owner || ch.CreatedAt == "" {
				continue
			}
			byID[ch.ID] = ch
			allowedIDs = append(allowedIDs, ch.ID)
			// Old indexes lack account/channel foreign keys. Unique public username
			// labels under the current bound whitelist may be read conservatively;
			// private name-only history is not proof of a channel's ownership.
			if ch.Username != "" && ch.LastSyncedAt != "" {
				byLabel[label] = ch
			}
		}
		for label := range byLabel {
			if labels[label] == 1 {
				activeLabels = append(activeLabels, label)
			}
		}
		configured = len(allowedIDs) > 0
		if !configured || title == "" {
			return nil
		}
		ids, _ := json.Marshal(allowedIDs)
		legacy, _ := json.Marshal(activeLabels)
		rows, e := s.store.Runtime.ReadDB().QueryContext(ctx, `
 SELECT r.title,r.share_url,r.access_code,r.link_type,r.source_name,r.published_at,r.created_at,
        COALESCE(a.channel_key,''),COALESCE(a.channel_identity,''),COALESCE(a.evidence_digest,'')
 FROM discovered_resource r LEFT JOIN telegram_resource_origin a ON a.resource_id=r.id AND a.owner=? AND a.channel_key IN (SELECT value FROM json_each(?))
 WHERE r.provider='telegram' AND r.work_id='' AND instr(lower(r.title),lower(?))>0
 AND (a.channel_key IS NOT NULL OR (NOT EXISTS(SELECT 1 FROM telegram_resource_origin p WHERE p.resource_id=r.id) AND r.source_name IN (SELECT value FROM json_each(?))))
 ORDER BY r.published_at DESC,r.id,a.channel_key LIMIT 200`, owner, string(ids), title, string(legacy))
		if e != nil {
			return e
		}
		defer rows.Close()
		for rows.Next() {
			var h pansou.ResourceHit
			var created, key, channelIdentity, digest string
			if e = rows.Scan(&h.Title, &h.Link, &h.Password, &h.LinkType, &h.Source, &h.PublishedAt, &created, &key, &channelIdentity, &digest); e != nil {
				return e
			}
			var ch persistedTelegramChannel
			if key != "" {
				ch = byID[key]
				if channelIdentity != tgChannelIdentity(ch) || !matchesTGEvidence(digest, h) {
					continue
				}
			} else {
				ch = byLabel[h.Source]
				start, e1 := time.Parse(time.RFC3339Nano, ch.CreatedAt)
				indexed, e2 := time.Parse(time.RFC3339Nano, created)
				updated, e3 := time.Parse(time.RFC3339Nano, ch.UpdatedAt)
				if e1 != nil || e2 != nil || e3 != nil || indexed.Before(start) || indexed.After(updated) {
					continue
				}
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
