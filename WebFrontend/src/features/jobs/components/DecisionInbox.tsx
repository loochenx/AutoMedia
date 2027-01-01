import { Button } from "@/components/ui/button";
import { useQueries } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { Link, useLocation, useNavigationType } from "react-router-dom";
import { transferReviewLabels } from "../../../uiLabels";
import { api } from "../../../api";
import { Empty, ErrorState, Loading, Status } from "../../../shared/ui";
import { numberingCards, type NumberingPreview } from "../numberingDecisionGroups";
import { decisionHref, decisionTarget, fileDecisionLabel, type Decision, type DecisionScope, useDecisionInbox } from "../decisionInbox";

const listFocus = new Map<string, string>();
type Inbox = ReturnType<typeof useDecisionInbox>;
const kinds: Record<Decision["kind"], string> = { media: "媒体任务", job: "作业", import: "人工入库", upgrade: "洗版", wash:"洗版", recycle: "回收" };

const issues: Record<string, string> = {
  source_choice: "需要选择本集的下载来源",
  local_strm_conflict: "STRM 目标已有文件或目录未核实，未提交转存",
  episode_mapping: "季集编号待核对",
  original_transfer: transferReviewLabels.unknown.reason,
  ownership: "文件归属待确认",
  media_spec: "实际规格待核验",
  acquired_specs_mismatch:"规格不符，原版未换",
  version_choice: "有待比较版本",
  original_request: "原请求结果未确认",
  needs_identification: "作品待识别",
  recycle: "文件存在冲突",
  recycle_review: "文件待决定是否保留",
};

function opensInModal(item: Decision) {
  return item.kind === "media" && (
    (item.reason === "episode_mapping" && Boolean(item.subscriptionId) && item.season != null && Boolean(item.episode))
    || item.reason === "source_choice"
    || item.reason === "original_transfer"
    || item.reason === "original_file"
  );
}

