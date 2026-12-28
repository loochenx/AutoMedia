import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { ChevronRight } from "lucide-react";
import { useLayoutEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useLocation } from "react-router-dom";
import { api } from "../../../api";
import { Dialog, FilterBar, Loading, OffsetPager, PageHeader } from "../../../shared/ui";
import { dateTimeLabel } from "../../../uiLabels";
import { StorageEmpty } from "../components/StorageEmpty";
import { ReviewNextLink } from "../../jobs/components/ReviewNextLink";
import {
  formatStorageDisplayName,
  isSidecarPath,
  ownershipLabel,
  STORAGE_PAGE_LIMIT,
  STORAGE_STATES,
  STORAGE_TITLES,
  storageStateLabel,
  type StorageItem,
  useStorageList,
} from "../model/storageShared";

import { ListReadNotice, useListReadRecovery } from "../../../shared/ui/ListReadRecovery";

type FileRead = { history: { path: string; observed_at: string }[] };

function FileDetailDialog({ item, onClose }: { item: StorageItem; onClose: () => void }) {
  const { search } = useLocation();
  const query = useQuery<FileRead>({
    queryKey: ["resource-storage-file", item.id],
    retry: false,
    refetchOnReconnect: current => current.state.status !== "error",
    queryFn: async ({ signal }) => {
      const data = await api<FileRead>(
        "/api/v1/cloud-files/" + encodeURIComponent(item.id),
        { signal },
      );
      if (!Array.isArray(data?.history)) throw new Error("未能读取文件记录");
      return data;
    },
  });
  const read = useListReadRecovery(query, ["resource-storage-file", item.id]);
  return (
    <Dialog title={read.error && !read.data ? "文件详情" : formatStorageDisplayName(item)} onClose={onClose}>
      <div className="detail-stack">
        {(!read.error || read.data) && <dl className="detail-grid">
          <dt>状态</dt>
          <dd>{storageStateLabel("files", item.state)}</dd>
          <dt>当前位置</dt>
          <dd className="break-all">{item.path || "未知"}</dd>
          {item.original_path && item.original_path !== item.path && (
            <>
              <dt>原路径</dt>
              <dd className="break-all">{item.original_path}</dd>
            </>
          )}
          {item.ownership && (
            <>
              <dt>文件归属</dt>
              <dd>{ownershipLabel(item.ownership)}</dd>
            </>
          )}
          <dt>有效引用</dt>
          <dd>{Number.isSafeInteger(item.references_count) && Number(item.references_count) >= 0 ? item.references_count + " 项" : "未知"}</dd>
        </dl>}
        {!read.error && item.transfer_id && (
          <div className="button-row">
            <Button asChild variant="outline"><Link to={`/resources/transfers/${encodeURIComponent(item.transfer_id)}`} state={{ openedTransferBatch:item.transfer_id, cloudFileId:item.id, cloudFilesSearch:search }}>
              查看原获取批次
            </Link></Button>
          </div>
        )}
        {read.loading && <Loading />}
        <ListReadNotice read={read} />
        {!!read.data?.history?.length && (
          <CardSection>
            <h3>文件核验记录</h3>
            <ul className="storage-history-list" aria-label="文件核验记录">
              {read.data.history.map((entry, index) => (
                <li key={index}>
                  <span className="muted">{dateTimeLabel(entry.observed_at)}</span>
                  <span className="break-all">{entry.path}</span>
                </li>
              ))}
            </ul>
          </CardSection>
        )}
      </div>
    </Dialog>
  );
}

