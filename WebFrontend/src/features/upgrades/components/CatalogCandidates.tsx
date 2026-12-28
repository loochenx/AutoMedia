import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../../../api";
import {
  type Acquisition,
  type AcquisitionTicket,
  type CatalogOption,
  describeSize,
  describeSpecs,
  UPGRADE_API_BASE,
  upgradeLabel,
} from "../model/upgradeModel";

export function CatalogCandidates({
  runId,
  itemId,
  enabled,
  acquisition,
  onAuthorize,
}: {
  runId: string;
  itemId: string;
  enabled: boolean;
  acquisition?: Acquisition;
  onAuthorize: (previewId: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [resource, setResource] = useState("");
  const [ticket, setTicket] = useState<AcquisitionTicket | null>(null);
  const prefix = UPGRADE_API_BASE + "upgrade-runs/" + encodeURIComponent(runId) + "/items/" + encodeURIComponent(itemId);

  const search = useQuery({
    queryKey: ["upgrade", "catalog", runId, itemId],
    enabled: open,
    queryFn: () => api<{ items: CatalogOption[] }>(prefix + "/catalog-candidates"),
    retry: false,
    refetchOnWindowFocus: false,
  });

  const prepare = useMutation({
    mutationFn: (resourceId: string) =>
      api<AcquisitionTicket>(prefix + "/acquisition-preview", {
        method: "POST",
        body: JSON.stringify({ resourceId }),
      }),
    onSuccess: setTicket,
    retry: false,
  });

  const available = (search.data?.items || []).filter(
    (option): option is CatalogOption & { resourceId: string } => option.canCheckFile === true && !!option.resourceId,
  );
  const canPrepare = enabled && (!acquisition || acquisition.state === "blocked" || acquisition.state === "cancelled");
  const reset = () => {
    setTicket(null);
    prepare.reset();
  };

  return (
    <details open={open}>
      <summary
        onClick={event => {
          event.preventDefault();
          setOpen(value => !value);
        }}
      >
        查看资源库候选
      </summary>
      <p className="muted">只查已收录的来源，不下载。下面的规格是标题预估，不能用于直接替换。</p>
      {search.isPending && open && <p role="status">正在查询资源库…</p>}
      {search.error && <p role="alert">{search.error.message}</p>}
      {search.data &&
        (search.data.items.length ? (
          <ul>
            {search.data.items.map((option, index) => (
              <li key={option.resourceId || option.title + index}>
                {option.title} · {option.source || "未知来源"} · {upgradeLabel(option.reason)}
                <p className="muted">{describeSpecs({ ...option, size: null })}</p>
              </li>
            ))}
          </ul>
        ) : (
          <p>未找到身份及规格可供核对的来源。</p>
        ))}
      {canPrepare && available.length > 0 && (
        <div className="upgrade-acquisition">
          {!ticket && (
            <div className="button-row">
              <Label>
                选择要核对的来源{" "}
                <NativeSelect
                  value={resource}
                  disabled={prepare.isPending}
                  onChange={event => {
                    reset();
                    setResource(event.target.value);
                  }}
                >
                  <option value="">请选择</option>
                  {available.map(option => (
                    <option key={option.resourceId} value={option.resourceId}>
                      {option.title} · {option.source}
                    </option>
                  ))}
                </NativeSelect>
              </Label>
              <Button variant="outline" disabled={!resource || prepare.isPending} onClick={() => prepare.mutate(resource)}>
                核对文件
              </Button>
            </div>
          )}
          {prepare.isPending && <p role="status">正在核对分享文件，不提交获取…</p>}
          {prepare.error && <p role="alert">{prepare.error.message}</p>}
          {ticket && (
            <div className="upgrade-ticket">
              <p>
                <strong>{ticket.name}</strong> · {describeSize(ticket.size)}
              </p>
              <p>只获取这一个文件。保留原版，获取后需重新预览才能替换。</p>
              <div className="button-row">
                <Button
                  onClick={() => {
                    onAuthorize(ticket.previewId);
                    reset();
                  }}
                >
                  获取这个文件，保留原版
                </Button>
                <Button variant="outline" onClick={reset}>返回</Button>
              </div>
            </div>
          )}
        </div>
      )}
    </details>
  );
}
