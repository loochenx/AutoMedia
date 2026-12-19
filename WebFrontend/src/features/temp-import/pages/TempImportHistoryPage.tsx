import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useParams } from "react-router-dom";
import { api } from "../../../api";
import { ErrorState, Loading, OffsetPager, PageHeader } from "../../../shared/ui";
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
      <PageHeader title="旧预演记录" />
      {history.isLoading ? (
        <Loading />
      ) : history.error ? (
        <ErrorState error={history.error} />
      ) : (
        <section className="temp-import-list">
          <p className="muted">
            {stateLabel(history.data?.state)} · 共 {history.data?.total || 0} 个视频
          </p>
          {history.data?.items.map(item => (
            <article className="temp-import-row" key={item.fileId}>
              <strong>{item.source.path}</strong>
              <p className="muted">{stateLabel(item.result?.status || item.status)}</p>
              {item.plan?.cloudPath && <p>目标：{item.plan.cloudPath}</p>}
              {item.recycle?.map(path => (
                <p className="op-failed" key={path}>
                  回收站：{path}
                </p>
              ))}
            </article>
          ))}
          <OffsetPager label="旧预演分页" limit={50} offset={offset} total={history.data?.total} onChange={setOffset} />
        </section>
      )}
    </>
  );
}
