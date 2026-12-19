import { useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { ApiError, post } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import { createRequestId } from "../../../requestId";
import { ActionNotice, DetailBackLink, ErrorState, FilterBar, Loading, OffsetPager, PageHeader, useConfirm } from "../../../shared/ui";
import { dateTimeLabel } from "../../../uiLabels";
import { ReviewNextLink } from "../../jobs/components/ReviewNextLink";
import { decisionHref, useDecisionLinks } from "../../jobs/decisionInbox";
import { StorageEmpty } from "../components/StorageEmpty";
import { RecycleOperationReceipt, type RecycleDecision } from "../components/RecycleOperationReceipt";
import {
  canDecideRecycle,
  formatStorageDisplayName,
  ownershipLabel,
  RECYCLE_GROUPS,
  STORAGE_PAGE_LIMIT,
  STORAGE_STATES,
  STORAGE_TITLES,
  storageStateLabel,
  type StorageItem,
  useStorageList,
} from "../model/storageShared";

export function RecyclePage() {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const canonical = useDecisionLinks();
  const entry = params.get("entry") || "";
  const decision = params.get("decision");
  const request = params.get("op");
  const revision = params.get("rev");
  const hasReceipt =
    (decision === "keep" || decision === "restore") &&
    !!entry &&
    !!request &&
    revision !== null &&
    /^[1-9]\d*$/.test(revision) &&
    Number.isSafeInteger(Number(revision));

  const client = useQueryClient();
  const confirmation = useConfirm();
  const action = useActionFeedback();
  const list = useStorageList("recycle", { entry });
  const { offset, keyword, state, listQuery, items, setFilter } = list;

  const stateOptions: Array<[string, string]> = [
    ["", "全部状态"],
    ...RECYCLE_GROUPS,
    ...STORAGE_STATES.recycle.filter(([s]) => s === state && !RECYCLE_GROUPS.some(([v]) => v === s)),
  ];

  const recycleAction = (item: StorageItem, verb: RecycleDecision) => {
    if (!canDecideRecycle(item, verb) || (hasReceipt && entry === item.id)) return;
    const title = verb === "keep" ? "保留原文件" : "恢复旧版";
    confirmation.ask({
      title,
      danger: verb !== "keep",
      message:
        verb === "keep"
          ? "保留此文件，不再自动回收。"
          : "只恢复「" + (item.asset_path || item.path || "当前文件") + "」；恢复完成后暂停这部作品的洗版规则，不删除文件。",
      confirmLabel: title,
      onConfirm: () => {
        void action.run(async () => {
          const operation = createRequestId();
          setParams(
            previous => {
              const next = new URLSearchParams(previous);
              next.set("entry", item.id);
              next.set("op", operation);
              next.set("decision", verb);
              next.set("rev", String(item.version));
              return next;
            },
            { state: location.state },
          );
          try {
            return await post("/api/v1/recycle-entries/" + encodeURIComponent(item.id) + "/" + verb, {
              operationId: operation,
              version: item.version,
            });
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

  return (
    <div className="resource-storage">
      <ReviewNextLink />
      {entry && !hasReceipt && <DetailBackLink to="/resources/recycle">查看全部回收记录</DetailBackLink>}
      <PageHeader title={STORAGE_TITLES.recycle} />
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      {hasReceipt && (
        <RecycleOperationReceipt
          entry={entry}
          operation={request}
          decision={decision}
          version={Number(revision)}
          busy={action.busy}
        />
      )}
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
        <StorageEmpty list={list} />
      ) : (
        <section aria-label={STORAGE_TITLES.recycle + "列表"} className="list">
          <ul className="storage-list">
            {items.map(item => {
              const needsReview =
                canonical &&
                item.state === "review" &&
                canDecideRecycle(item, "keep") &&
                params.get("pending") !== "recycle:" + item.id;
              return (
                <li className="list-row storage-row" key={item.id}>
                  <div>
                    <strong>{formatStorageDisplayName(item)}</strong>
                    <p>
                      {storageStateLabel("recycle", item.state)}
                      {item.ownership ? " · " + ownershipLabel(item.ownership) : ""}
                      {item.due_at && item.state === "protected" ? " · 保护至 " + dateTimeLabel(item.due_at) : ""}
                    </p>
                  </div>
                  <div className="row-actions">
                    {needsReview && (
                      <Link className="button-link primary" to={decisionHref("recycle:" + item.id)} state={{ decisionReturn: location.pathname + location.search }}>
                        处理待办
                      </Link>
                    )}
                    {!needsReview && canDecideRecycle(item, "keep") && !(hasReceipt && entry === item.id) && (
                      <button type="button" className="quiet" disabled={action.busy} onClick={() => recycleAction(item, "keep")}>
                        保留文件
                      </button>
                    )}
                    {!needsReview && canDecideRecycle(item, "restore") && !(hasReceipt && entry === item.id) && (
                      <button type="button" className="quiet" disabled={action.busy} onClick={() => recycleAction(item, "restore")}>
                        恢复旧版
                      </button>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
          <OffsetPager
            label={STORAGE_TITLES.recycle + "分页"}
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
