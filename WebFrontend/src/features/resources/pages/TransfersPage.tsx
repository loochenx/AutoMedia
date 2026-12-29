import { Button } from "@/components/ui/button";
import { ChevronRight } from "lucide-react";
import { useLayoutEffect, useRef } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { DetailBackLink, FilterBar, Loading, OffsetPager, PageHeader } from "../../../shared/ui";
import { dateTimeLabel } from "../../../uiLabels";
import { StorageEmpty } from "../components/StorageEmpty";
import { ReviewNextLink } from "../../jobs/components/ReviewNextLink";
import { TransferBatchDetails } from "../components/TransferBatchDetails";
import {
  formatTransferBatchTitle,
  ownershipLabel,
  STORAGE_PAGE_LIMIT,
  storageFilterOptions,
  STORAGE_TITLES,
  storageStateLabel,
  useStorageList,
} from "../model/storageShared";

import { ListReadNotice, useListReadRecovery } from "../../../shared/ui/ListReadRecovery";

const TRANSFERS_PATH = "/resources/transfers";

function transferListSearch(params: URLSearchParams, view: "transfers" | "files" = "transfers") {
  // Only known list controls travel between list and batch. Never use a supplied return URL.
  const next = new URLSearchParams();
  const query = params.get("query")?.slice(0, 128);
  if (query) next.set("query", query);
  const state = params.get("state");
  if (storageFilterOptions(view, state).some(([value]) => value === state) && state) next.set("state", state);
  const offset = Number(params.get("offset"));
  if (Number.isSafeInteger(offset) && offset > 0 && offset <= 100000) next.set("offset", String(offset));
  return next.size ? "?" + next.toString() : "";
}

export function TransfersPage() {
  const { batchId } = useParams();
  const list = useStorageList("transfers", { enabled: !batchId });
  const batch = batchId || list.params.get("batch") || list.params.get("id") || "";
  const { key, state } = useLocation();
  const scope = transferListSearch(list.params);
  const fileOrigin = batch && state?.openedTransferBatch === batch && typeof state?.cloudFileId === "string" && typeof state?.cloudFilesSearch === "string"
    ? { id: state.cloudFileId, search: transferListSearch(new URLSearchParams(state.cloudFilesSearch), "files") } : null;
  const restoreId = !batch && typeof state?.restoreTransferBatch === "string" ? state.restoreTransferBatch : null;
  const restoreTarget = useRef<HTMLAnchorElement>(null);
  const restoredKey = useRef<string | null>(null);
  const read = useListReadRecovery(list.listQuery, list.queryKey, list.scopeReady);
  const ready = !!read.data && !read.stale;
  useLayoutEffect(() => {
    if (!restoreId || !ready || restoredKey.current === key) return;
    const frame = requestAnimationFrame(() => {
      restoredKey.current = key;
      // Safari can move focus to the page's inert main landmark when the detail link unmounts.
      // Treat it like the document body, but keep focus on any control the user reached.
      const active = document.activeElement;
      if (!active || active === document.body || active === document.documentElement || active.matches("main#main-content")) {
        restoreTarget.current?.focus();
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [key, ready, restoreId]);
  const stateOptions: Array<[string, string]> = [["", "全部状态"], ...storageFilterOptions("transfers", list.state)];

  return (
    <div className="resource-storage">
      <ReviewNextLink />
      {batch && <DetailBackLink to={fileOrigin ? "/resources/files" + fileOrigin.search : TRANSFERS_PATH + scope}
        state={fileOrigin ? { restoreFileId: fileOrigin.id } : state?.openedTransferBatch === batch ? { restoreTransferBatch: batch } : undefined}>
        {fileOrigin ? "返回云端文件" : "返回获取记录"}
      </DetailBackLink>}
      {!batch && <PageHeader title={STORAGE_TITLES.transfers} />}
      {batch ? (
        <section className="detail-stack">
          <TransferBatchDetails key={batch} id={batch} initiallyOpen />
        </section>
      ) : (
        <>
          <FilterBar
            search={{
              trackHistory: true,
              value: list.keyword,
              placeholder: "文件或目录",
              onChange: (value, session) => list.setFilter("query", value.slice(0, 128), session),
            }}
            filters={[{
              key: "state",
              label: "状态",
              value: list.state,
              options: stateOptions,
              onChange: value => list.setFilter("state", value),
            }]}
            showApplied
          />
          <ListReadNotice read={read} />
          {read.loading ? (
            <Loading />
          ) : !read.data ? null : !read.data.items.length ? (
            <StorageEmpty list={list} />
          ) : (
            <section aria-label={STORAGE_TITLES.transfers + "列表"} className="list">
              <ul className="storage-list">
                {read.data.items.map(item => (
                  <li className="list-row storage-row storage-detail-row" key={item.id}>
                    <div>
                      <strong id={`batch-title-${encodeURIComponent(item.id)}`}>{formatTransferBatchTitle(item)}</strong>
                      <p>
                        本地记录：{storageStateLabel("transfers", item.state)}
                        {(item.files ?? 0) > 0 ? " · " + item.files + " 个云端文件" : ""}
                        {((item.files ?? 0) > 0 || (item.delivered ?? 0) > 0) && item.delivered != null
                          ? " · " + item.delivered + " 个入库回执"
                          : ""}
                        {item.ownership ? " · " + ownershipLabel(item.ownership) : ""}
                        {item.due_at && item.state === "protected" ? " · 保护至 " + dateTimeLabel(item.due_at) : ""}
                      </p>
                    </div>
                    {!read.stale && <Button asChild variant="ghost"><Link aria-label="查看批次详情" aria-describedby={`batch-title-${encodeURIComponent(item.id)}`}
                      ref={restoreId === item.id ? restoreTarget : undefined}
                      tabIndex={restoreId === item.id ? 0 : undefined}
                      to={`${TRANSFERS_PATH}/${encodeURIComponent(item.id)}${scope}`}
                      state={{ openedTransferBatch: item.id }}>
                      <span>查看批次详情</span><ChevronRight aria-hidden="true" size={18} />
                    </Link></Button>}
                  </li>
                ))}
              </ul>
              <OffsetPager
                label={STORAGE_TITLES.transfers + "分页"}
                offset={list.offset}
                limit={STORAGE_PAGE_LIMIT}
                total={read.data.total}
                disabled={list.listQuery.isFetching}
                onChange={next => list.setFilter("offset", next ? String(next) : "")}
              />
            </section>
          )}
        </>
      )}
    </div>
  );
}
