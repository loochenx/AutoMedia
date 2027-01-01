import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useParams } from "react-router-dom";
import { api } from "../../../api";
import { DetailBackLink, ErrorState, Loading, OffsetPager, PageHeader } from "../../../shared/ui";
import { stateLabel } from "../../../uiLabels";
import type { HistoricalPreview } from "../model/tempImportModel";

export function TempImportHistoryPage() {
  const { previewId = "" } = useParams();
  return <TempImportHistoryPageContent key={previewId} previewId={previewId} />;
}

function TempImportHistoryPageContent({ previewId }: { previewId: string }) {
  const [offset, setOffset] = useState(0);
  const history = useQuery({
    queryKey: ["temp-import-history", previewId, offset],
    queryFn: ({ signal }) =>
      api<HistoricalPreview>(`/api/v1/temp-import/previews/${encodeURIComponent(previewId)}?offset=${offset}&limit=50`, { signal }),
    enabled: !!previewId,
  });

  return (
    <>
      <DetailBackLink to="/library/import">返回人工入库</DetailBackLink>
      <PageHeader title="旧预演记录" />
      {history.isLoading ? (
        <Loading />
      ) : history.error ? (
        <ErrorState error={history.error} />
      ) : (
        <section className="panel-stack">
          <p className="muted">
            历史记录 · {stateLabel(history.data?.state)} · 共 {history.data?.total || 0} 个视频
          </p>
          <div className="list">
            {history.data?.items?.map(item => (
              <article className="list-row" key={item.fileId}>
                <div>
                  <strong className="break-all">{item.source.path}</strong>
                  <p>{stateLabel(item.result?.status || item.status)}</p>
                  {item.plan?.cloudPath && <p className="break-all">目标：{item.plan.cloudPath}</p>}
                  {item.recycle?.map(path => (
                    <p className="op-failed break-all" key={path}>
                      回收站：{path}
                    </p>
                  ))}
                </div>
              </article>
            ))}
          </div>
          <OffsetPager label="旧预演分页" limit={50} offset={offset} total={history.data?.total} onChange={setOffset} />
        </section>
      )}
    </>
  );
}
