import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, DetailBackLink, Empty, ErrorState, type HeaderAction, Loading, PageHeader } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { mediaTypeLabel } from "../uiLabels";
import { detailUrl, listUrl } from "./detailNav";

/** 详情页读到的 TMDB 条目，见 app/routes/product.py 的 discovery_detail()。 */
type TmdbDiscoveryDetail = {
  id: number;
  mediaType: string;
  title: string;
  originalTitle?: string | null;
  overview?: string | null;
  posterPath?: string | null;
  posterURL?: string | null;
  releaseDate?: string | null;
  status?: string | null;
  rating?: number | null;
  runtime?: number | null;
  genres: string[];
  subscribed: boolean;
  subscriptionId?: string | null;
  inLibrary: boolean;
  // media_details() 从不返回这四个字段，是历史遗留的兜底读取；保留原样但标为可选。
  name?: string | null;
  tmdbId?: number | null;
  season?: number | null;
  firstAirDate?: string | null;
};

/** POST /api/v1/subscriptions 的返回体，见 app/routes/product.py 的 create_subscription()。 */
type SubscriptionCreateResult = {
  id: string;
  jobId: string;
  restored: boolean;
};

/**
 * 一个还没被订阅的 TMDB 条目。它和订阅详情是同一种页面——同样的返回链接、同样
 * 的页头动作、同样的字段表——区别只在页头那颗按钮是「创建订阅」而不是「重新执行
 * 订阅」。订阅成功后直接落到那条订阅的详情，这一页的使命就结束了。
 */
export function TmdbDetailPage() {
  const { mediaType = "tv", tmdbId = "" } = useParams();
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const client = useQueryClient();
  const action = useActionFeedback();
  const kind = mediaType === "movie" ? "movie" : "tv";
  // 从搜索结果进来的占绝大多数，退回去要回到那一屏结果而不是列表；地址里的
  // "discover" 和 "q" 一起带着当时那一屏，说清楚回哪儿就行。
  const back = (
    <DetailBackLink to={listUrl("/subscriptions", params)}>
      {params.get("discover") === "1" ? "返回搜索结果" : "返回订阅"}
    </DetailBackLink>
  );
  const detail = useQuery({
    queryKey: ["discover-detail", kind, tmdbId],
    queryFn: () => api<TmdbDiscoveryDetail>(`/api/v1/discovery/${kind}/${tmdbId}`),
    enabled: Boolean(tmdbId),
  });

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>TMDB 上找不到这个条目</Empty></>;

  const media = detail.data;
  const subscribed = Boolean(media.subscribed);
  const subscriptionId = media.subscriptionId;
  const actions: HeaderAction[] = subscribed ? (
    subscriptionId ? [{
      key: "open-subscription",
      label: "查看订阅",
      primary: true,
      onSelect: () => navigate(detailUrl("/subscriptions", subscriptionId, params)),
    }] : []
  ) : [{
    key: "subscribe",
    label: "创建订阅",
    primary: true,
    disabled: action.busy,
    onSelect: () => void action.run(async () => {
      const result = await post<SubscriptionCreateResult>("/api/v1/subscriptions", {
        title: media.title || media.name,
        originalTitle: media.originalTitle,
        tmdbId: Number(media.tmdbId || tmdbId),
        kind,
        season: media.season || 1,
        posterPath: media.posterPath,
        releaseDate: media.releaseDate,
        firstAirDate: media.firstAirDate,
      });
      await client.invalidateQueries({ queryKey: ["subscriptions"] });
      await client.invalidateQueries({ queryKey: ["discover"] });
      // 订完就该看这条订阅在做什么，而不是退回结果墙再找一遍。
      if (result?.id) navigate(detailUrl("/subscriptions", result.id, params), { replace: true });
      return result;
    }, "订阅已创建"),
  }];

  return (
    <>
      {back}
      <PageHeader title={media.title || media.name || "媒体详情"} actions={actions} />
      <ActionNotice feedback={action.feedback} />
      <div className="detail-stack">
        <p>{media.overview || "暂无简介"}</p>
        <dl className="detail-grid">
          <dt>类型</dt><dd>{mediaTypeLabel(kind)}</dd>
          <dt>TMDB ID</dt><dd>{media.tmdbId || tmdbId}</dd>
          <dt>首播</dt><dd>{media.firstAirDate || media.releaseDate || "—"}</dd>
          <dt>媒体库</dt><dd>{media.inLibrary ? "已入库" : "未入库"}</dd>
          <dt>订阅</dt><dd>{subscribed ? "已订阅" : "未订阅"}</dd>
        </dl>
      </div>
    </>
  );
}
