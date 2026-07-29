import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, MoreHorizontal, RefreshCw, Search } from "lucide-react";
import { useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { Drawer } from "../components/Drawer";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";

const refreshResultLabels: Record<string, string> = {
  eligible: "等待刷新",
  running: "正在刷新",
  queried: "已检索",
  cached: "命中缓存",
  manual_cached: "手动预热命中缓存",
  deferred: "退避等待",
  failed: "刷新失败",
  skipped: "已跳过",
};

export function SubscriptionsPage() {
  const [params, setParams] = useSearchParams();
  const archived = params.get("archived") === "true";
  const selectedId = params.get("id");
  const client = useQueryClient();
  const list = useQuery({
    queryKey: ["subscriptions", archived],
    queryFn: () =>
      api<any[]>(
        `/api/v1/subscriptions${archived ? "?includeArchived=true" : ""}`,
      ),
  });
  const detail = useQuery({
    queryKey: ["subscription", selectedId],
    queryFn: () => api<any>(`/api/v1/subscriptions/${selectedId}`),
    enabled: Boolean(selectedId),
  });
  const refresh = () =>
    void client.invalidateQueries({ queryKey: ["subscriptions"] });
  if (list.isLoading) return <Loading />;
  if (list.error) return <ErrorState error={list.error} />;
  const items = archived
    ? list.data || []
    : (list.data || []).filter((item) => !item.archivedAt);
  return (
    <>
      <PageHeader
        eyebrow="SUBSCRIPTIONS"
        title="我的订阅"
        description="订阅卡聚焦媒体进度，暂停、偏好与归档在详情中管理。"
        actions={
          <label className="toggle">
            <input
              type="checkbox"
              checked={archived}
              onChange={(event) =>
                setParams(event.target.checked ? { archived: "true" } : {})
              }
            />
            显示已归档
          </label>
        }
      />
      {!items.length && <Empty>暂无订阅</Empty>}
      <section className="media-list">
        {items.map((item: any) => (
          <article className="media-row" key={item.id}>
            <div className="media-thumb">
              {item.posterPath ? <img src={item.posterPath} alt="" /> : "MV"}
            </div>
            <div className="media-main">
              <div>
                <strong>{item.title}</strong>
                <p>
                  {item.kind === "movie"
                    ? "电影"
                    : `第 ${item.season || 1} 季`}{" "}
                  · {item.activeTaskCount || 0} 个任务进行中
                </p>
              </div>
              <Status
                value={item.archivedAt ? "cancelled" : item.status || "queued"}
                label={item.archivedAt ? "已归档" : item.status}
              />
              <button
                className="primary subtle"
                onClick={() => setParams({ id: item.id, ...(archived ? { archived: "true" } : {}) })}
              >
                查看详情
              </button>
              <button
                className="icon-button"
                aria-label="更多操作"
                onClick={() => setParams({ id: item.id })}
              >
                <MoreHorizontal size={18} />
              </button>
            </div>
          </article>
        ))}
      </section>
      {selectedId && (
        <Drawer
          title={detail.data?.title || "订阅详情"}
          onClose={() => {
            params.delete("id");
            setParams(params);
          }}
        >
          {detail.isLoading ? (
            <Loading />
          ) : detail.error ? (
            <ErrorState error={detail.error} />
          ) : (
            <div className="detail-stack">
              <dl className="detail-grid">
                <dt>订阅状态</dt><dd>{detail.data?.enabled ? "追更中" : "已暂停"}</dd>
                <dt>质量偏好</dt><dd>{detail.data?.resolution || "不限"} · {detail.data?.quality || "不限"}</dd>
                <dt>起始集数</dt><dd>{detail.data?.startEpisode || 1}</dd>
                <dt>主动任务</dt><dd>{detail.data?.activeTaskCount || 0}</dd>
                <dt>资源刷新</dt><dd>{refreshResultLabels[detail.data?.resourceRefresh?.lastResult] || detail.data?.resourceRefresh?.lastResult || "尚未执行"}</dd>
                <dt>下次可刷新</dt><dd>{detail.data?.resourceRefresh?.nextEligibleAt || "—"}</dd>
              </dl>
              <h3>分集状态</h3>
              <div className="episode-grid">
                {(detail.data?.episodes || []).map((episode: any) => (
                  <div className="episode" key={`${episode.season}-${episode.episode}`}>
                    <strong>E{String(episode.episode).padStart(2, "0")}</strong>
                    <Status value={episode.status} label={episode.status} />
                  </div>
                ))}
              </div>
              <div className="button-row">
                <button
                  onClick={() =>
                    void post(`/api/v1/subscriptions/${selectedId}/reconcile`)
                  }
                >
                  <RefreshCw size={16} />立即核对
                </button>
                {!detail.data?.archivedAt && (
                  <button
                    onClick={() =>
                      void post(`/api/v1/subscriptions/${selectedId}/prewarm`)
                    }
                  >
                    <Search size={16} />强制预热资源
                  </button>
                )}
                {detail.data?.archivedAt ? (
                  <button
                    className="primary"
                    onClick={() =>
                      void post(`/api/v1/subscriptions/${selectedId}/restore`).then(
                        refresh,
                      )
                    }
                  >
                    恢复订阅
                  </button>
                ) : (
                  <button
                    className="danger"
                    onClick={() =>
                      void api(`/api/v1/subscriptions/${selectedId}`, {
                        method: "DELETE",
                      }).then(refresh)
                    }
                  >
                    <Archive size={16} />归档
                  </button>
                )}
              </div>
            </div>
          )}
        </Drawer>
      )}
    </>
  );
}
