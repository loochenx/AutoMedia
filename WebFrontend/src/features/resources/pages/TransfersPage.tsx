import { Link, useParams } from "react-router-dom";
import { DetailBackLink, Empty, ErrorState, FilterBar, Loading, OffsetPager, PageHeader } from "../../../shared/ui";
import { dateTimeLabel } from "../../../uiLabels";
import { ReviewNextLink } from "../../jobs/components/ReviewNextLink";
import { TransferBatchDetails } from "../components/TransferBatchDetails";
import {
  formatTransferBatchTitle,
  ownershipLabel,
  STORAGE_PAGE_LIMIT,
  STORAGE_STATES,
  STORAGE_TITLES,
  storageStateLabel,
  useStorageList,
} from "../model/storageShared";

export function TransfersPage() {
  const { batchId } = useParams();
  const list = useStorageList("transfers", { enabled: !batchId });
  const batch = batchId || list.params.get("batch") || "";
  const stateOptions: Array<[string, string]> = [["", "全部状态"], ...STORAGE_STATES.transfers];

  return (
    <div className="resource-storage">
      <ReviewNextLink />
      {batch && <DetailBackLink to="/resources/transfers">返回获取记录</DetailBackLink>}
      <PageHeader title={batch ? "获取批次详情" : STORAGE_TITLES.transfers} />
      {batch ? (
        <section className="detail-stack">
          <TransferBatchDetails id={batch} initiallyOpen />
        </section>
      ) : (
        <>
          <FilterBar
            search={{
              value: list.keyword,
              placeholder: "文件或目录",
              onChange: value => list.setFilter("query", value.slice(0, 128)),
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
          {list.listQuery.isLoading ? (
            <Loading />
          ) : list.listQuery.error ? (
            <ErrorState error={list.listQuery.error} />
          ) : !list.listQuery.data?.items?.length ? (
            <Empty>暂无符合条件的记录</Empty>
          ) : (
            <section aria-label={STORAGE_TITLES.transfers + "列表"} className="list">
              <ul className="storage-list">
                {list.items.map(item => (
                  <li className="list-row storage-row" key={item.id}>
                    <div>
                      <strong>{formatTransferBatchTitle(item)}</strong>
                      <p>
                        {storageStateLabel("transfers", item.state)}
                        {(item.files ?? 0) > 0 ? " · " + item.files + " 个云端文件" : ""}
                        {((item.files ?? 0) > 0 || (item.delivered ?? 0) > 0) && item.delivered != null
                          ? " · " + item.delivered + " 个入库回执"
                          : ""}
                        {item.ownership ? " · " + ownershipLabel(item.ownership) : ""}
                        {item.due_at && item.state === "protected" ? " · 保护至 " + dateTimeLabel(item.due_at) : ""}
                      </p>
                    </div>
                    <Link className="button-link quiet" to={`/resources/transfers/${encodeURIComponent(item.id)}`}>查看批次详情</Link>
                  </li>
                ))}
              </ul>
              <OffsetPager
                label={STORAGE_TITLES.transfers + "分页"}
                offset={list.offset}
                limit={STORAGE_PAGE_LIMIT}
                total={list.listQuery.data.total}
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
