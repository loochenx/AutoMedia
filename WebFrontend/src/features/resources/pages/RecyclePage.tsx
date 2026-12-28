import { Button } from "@/components/ui/button";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { post } from "../../../api";
import { recycleReceipt } from "../model/recycleReceipt";
import { createRequestId } from "../../../requestId";
import { DetailBackLink, ErrorState, FilterBar, Loading, OffsetPager, PageHeader, useConfirm } from "../../../shared/ui";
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
  const receipt = recycleReceipt(params);
  const client = useQueryClient();
  const confirmation = useConfirm();
  const action = useMutation({
    mutationKey: ["recycle-decision"],
    retry: false,
    networkMode: "always",
    mutationFn: ({ entry, verb, operation, version }: { entry: string; verb: RecycleDecision; operation: string; version: number }) =>
      post("/api/v1/recycle-entries/" + encodeURIComponent(entry) + "/" + verb, { operationId: operation, version }),
    onSettled: (_result, _error, { entry }) => {
      void client.invalidateQueries({ queryKey: ["resource-storage"] });
      void client.invalidateQueries({ queryKey: ["decision-inbox"] });
      void client.invalidateQueries({ queryKey: ["resource-storage-file", entry] });
    },
  });
  const list = useStorageList("recycle", { entry, enabled: !receipt });
  const { offset, keyword, state, listQuery, items, setFilter } = list;

  const stateOptions: Array<[string, string]> = [
    ["", "全部状态"],
    ...RECYCLE_GROUPS,
    ...STORAGE_STATES.recycle.filter(([s]) => s === state && !RECYCLE_GROUPS.some(([v]) => v === s)),
  ];

  const recycleAction = (item: StorageItem, verb: RecycleDecision) => {
    if (!canDecideRecycle(item, verb) || receipt || action.isPending) return;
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
        const operation = createRequestId();
        action.mutate({ entry: item.id, verb, operation, version: item.version! });
        const next = new URLSearchParams(params);
        next.delete("pending");
        next.delete("decisionAt");
        next.set("entry", item.id);
        next.set("op", operation);
        next.set("decision", verb);
        next.set("rev", String(item.version));
        setParams(next, { replace: params.has("pending"), state: location.state });
      },
    });
  };

  if (receipt) return (
    <div className="resource-storage">
      <ReviewNextLink />
      <PageHeader title={STORAGE_TITLES.recycle} />
      <RecycleOperationReceipt {...receipt} />
    </div>
  );

  return (
    <div className="resource-storage">
      <ReviewNextLink />
      {entry && <DetailBackLink to="/resources/recycle">查看全部回收记录</DetailBackLink>}
      <PageHeader title={STORAGE_TITLES.recycle} />
      {confirmation.element}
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
                      <Button asChild><Link to={decisionHref("recycle:" + item.id)} state={{ decisionReturn: location.pathname + location.search }}>
                        处理待办
                      </Link></Button>
                    )}
                    {!needsReview && canDecideRecycle(item, "keep") && (
                      <Button type="button" variant="ghost" disabled={action.isPending} onClick={() => recycleAction(item, "keep")}>
                        保留文件
                      </Button>
                    )}
                    {!needsReview && canDecideRecycle(item, "restore") && (
                      <Button type="button" variant="ghost" disabled={action.isPending} onClick={() => recycleAction(item, "restore")}>
                        恢复旧版
                      </Button>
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
