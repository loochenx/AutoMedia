import { copyText } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import { ActionNotice } from "../../../shared/ui";
import type { JobDetail } from "../../../types";
import { dateTimeLabel } from "../../../uiLabels";

// A failed local task or a saved pending state cannot establish the 115 outcome.
export function TransferRecord({ job }: { job: JobDetail }) {
  const copy = useActionFeedback();
  const offline = job.transferType === "ed2k" || job.transferType === "magnet";
  const record = offline ? "离线下载" : "转存";
  const directory = job.targetDir;
  return (
    <section className="transfer-record" aria-label="本地保存的转存信息">
      <strong>请到 115 核对{record}结果</strong>
      <p>查看{record}记录和目标目录，确认本集是否已保存。结果不明时请勿重复提交。</p>
      <dl>
        <dt>接收任务号</dt><dd>{job.providerReceiveId || "本地暂无记录"}</dd>
        {directory && <><dt>目标目录</dt><dd>{directory}</dd></>}
        {job.lastReceiveCheckedAt && <><dt>上次核对</dt><dd>{dateTimeLabel(job.lastReceiveCheckedAt)}</dd></>}
      </dl>
      {directory && <button type="button" className="quiet" aria-label="复制目标目录" disabled={copy.busy} onClick={() => void copy.run(async () => {
        try { await copyText(directory); }
        catch { throw new Error("复制失败，请选中目录手动复制。"); }
      }, "已复制目标目录")}>
        <span aria-live="polite">{copy.feedback?.tone === "success" ? copy.feedback.message : "复制目标目录"}</span>
      </button>}
      {copy.feedback?.tone === "error" && <ActionNotice feedback={copy.feedback} />}
      <p className="muted">刷新只读取本地记录，不会查询 115 或结束待办。</p>
    </section>
  );
}
