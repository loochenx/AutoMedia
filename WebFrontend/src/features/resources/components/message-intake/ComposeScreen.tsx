import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useMemo, useState } from "react";
import { Empty, ErrorState, Loading } from "../../../../shared/ui";
import { gapLabel, pickLabel, seasonLabel, useIntakeSubscriptions } from "./intakeShared";

export function ComposeScreen({
  text,
  setText,
  picked,
  toggle,
  onPreview,
  busy,
}: {
  text: string;
  setText: (value: string) => void;
  picked: Set<string>;
  toggle: (id: string) => void;
  onPreview: () => void;
  busy: boolean;
}) {
  const [query, setQuery] = useState("");
  const subscriptions = useIntakeSubscriptions();

  const options = useMemo(() => {
    const all = subscriptions.data || [];
    const wanted = query.trim().toLowerCase();
    return all
      .filter(
        item =>
          picked.has(item.id) ||
          (wanted ? item.title.toLowerCase().includes(wanted) : Number(item.missingCount || 0) > 0),
      )
      .sort((left, right) => Number(right.missingCount || 0) - Number(left.missingCount || 0));
  }, [subscriptions.data, query, picked]);

  return (
    <section className="pack-panel">
      <Label className="field-group">
        <span>消息原文</span>
        <Textarea
          id="message-text"
          rows={6}
          value={text}
          disabled={busy}
          aria-describedby="message-link-formats"
          placeholder="粘贴原文，保留链接、访问码和集数"
          onChange={event => setText(event.target.value)}
        />
      </Label>
      <p id="message-link-formats" className="form-hint">支持 115 分享、电驴和磁力链接。</p>
      <Label className="field-group">
        <span>比对哪几部</span>
        <Input
          id="message-subscription-search"
          value={query}
          placeholder="搜索订阅标题"
          onChange={event => setQuery(event.target.value)}
        />
      </Label>
      <p className="form-hint">至少选一部。</p>
      {subscriptions.isLoading ? (
        <Loading />
      ) : subscriptions.error ? (
        <ErrorState error={subscriptions.error} />
      ) : !options.length ? (
        <Empty hint={query ? "换个词再找找。" : "所有订阅都不缺东西，没什么可补的。"}>没有可选的订阅</Empty>
      ) : (
        <div className="pack-rows">
          {options.map(item => (
            <Label className={`pack-row${picked.has(item.id) ? " is-picked" : ""}`} key={item.id}>
              <span className="pack-pick">
                <NativeCheckbox
                  disabled={busy}
                  checked={picked.has(item.id)}
                  aria-label={pickLabel(item)}
                  onChange={() => toggle(item.id)}
                />
                <strong>{item.title}</strong>
              </span>
              <span className="pack-file">
                <span className="muted">{item.kind === "movie" ? "电影" : `${seasonLabel(item.season)}`}</span>
              </span>
              <span className="pack-meta">
                <span className="muted">{gapLabel(item)}</span>
              </span>
            </Label>
          ))}
        </div>
      )}
      <div className="pack-foot">
        <Button disabled={busy || !text.trim() || !picked.size} onClick={onPreview}>
          看看能补什么
        </Button>
      </div>
    </section>
  );
}
