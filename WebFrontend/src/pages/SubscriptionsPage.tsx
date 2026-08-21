import { useQuery } from "@tanstack/react-query";
import { MoreHorizontal } from "lucide-react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { PosterImage } from "../components/PosterImage";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { detailUrl, legacyDetailUrl } from "./detailNav";

const subscriptionStatusLabels: Record<string, string> = {
  complete: "当前完整",
  current_complete: "当前完整",
  partial: "部分入库",
  missing: "存在缺集",
  importing: "入库中",
  in_library: "已入库",
  queued: "等待核对",
};

export function SubscriptionsPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const archived = params.get("archived") === "true";
  // Detail used to open in a drawer over this page. Keep the old query
  // parameter working for bookmarks and the task tracker's older links.
  const legacyId = params.get("id");
  const list = useQuery({
    queryKey: ["subscriptions", archived],
    queryFn: () =>
      api<any[]>(
        `/api/v1/subscriptions${archived ? "?includeArchived=true" : ""}`,
      ),
  });

  if (legacyId) return <Navigate replace to={legacyDetailUrl("/subscriptions", params)} />;
  if (list.isLoading) return <Loading />;
  if (list.error) return <ErrorState error={list.error} />;
  const items = archived
    ? list.data || []
    : (list.data || []).filter((item) => !item.archivedAt);
  return (
    <>
      <PageHeader
        title="我的订阅"
        actions={
          <label className="toggle">
            <input
              type="checkbox"
              checked={archived}
              onChange={(event) => setParams(event.target.checked ? { archived: "true" } : {})}
            />
            显示已归档
          </label>
        }
      />
      {!items.length && <Empty hint="在「媒体发现」里搜到想追的剧，订阅之后会自动检索资源、转存到 115 并生成 STRM。">暂无订阅</Empty>}
      <section className="media-list">
        {items.map((item: any) => (
          <article className="media-row" key={item.id}>
            <div className="media-thumb">
              <PosterImage src={item.posterURL} title={item.title} />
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
                label={item.archivedAt ? "已归档" : subscriptionStatusLabels[item.status] || "状态未知"}
              />
              <button
                className="primary subtle"
                onClick={() => navigate(detailUrl("/subscriptions", item.id, params))}
              >
                查看详情
              </button>
              <button
                className="icon-button"
                aria-label="更多操作"
                onClick={() => navigate(detailUrl("/subscriptions", item.id, params))}
              >
                <MoreHorizontal size={18} />
              </button>
            </div>
          </article>
        ))}
      </section>
    </>
  );
}