export function CloudFilesPage() {
  const list = useStorageList("files");
  const { offset, keyword, state, listQuery, setFilter } = list;
  const scope = JSON.stringify(list.queryKey);
  const read = useListReadRecovery(listQuery, list.queryKey, list.scopeReady);
  const items = read.data?.items ?? [];
  const [selection, select] = useState<{ id: string; scope: string } | null>(null);
  const selectedItem = !read.stale && selection?.scope === scope && items.find(item => item.id === selection.id);
  if (selection && !selectedItem) select(null);
  const isAttachment = (item: StorageItem) => item.state === "candidate" && isSidecarPath(item.path || "");
  const { key, state: origin } = useLocation();
  const restoreFile = typeof origin?.restoreFileId === "string" ? origin.restoreFileId : null;
  const restoreTarget = useRef<HTMLButtonElement>(null);
  const restored = useRef("");
  useLayoutEffect(() => {
    const target = restoreTarget.current;
    if (!restoreFile || !target || restored.current === key) return;
    restored.current = key;
    if (document.activeElement === document.body || document.activeElement?.matches("main#main-content")) {
      const section = target.closest("details"); if (section) section.open = true;
      target.focus();
    }
  }, [key, restoreFile, listQuery.data]);
  const attachments = items.filter(isAttachment);
  const primaryItems = items.filter(item => !isAttachment(item));
  const stateOptions: Array<[string, string]> = [["", "全部状态"], ...STORAGE_STATES.files];

  return (
    <div className="resource-storage">
      <ReviewNextLink />
      <PageHeader title={STORAGE_TITLES.files} />
      <FilterBar
        search={{
          trackHistory: true,
          value: keyword,
          placeholder: "文件或目录",
          onChange: (value, session) => setFilter("query", value.slice(0, 128), session),
        }}
        filters={[{
          key: "state",
          label: "状态",
          value: state,
          options: stateOptions,
          onChange: value => setFilter("state", value),
        }]}
        showApplied
      />
      <ListReadNotice read={read} />
      {read.loading ? (
        <Loading />
      ) : !read.data ? null : !items.length ? (
        <StorageEmpty list={list} />
      ) : (
        <section aria-label={STORAGE_TITLES.files + "列表"} className="list">
          <ul className="storage-list">
            {primaryItems.map(item => (
              <li className="list-row storage-row storage-detail-row" key={item.id}>
                <div>
                  <strong id={`file-title-${encodeURIComponent(item.id)}`}>{formatStorageDisplayName(item)}</strong>
                  <p>
                    {storageStateLabel("files", item.state)}
                    {item.due_at && item.state === "protected" ? " · 保护至 " + dateTimeLabel(item.due_at) : ""}
                  </p>
                </div>
                <Button type="button" variant="ghost" aria-label="查看文件详情"
                  ref={restoreFile === item.id ? restoreTarget : undefined} aria-describedby={`file-title-${encodeURIComponent(item.id)}`} disabled={read.stale} onClick={() => select({ id: item.id, scope })}>
                  <span>查看文件详情</span><ChevronRight aria-hidden="true" size={18} />
                </Button>
              </li>
            ))}
          </ul>
          {attachments.length > 0 && (
            <details className="secondary-details">
              <summary>其他文件（{attachments.length}）</summary>
              <ul className="storage-list">
                {attachments.map(item => (
                  <li className="list-row storage-row storage-detail-row" key={item.id}>
                    <div>
                      <strong id={`file-title-${encodeURIComponent(item.id)}`}>{formatStorageDisplayName(item)}</strong>
                      <p>随附文件</p>
                    </div>
                    <Button type="button" variant="ghost" aria-label="查看文件详情"
                      ref={restoreFile === item.id ? restoreTarget : undefined} aria-describedby={`file-title-${encodeURIComponent(item.id)}`} disabled={read.stale} onClick={() => select({ id: item.id, scope })}>
                      <span>查看文件详情</span><ChevronRight aria-hidden="true" size={18} />
                    </Button>
                  </li>
                ))}
              </ul>
            </details>
          )}
          <OffsetPager
            label={STORAGE_TITLES.files + "分页"}
            offset={offset}
            limit={STORAGE_PAGE_LIMIT}
            total={read.data.total}
            disabled={listQuery.isFetching}
            onChange={next => setFilter("offset", next ? String(next) : "")}
          />
        </section>
      )}
      {selectedItem && <FileDetailDialog item={selectedItem} onClose={() => select(null)} />}
    </div>
  );
}
