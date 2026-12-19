import { useNavigate } from "react-router-dom";
import { FilterBar, PageHeader, SegmentedFilter } from "../../../shared/ui";
import { useFilters } from "../../../hooks";
import { MediaSearch } from "../components/MediaSearch";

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
      <FilterBar
        search={{
          value: filters.q,
          placeholder: "搜索片名",
          onChange: (value) => update("q", value),
        }}
      >
        <SegmentedFilter label="媒体类型" value={mediaType} options={[["tv", "剧集"], ["movie", "电影"]]} onChange={(value) => update("kind", value)} />
      </FilterBar>
      <div className="subscription-search-results" aria-live="polite">
        <MediaSearch query={keyword} mediaType={mediaType} />
      </div>
    </div>
  );
}
