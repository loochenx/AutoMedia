import { DetailBackLink, FilterBar, PageHeader, SegmentedFilter } from "../../../shared/ui";
import { useFilters } from "../../../hooks";
import { MediaSearch } from "../components/MediaSearch";

/** 独立的新增入口：先搜 TMDB，再选条目，最后在详情页确认订阅范围。 */
export function AddSubscriptionPage() {
  const [filters, update] = useFilters({ q: "", kind: "tv" });
  const mediaType = filters.kind === "movie" ? "movie" : "tv";
  const keyword = filters.q.trim();

  return (
    <div className="add-subscription-page">
      <DetailBackLink to="/subscriptions">返回订阅</DetailBackLink>
      <PageHeader title="添加订阅" />
      <FilterBar
        search={{
          trackHistory: true,
          value: filters.q,
          placeholder: "搜索片名",
          onChange: (value, session) => update("q", value, session),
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
