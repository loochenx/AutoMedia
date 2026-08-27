import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { PosterImage } from "../components/PosterImage";
import { Empty, ErrorState, ImeInput, Loading, PageHeader, SegmentedFilter, Status } from "../components/UI";
import { useFilters } from "../hooks";
import type { CursorPage } from "../types";
import { detailUrl, legacyDetailUrl } from "./detailNav";
import { episodeSummary, mediaBadges } from "./libraryParts";

const kinds: Array<[string, string]> = [["", "全部类型"], ["movie", "电影"], ["tv", "剧集"]];
// 电影没有「追不追更」这一说，恒定是 complete，所以这一栏只在类型选了剧集时出现。
// 三个档位就是后端 read_status 的三个取值，缺集优先：一部完结的剧要是还缺集，
// 它该出现在「缺集」里，那才是要动手的那一档。
// in_library 不做档位——它是播出状态还没取回来的退路，不是一种可筛的结论。
const airing: Array<[string, string]> = [
  ["", "全部"], ["partial", "缺集"], ["current_complete", "追更中"], ["ended", "完结"],
];

export function LibraryPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const [filters, update] = useFilters({
    query: "",
    kind: "",
    libraryId: "",
    status: "",
  });
  const cursor = params.get("cursor") || "";
  // Detail used to open in a drawer over this page. Keep the old query
  // parameter working for bookmarks and older links.
  const legacyId = params.get("id");
  const search = new URLSearchParams({ ...filters, limit: "50" });
  if (cursor) search.set("cursor", cursor);
  const list = useQuery({
    queryKey: ["library", search.toString()],
    queryFn: () =>
      api<CursorPage<any>>(`/api/v1/library?${search.toString()}`),
  });
  const libraries = useQuery({
    queryKey: ["library-options"],
    queryFn: () => api<any[]>("/api/v1/library/options"),
  });
  const updateParams = (mutate: (next: URLSearchParams) => void) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      mutate(next);
      return next;
    });
  };

  // 追剧状态只对剧集成立。类型一切走就把它撤掉，否则地址里留着一个界面上已经
  // 看不见的筛选条件，用户会看到一面空货架却找不到是谁在滤。
  const changeKind = (value: string) => updateParams((next) => {
    if (value) next.set("kind", value);
    else next.delete("kind");
    if (value !== "tv") next.delete("status");
    next.delete("cursor");
  });

  if (legacyId) return <Navigate replace to={legacyDetailUrl("/library", params)} />;

  return (
    <>
      <PageHeader
        title="媒体库"
      />
      <div className="filter-bar library-filters">
        <label className="filter-search">
          <Search size={16} />
          <ImeInput
            value={filters.query}
            onChange={(event) => update("query", event.target.value)}
            placeholder="搜索标题"
          />
        </label>
        {/* Emby 媒体库随用户自己的库增减，选项还带着计数，做成分段会把筛选条撑成好几行。 */}
        <select value={filters.libraryId} onChange={(event) => update("libraryId", event.target.value)}>
          <option value="">全部 Emby 媒体库</option>
          {(libraries.data || []).map((library) => (
            <option key={library.libraryId} value={library.libraryId}>
              {library.libraryName}（{library.itemCount}）
            </option>
          ))}
        </select>
        <SegmentedFilter label="类型" value={filters.kind} options={kinds} onChange={changeKind} />
        {filters.kind === "tv" && (
          <SegmentedFilter label="追剧状态" value={filters.status} options={airing} onChange={(value) => update("status", value)} />
        )}
      </div>
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty hint="这一页是 Emby 媒体库的镜像。订阅入库后条目会自动出现，也可以在「配置中心 → 服务连接」里手动同步一次。">暂无媒体</Empty> : (
        <section className="poster-grid">
          {list.data.items.map((item: any) => (
            <button className="poster-card" key={item.id} onClick={() => navigate(detailUrl("/library", item.id, params))}>
              <div className="poster">
                <PosterImage src={item.posterURL} title={item.title} variant="card" />
                <div className="poster-badges">
                  {mediaBadges(item).map((badge) => (
                    <Status key={badge.value} value={badge.value} label={badge.label} />
                  ))}
                </div>
              </div>
              <strong>{item.title}</strong>
              <span>{[item.productionYear || "年份未知", item.kind === "tv" ? episodeSummary(item) : null].filter(Boolean).join(" · ")}</span>
            </button>
          ))}
        </section>
      )}
      <div className="pagination">
        {list.data?.nextCursor && <button onClick={() => updateParams((next) => next.set("cursor", list.data!.nextCursor!))}>下一页</button>}
      </div>
    </>
  );
}
