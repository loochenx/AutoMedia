import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../../../api";
import { Empty, ErrorState, FilterBar, Loading, OffsetPager, PageHeader } from "../../../shared/ui";
import { dateTimeLabel } from "../../../uiLabels";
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

function FileDetails({ item }: { item: StorageItem }) {
  const [open, setOpen] = useState(false);
  const query = useQuery({
    queryKey: ["resource-storage-file", item.id],
    enabled: open,
    queryFn: ({ signal }) =>
      api<{ history: { path: string; observed_at: string }[] }>(
        "/api/v1/cloud-files/" + encodeURIComponent(item.id),
        { signal },
      ),
  });
  return (
    <details onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>查看文件详情</summary>
      <dl className="detail-grid">
        <dt>当前位置</dt>
        <dd>{item.path || "未知"}</dd>
        {item.original_path && item.original_path !== item.path && (
          <>
            <dt>原路径</dt>
            <dd>{item.original_path}</dd>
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
      </dl>
      {item.transfer_id && <Link to={`/resources/transfers/${encodeURIComponent(item.transfer_id)}`}>查看原获取批次</Link>}
      {query.isLoading && <Loading />}
      {query.error && <ErrorState error={query.error} />}
      {!!query.data?.history?.length && (
        <ul aria-label="文件核验记录">
          {query.data.history.map((entry, index) => (
            <li key={index}>{dateTimeLabel(entry.observed_at)} · {entry.path}</li>
          ))}
        </ul>
      )}
    </details>
  );
}

export function CloudFilesPage() {
  const { offset, keyword, state, listQuery, items, setFilter } = useStorageList("files");
  const isAttachment = (item: StorageItem) => item.state === "candidate" && isSidecarPath(item.path || "");
  const attachments = items.filter(isAttachment);
  const primaryItems = items.filter(item => !isAttachment(item));
  const stateOptions: Array<[string, string]> = [["", "全部状态"], ...STORAGE_STATES.files];

  return (
    <div className="resource-storage">
      <ReviewNextLink />
      <PageHeader title={STORAGE_TITLES.files} />
      <FilterBar
        search={{
          value: keyword,
          placeholder: "文件或目录",
          onChange: value => setFilter("query", value.slice(0, 128)),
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
      {listQuery.isLoading ? (
        <Loading />
      ) : listQuery.error ? (
        <ErrorState error={listQuery.error} />
      ) : !listQuery.data?.items?.length ? (
        <Empty>暂无符合条件的记录</Empty>
      ) : (
        <section aria-label={STORAGE_TITLES.files + "列表"} className="list">
          <ul>
            {primaryItems.map(item => (
              <li className="upgrade-row" key={item.id}>
                <div>
                  <strong>{formatStorageDisplayName(item)}</strong>
                  <p>
                    {storageStateLabel("files", item.state)}
                    {item.due_at && item.state === "protected" ? " · 保护至 " + dateTimeLabel(item.due_at) : ""}
                  </p>
                </div>
                <FileDetails item={item} />
              </li>
            ))}
          </ul>
          {attachments.length > 0 && (
            <details>
              <summary>其他文件（{attachments.length}）</summary>
              <ul>
                {attachments.map(item => (
                  <li className="upgrade-row" key={item.id}>
                    <div>
                      <strong>{item.path?.split("/").at(-1)}</strong>
                      <p>随附文件</p>
                    </div>
                    <FileDetails item={item} />
                  </li>
                ))}
              </ul>
            </details>
          )}
          <OffsetPager
            label={STORAGE_TITLES.files + "分页"}
            offset={offset}
            limit={STORAGE_PAGE_LIMIT}
            total={listQuery.data.total}
            disabled={listQuery.isFetching}
            onChange={next => setFilter("offset", next ? String(next) : "")}
          />
        </section>
      )}
    </div>
  );
}
