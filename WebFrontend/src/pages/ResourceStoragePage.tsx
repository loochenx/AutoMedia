import { decisionHref, useDecisionLinks } from "../features/jobs/decisionInbox";
import { ReviewNextLink } from "../components/ReviewNextLink";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";
import { api, ApiError, post } from "../api";
import { ActionNotice, DetailBackLink, Empty, ErrorState, FilterBar, Loading, OffsetPager, PageHeader, useConfirm } from "../components/UI";
import { useActionFeedback, useDebouncedValue } from "../hooks";
import { createRequestId } from "../requestId";
import { dateTimeLabel, upgradeLabels } from "../uiLabels";
import { TransferBatchDetails } from "./TransferBatchDetails";
import { RecycleOperationReceipt, type RecycleDecision } from "./RecycleOperationReceipt";

export type StorageView = "files" | "recycle" | "transfers";
type Item = {
  id: string; path: string | null; original_path?: string; ownership?: string; state: string; version?: number;
  transfer_id?: string; work_title?: string; single_season?: number; single_episode?: number; delivered?: number;
  references_count?: number; size?: number; due_at?: string; files?: number; tasks?: number;
  asset_path?: string; canKeep?: boolean; canRestore?: boolean; failure_code?: string | null;
};
type Page = { items: Item[]; total: number };
const titles = { files: "云端文件", recycle: "回收", transfers: "获取记录" } as const;
const states: Record<StorageView, Array<[string, string]>> = {
  files: [["candidate", "候选"], ["delivered", "已入库"], ["protected", "保护中"], ["recycled", "已回收"]],
  recycle: [["protected", "保护中"], ["review", "待确认"], ["kept", "已保留"], ["restoring", "恢复中"], ["restored", "已恢复"], ["uncertain", "待核对结果"], ["recycled", "已回收"]],
  transfers: [["pending", "等待处理"], ["unconfirmed", "待核对结果"], ["submitted", "已提交"], ["completed", "已完成"], ["failed", "失败"]],
};
const recycleGroups: Array<[string, string]> = [["needs_decision", "需我处理"], ["protected", "受保护"], ["finished", "历史"]];
function sidecar(path: string) {
  const name = path.split("/").at(-1) || "";
  return /\.(?:nfo|url|srt|vtt|ass|ssa|jpg|jpeg|png|txt|torrent)$/i.test(name) ||
    /^(?:sample|trailer|预告片|样片)(?:\s*[-_.]?\s*\d+)?\.(?:mkv|avi|mp4|mov|m4v|ts|webm)$/i.test(name) ||
    /(?:^|[/\\])(?:sample|samples|trailers)(?:[/\\])/i.test(path);
}
const pageLimit = 50;
const canDecide = (item: Item, verb: RecycleDecision) => Number.isSafeInteger(item.version) && Number(item.version) > 0 &&
  (verb === "keep" ? item.canKeep : item.canRestore) === true;

function FileDetails({ item }: { item: Item }) {
  const [open, setOpen] = useState(false);
  const query = useQuery({
    queryKey: ["resource-storage-file", item.id], enabled: open,
    queryFn: ({ signal }) => api<{ history: { path: string; observed_at: string }[] }>("/api/v1/cloud-files/" + encodeURIComponent(item.id), { signal }),
  });
  return <details onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>查看文件详情</summary>
    <dl className="detail-grid">
      <dt>当前位置</dt><dd>{item.path || "未知"}</dd>
      {item.original_path && item.original_path !== item.path && <><dt>原路径</dt><dd>{item.original_path}</dd></>}
      {item.ownership && <><dt>文件归属</dt><dd>{{ system: "系统管理", user: "个人文件", external: "外部管理" }[item.ownership] || "归属待核对"}</dd></>}
      <dt>有效引用</dt><dd>{Number.isSafeInteger(item.references_count) && Number(item.references_count) >= 0 ? item.references_count + " 项" : "未知"}</dd>
    </dl>
    {item.transfer_id && <Link to={`/resources/transfers/${encodeURIComponent(item.transfer_id)}`}>查看原获取批次</Link>}
    {query.isLoading && <Loading />}
    {query.error && <ErrorState error={query.error} />}
    {!!query.data?.history?.length && <ul aria-label="文件核验记录">{query.data.history.map((entry, index) =>
      <li key={index}>{dateTimeLabel(entry.observed_at)} · {entry.path}</li>)}</ul>}
  </details>;
}

