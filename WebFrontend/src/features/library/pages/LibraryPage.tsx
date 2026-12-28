import { PosterLink } from "../../../shared/components/PosterLink";
import { Button } from "@/components/ui/button";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Navigate, useSearchParams } from "react-router-dom";
import { api } from "../../../api";
import { PosterImage } from "../../../shared/components/PosterImage";
import { Empty, ErrorState, FilterBar, Loading, LoadMore, PageHeader, SegmentedFilter, Status } from "../../../shared/ui";
import { usePosterListReturn } from "../../../shared/components/posterReturn";
import { useCompactHeader, useDebouncedValue, useFilters } from "../../../hooks";
import type { CursorPage, LibraryItem, LibraryOption } from "../../../types";
import { detailUrl, legacyDetailUrl, listUrl, posterFilters } from "../../../shared/lib/detailNav";
import { episodeSummary, mediaBadges } from "../model/libraryParts";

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
  const compact = useCompactHeader();
  const [filters, update, reset] = useFilters({
    query: "",
    kind: "",
    libraryId: "",
    status: "",
  });
  const legacyId = params.get("id");
  const keyword = useDebouncedValue(filters.query);
  const search = new URLSearchParams({ limit: "50" });
  for (const [key, value] of Object.entries({ ...filters, query: keyword })) {
    if (value && (key !== "status" || filters.kind === "tv")) search.set(key, value);
  }
  const queryKey = ["library", search.toString()];
  const list = useInfiniteQuery({
    queryKey,
    initialPageParam: "",
    queryFn: ({ pageParam, signal }) => {
      const page = new URLSearchParams(search);
      if (pageParam) page.set("cursor", String(pageParam));
      return api<CursorPage<LibraryItem>>(`/api/v1/library?${page.toString()}`, { signal });
    },
    getNextPageParam: (last) => last.nextCursor || undefined,
  });
  const items = list.data?.pages.flatMap((page) => page.items) || [];
  const wallParams = posterFilters(params, "library");
  const wall = usePosterListReturn(listUrl("/library", wallParams), items.length, queryKey);
  const libraries = useQuery({
    queryKey: ["library-options"],
    queryFn: () => api<LibraryOption[]>("/api/v1/library/options"),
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
      <FilterBar
        search={{
          trackHistory: true,
          value: filters.query,
          placeholder: "搜索标题",
          onChange: (value, session) => update("query", value, session),
        }}
        filters={[{
          key: "libraryId",
          // 本地媒体分类随用户自己的库增减，选项还带着计数，做成分段会把筛选条撑成好几行。
          label: "媒体分类",
          value: filters.libraryId,
          onChange: (value) => update("libraryId", value),
          options: [
            ["", "全部分类"] as [string, string],
            ...(libraries.data || []).map((library): [string, string] =>
              [library.libraryId, `${library.libraryName}（${library.itemCount}）`]),
          ],
        }]}
        compactFilters={filters.kind === "tv" ? [{
          key: "status", segmented: true, label: "追剧状态", value: filters.status, options: airing,
          onChange: (value) => update("status", value),
        }] : []}
        showApplied
        onApplyFilters={(values) => updateParams(next => {
          for (const key of ["libraryId", "status"]) {
            if (values[key] === undefined) continue;
            if (values[key]) next.set(key, values[key]);
            else next.delete(key);
          }
          next.delete("cursor");
        })}
      >
        <SegmentedFilter label="类型" value={filters.kind} options={kinds} onChange={changeKind} />
        {!compact && filters.kind === "tv" && (
          <SegmentedFilter label="追剧状态" value={filters.status} options={airing} onChange={(value) => update("status", value)} />
        )}
      </FilterBar>
      {list.isLoading ? <Loading /> : !list.data && list.error ? <ErrorState error={list.error} /> : !items.length ? <Empty hint={search.size === 1 ? "媒体入库后将自动显示。" : undefined} action={search.size > 1 && <Button variant="outline" type="button" onClick={reset}>清除筛选</Button>}>{search.size > 1 ? "没有匹配的媒体" : "暂无媒体"}</Empty> : (
        <section className="poster-grid" aria-label="媒体列表" ref={wall.grid}>
          {items.map((item) => (
            <PosterLink key={item.id} id={item.id} wall={wall} to={detailUrl("/library", item.id, wallParams)}>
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
            </PosterLink>
          ))}
        </section>
      )}
      <LoadMore
        loaded={items.length}
        total={list.data?.pages[0]?.total}
        loading={list.isFetchingNextPage}
        failed={list.isFetchNextPageError}
        onMore={list.hasNextPage ? () => void list.fetchNextPage() : undefined}
      />
    </>
  );
}
