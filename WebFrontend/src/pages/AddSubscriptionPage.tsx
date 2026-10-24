import { useNavigate } from "react-router-dom";
import { FilterBar, PageHeader } from "../components/UI";
import { useFilters } from "../hooks";
import { MediaSearch } from "./MediaSearch";

/** 独立的新增入口：先搜 TMDB，再选条目，最后在详情页确认订阅范围。 */
export function AddSubscriptionPage() {
  const navigate = useNavigate();
  const [filters, update] = useFilters({ q: "", kind: "tv" });
  const mediaType = filters.kind === "movie" ? "movie" : "tv";
  const keyword = filters.q.trim();

  return (
    <div className="add-subscription-page">
      <PageHeader
        title="添加订阅"
        actions={[{
          key: "back-to-subscriptions",
          label: "返回订阅",
          onSelect: () => navigate("/subscriptions"),
        }]}
      />
      <ol className="subscription-flow-steps" aria-label="添加订阅步骤">
        <li className={!keyword ? "is-active" : undefined}>搜索</li>
        <li className={keyword ? "is-active" : undefined}>选择内容</li>
        <li>确认订阅</li>
      </ol>
      <FilterBar
        search={{
          value: filters.q,
          placeholder: "搜索片名或原名",
          onChange: (value) => update("q", value),
        }}
      >
        <select
          aria-label="媒体类型"
          value={mediaType}
          onChange={(event) => update("kind", event.target.value)}
        >
          <option value="tv">剧集</option>
          <option value="movie">电影</option>
        </select>
      </FilterBar>
      <div className="subscription-search-results" aria-live="polite">
        <MediaSearch query={keyword} mediaType={mediaType} />
      </div>
    </div>
  );
}
