import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { NativeSelect } from "@/components/ui/native-select";
import { ActionNotice } from "../../../shared/ui";
import { useActionFeedback } from "../../../hooks";
import type { SubscriptionDetail } from "../../../types";
import { sourceLabel } from "../../../uiLabels";

const sources = ["pansou", "rss", "telegram", "torznab"] as const;
const resolutions = ["4K", "1080p", "720p"];
const qualities = ["Dolby Vision", "HDR", "HEVC", "AVC", "SDR"];
type Source = typeof sources[number];
export type PreferenceChanges = { preferredSource: Source | null; resolution: string | null; quality: string | null };

export function SubscriptionPreferences({
  subscription, onSave,
}: {
  subscription: SubscriptionDetail;
  onSave: (changes: PreferenceChanges) => Promise<void>;
}) {
  const { preferredSource, resolution, quality } = subscription;
  const selected = new Set(quality?.split(/[,，]/).map((value) => value.trim()).filter(Boolean));
  const action = useActionFeedback();
  return (
    <details className="secondary-details">
      <summary>高级选源偏好</summary>
      <p className="muted">默认沿用全局选源规则。偏好只影响之后的匹配排序，不替换已入库文件。</p>
      <form key={JSON.stringify([preferredSource, resolution, quality])} className="subscription-season-fields subscription-preferences" onSubmit={(event) => {
        event.preventDefault();
        const form = event.currentTarget;
        const values = new FormData(form);
        const source = values.get("preferredSource");
        const resolution = values.get("resolution");
        void action.run(() => onSave({
          preferredSource: sources.find((value) => value === source) ?? null,
          resolution: typeof resolution === "string" && resolution ? resolution : null,
          quality: values.getAll("quality").join(",") || null,
        }), "已保存选源偏好，下次匹配时生效", { commitDraft: true, target: form });
      }}>
        <Label>来源
          <NativeSelect name="preferredSource" defaultValue={preferredSource || ""}>
            <option value="">沿用全局</option>
            {sources.map((source) => <option value={source} key={source}>{sourceLabel(source)}</option>)}
          </NativeSelect>
        </Label>
        <Label>分辨率
          <NativeSelect name="resolution" defaultValue={resolution || ""}>
            <option value="">沿用全局</option>
            {resolutions.map((value) => <option key={value}>{value}</option>)}
          </NativeSelect>
        </Label>
        <fieldset>
          <legend>画质与编码</legend>
          <p className="muted">不选则沿用全局。</p>
          <div className="subscription-quality-options">{qualities.map((value) => <Label key={value}>
            <NativeCheckbox name="quality" value={value} defaultChecked={selected.has(value)} />{value}
          </Label>)}</div>
        </fieldset>
        <Button variant="outline" type="submit" disabled={action.busy}>{action.busy ? "正在保存…" : "保存偏好"}</Button>
      </form>
      <ActionNotice feedback={action.feedback} />
    </details>
  );
}