export function DecisionInbox({ inbox, scope, search, canonical = false }: { inbox: Inbox; scope: DecisionScope; search: string; canonical?: boolean }) {
  const location = useLocation();
  const mode = useNavigationType();
  const panel = useRef<HTMLElement>(null);
  const restored = useRef("");
  const after = new URLSearchParams(search).get("after") || "";
  const start = new URLSearchParams(search);
  start.delete("after");
  const inboxPath = location.pathname === "/jobs/inbox" ? "/jobs/inbox" : "/jobs";
  const firstPage = inboxPath + (start.size ? "?" + start : "");
  const items = [...new Map(inbox.data?.pages.flatMap(page => page.items).map(item => [item.id, item])).values()];
  // Going through a task and a hard reload can evict older pages. Keep the
  // cursor that *opened* the clicked row's page, not the cursor after the row.
  const pageStart = new Map(inbox.data?.pages.flatMap((p,i) => p.items.map(item => [item.id,inbox.data?.pageParams[i]] as const)));
  // At most three visible, repeated shows. Preview reads only stored evidence,
  // is shared with the native reviewer, and is not refreshed by inbox polling.
  const frequencies = new Map<number, number>();
  if (canonical) {
    for (const row of items) {
      if (row.reason === "episode_mapping" && row.numberingTmdbId && row.numberingEpisodeId) {
        frequencies.set(row.numberingTmdbId, 1 + (frequencies.get(row.numberingTmdbId) || 0));
      }
    }
  }
  const works = [...frequencies].filter(([, count]) => count >= 2).slice(0, 3).map(([id]) => id);
  const previews = useQueries({
    queries: works.map(id => ({
      queryKey: ["source-numbering-review", id],
      queryFn: ({ signal }: { signal: AbortSignal }) => api<NumberingPreview>("/api/v1/episode-identities/" + id + "/source-numbering-review", { signal }),
      staleTime: 60_000,
      retry: false,
      refetchOnWindowFocus: false,
    })),
  });
  const proof = new Map<number, NumberingPreview>();
  previews.forEach((preview, i) => {
    if (preview.data) proof.set(works[i], preview.data);
  });
  const cards = numberingCards(items, proof);
  const total = inbox.data?.pages[0]?.total;
  const focus = typeof location.state?.reviewFocus === "string" ? location.state.reviewFocus : mode === "POP" ? listFocus.get(location.key) : undefined;
  useEffect(() => {
    if (!focus || !inbox.data || restored.current === location.key || !panel.current) return;
    const entries = Array.from(panel.current.querySelectorAll<HTMLAnchorElement>("a[data-decision-id]"));
    const target = entries.find(link => link.dataset.decisionId === focus) || (location.state?.reviewFocusExact ? null : entries[0]) || panel.current;
    target.focus({ preventScroll: true });
    target.scrollIntoView?.({ block: "nearest" });
    restored.current = location.key;
  }, [focus, inbox.data, location.key, location.state]);

  if (inbox.isLoading) return <Loading />;
  if (!inbox.data && inbox.error) {
    return (
      <>
        <ErrorState error={inbox.error} />
        {after && <Button asChild variant="ghost"><Link to={firstPage}>回到待办首页</Link></Button>}
      </>
    );
  }
  return (
    <section ref={panel} tabIndex={-1} className="resource-review-panel" aria-label="人工待办">
      {after && <div className="row-actions"><Button asChild variant="ghost"><Link to={firstPage}>回到待办首页</Link></Button></div>}
      {total != null && items.length < total && <p className="muted" aria-live="polite">已显示 {items.length} 项 · 共 {total} 项</p>}
      {!items.length ? <Empty>暂无待处理事项</Empty> : (
        <ul className="resource-review-list">
          {cards.map(({ members, proposal }, index) => {
            const item = members[0];
            const last = members[members.length - 1];
            const target = decisionTarget(item, scope);
            const kindLabel = item.id.startsWith("transfer:") ? "转存核对" : kinds[item.kind];
            const issue = item.reason === "original_file" ? fileDecisionLabel(item).reason
              : item.reason === "original_transfer" && item.transferReview
              ? transferReviewLabels[item.transferReview]?.reason ?? issues.original_transfer
              : issues[item.reason || ""] || kindLabel;
            const eps = members.map(r => r.episode!);
            const title = proposal
              ? item.title.replace(/ · S[0-9]+E[0-9]+$/, "") + ` · 第 ${item.season} 季第 ${Math.min(...eps)}–${Math.max(...eps)} 集`
              : item.title;
            const useModal = canonical && opensInModal(item);
            const returnParams = new URLSearchParams(search);
            const cursor = pageStart.get(item.id);
            const pageCursor = typeof cursor === "string" ? cursor : undefined;
            if (pageCursor) returnParams.set("after", pageCursor);
            const returnTo = inboxPath + (returnParams.size ? "?" + returnParams : "");
            const subtitle = proposal
              ? `${proposal.releaseLabel} · 确认编号不会转存`
              : issue !== target.action || !canonical
                ? issue
                : "";
            return (
              <li className="decision-item-card" key={item.id}>
                <div className="decision-item-main">
                  <div className="decision-item-head">
                    <strong>{title}</strong>
                    <Status value="warning" label={kindLabel} />
                  </div>
                  {subtitle && subtitle !== kindLabel && <p className="decision-item-meta">{subtitle}</p>}
                </div>
                <Button asChild variant="default"><Link
                  to={item.kind==="wash"?decisionHref(item.id,item.updatedAt,undefined,location.pathname+location.search,item.ownerId):canonical ? decisionHref(item.id, item.updatedAt, proposal?.token) : target.href}
                  data-decision-id={item.id}
                  onClick={() => {
                    if (listFocus.size >= 40) listFocus.delete(listFocus.keys().next().value || "");
                    listFocus.set(location.key, item.id);
                  }}
                  state={{
                    jobSearch: search,
                    ...(useModal ? {
                      backgroundLocation: location, decisionReturn: returnTo,
                      decisionReturnState: { reviewFocus: item.id, reviewFocusExact: true },
                    } : {}),
                    decision: {
                      inboxPath,
                      scope,
                      canonical,
                      cursor: last.cursor,
                      pageCursor,
                      originId: item.id,
                      hasMore: index < cards.length - 1 || inbox.hasNextPage,
                    },
                  }}
                >
                  {target.action}
                </Link></Button>
              </li>
            );
          })}
        </ul>
      )}
      {(inbox.hasNextPage || inbox.isFetchNextPageError) && (
        <div className="load-more">
          {inbox.isFetchNextPageError && <span role="alert">下一页加载失败，已加载的内容仍可查看。</span>}
          {inbox.hasNextPage && (
            <Button variant="outline" type="button" disabled={inbox.isFetchingNextPage} onClick={() => void inbox.fetchNextPage()}>
              {inbox.isFetchingNextPage ? "加载中…" : inbox.isFetchNextPageError ? "重试加载" : "加载更多"}
            </Button>
          )}
        </div>
      )}
    </section>
  );
}