export function ResourceStoragePage({ view }: { view: StorageView }) {
  const { batchId } = useParams();
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const canonical = useDecisionLinks();
  const rawOffset = Number(params.get("offset"));
  const offset = Number.isSafeInteger(rawOffset) && rawOffset > 0 && rawOffset <= 100000 ? rawOffset : 0;
  const keyword = params.get("query") || "";
  const entry = view === "recycle" ? params.get("entry") || "" : "";
  const state = params.get("state") || "";
  const query = useDebouncedValue(keyword, 220);
  const batch = batchId || params.get("batch") || "";
  const decision = params.get("decision");
  const request = params.get("op");
  const revision = params.get("rev");
  const hasReceipt = view === "recycle" && (decision === "keep" || decision === "restore") && !!entry && !!request &&
    revision !== null && /^[1-9]\d*$/.test(revision) && Number.isSafeInteger(Number(revision));
  const client = useQueryClient();
  const confirmation = useConfirm();
  const action = useActionFeedback();
  const loadingList = useQuery({
    queryKey: ["resource-storage", view, query, state, offset, entry],
    queryFn: ({ signal }) => api<Page>("/api/v1/storage/resources?" + new URLSearchParams({
      view, query, state, offset: String(entry ? 0 : offset), limit: String(pageLimit), ...(entry ? { entry } : {}),
    }), { signal }),
    enabled: !batch || view !== "transfers",
  });
  const items = loadingList.data?.items ?? [];
  const isAttachment = (item: Item) => view === "files" && item.state === "candidate" && sidecar(item.path || "");
  const attachments = items.filter(isAttachment);
  const setFilter = (name: string, value: string) => setParams(previous => {
    const next = new URLSearchParams(previous);
    if (name !== "offset") next.delete("offset");
    if (value) next.set(name, value); else next.delete(name);
    return next;
  });
  const stateOptions: Array<[string, string]> = [
    ["", "全部状态"],
    ...(view === "recycle"
      ? [...recycleGroups, ...states.recycle.filter(([s]) => s === state && !recycleGroups.some(([v]) => v === s))]
      : states[view]),
  ];
  const recycleAction = (item: Item, verb: RecycleDecision) => {
    if (!canDecide(item, verb) || (hasReceipt && entry === item.id)) return;
    const title = verb === "keep" ? "保留原文件" : "恢复旧版";
    confirmation.ask({
      title, danger: verb !== "keep",
      message: verb === "keep" ? "保留此文件，不再自动回收。" :
        "只恢复「" + (item.asset_path || item.path || "当前文件") + "」；恢复完成后暂停这部作品的洗版规则，不删除文件。",
      confirmLabel: title,
      onConfirm: () => {
        void action.run(async () => {
          const operation = createRequestId();
          setParams(previous => {
            const next = new URLSearchParams(previous);
            next.set("entry", item.id); next.set("op", operation); next.set("decision", verb); next.set("rev", String(item.version));
            return next;
          }, { state: location.state });
          try {
            return await post("/api/v1/recycle-entries/" + encodeURIComponent(item.id) + "/" + verb,
              { operationId: operation, version: item.version });
          } catch (error) {
            if (error instanceof ApiError && error.status >= 400 && error.status < 500) throw error;
          } finally {
            await Promise.all([
              client.invalidateQueries({ queryKey: ["resource-storage"] }),
              client.invalidateQueries({ queryKey: ["decision-inbox"] }),
              client.invalidateQueries({ queryKey: ["resource-storage-file", item.id] }),
            ]);
          }
        });
      },
    });
  };
  return <div className="resource-storage">
    <ReviewNextLink />
    {entry && !hasReceipt && <DetailBackLink to="/resources/recycle">查看全部回收记录</DetailBackLink>}
    <PageHeader title={titles[view]} />
    {confirmation.element}
    <ActionNotice feedback={action.feedback} />
    {hasReceipt && <RecycleOperationReceipt entry={entry} operation={request} decision={decision}
      version={Number(revision)} busy={action.busy} />}
    {view === "transfers" && batch ? <section className="detail-stack">
      <DetailBackLink to="/resources/transfers">返回获取记录</DetailBackLink>
      <TransferBatchDetails id={batch} initiallyOpen />
    </section> : <>
      <FilterBar
        search={{
          value: keyword,
          placeholder: "文件或目录",
          onChange: (value) => setFilter("query", value.slice(0, 128)),
        }}
        filters={[{
          key: "state",
          label: "状态",
          value: state,
          options: stateOptions,
          onChange: (value) => setFilter("state", value),
        }]}
        showApplied
      />
      {loadingList.isLoading ? <Loading /> : loadingList.error ? <ErrorState error={loadingList.error} /> :
        !loadingList.data?.items?.length ? <Empty>暂无符合条件的记录</Empty> :
          <section aria-label={titles[view] + "列表"} className="list"><ul>{items.filter(item => !isAttachment(item)).map(item => {
            const display = item.path?.split("/").filter(Boolean).at(-1) || "批次未记录目录";
            const batchTitle = item.work_title ? item.work_title + (item.single_episode ? " · S" + String(item.single_season ?? 0).padStart(2, "0") + "E" + String(item.single_episode).padStart(2, "0") : "") :
              (/^[a-f0-9-]{32,36}$/i.test(display) || !item.path ? "获取批次" : display);
            const title = states[view].find(([key]) => key === item.state)?.[1] ?? upgradeLabels[item.state] ?? item.state;
            const needsReview = canonical && view === "recycle" && item.state === "review" && canDecide(item, "keep") && params.get("pending") !== "recycle:" + item.id;
            return <li className="upgrade-row" key={item.id}>
              <div><strong>{view === "transfers" ? batchTitle : display}</strong><p>{title}
                {view === "transfers" && (item.files ?? 0) > 0 ? " · " + item.files + " 个云端文件" : ""}
                {view === "transfers" && ((item.files ?? 0) > 0 || (item.delivered ?? 0) > 0) && item.delivered != null ? " · " + item.delivered + " 个入库回执" : ""}
                {view !== "files" && item.ownership ? " · " + ({ system: "系统管理", user: "个人文件", external: "外部管理" }[item.ownership] || "归属待核对") : ""}
                {item.due_at && item.state === "protected" ? " · 保护至 " + dateTimeLabel(item.due_at) : ""}</p></div>
              {view === "files" && <FileDetails item={item} />}
              {view === "transfers" && <Link to={`/resources/transfers/${encodeURIComponent(item.id)}`}>查看批次详情</Link>}
              {needsReview && <Link to={decisionHref("recycle:" + item.id)} state={{ decisionReturn: location.pathname + location.search }}>处理待办</Link>}
              {!needsReview && view === "recycle" && canDecide(item, "keep") && !(hasReceipt && entry === item.id) && <button className="quiet" disabled={action.busy} onClick={() => recycleAction(item, "keep")}>保留文件</button>}
              {!needsReview && view === "recycle" && canDecide(item, "restore") && !(hasReceipt && entry === item.id) && <button className="quiet" disabled={action.busy} onClick={() => recycleAction(item, "restore")}>恢复旧版</button>}
            </li>;
          })}</ul>
          {attachments.length > 0 && <details>
            <summary>其他文件（{attachments.length}）</summary>
            <ul>{attachments.map(item => <li className="upgrade-row" key={item.id}>
              <div><strong>{item.path?.split("/").at(-1)}</strong><p>随附文件</p></div><FileDetails item={item} />
            </li>)}</ul>
          </details>}
          <OffsetPager label={titles[view] + "分页"} offset={entry ? 0 : offset} limit={pageLimit} total={loadingList.data.total}
            disabled={loadingList.isFetching} onChange={next => setFilter("offset", next ? String(next) : "")} />
          </section>}
    </>}
  </div>;
}
