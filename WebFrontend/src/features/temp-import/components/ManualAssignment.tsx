import { useState } from "react";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { post } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import { ActionNotice, useConfirm } from "../../../shared/ui";

type Choice = { subscriptionId: string; kind: string; tmdbId: number; season: number; episode: number };
type Option = Omit<Choice, "episode"> & { title: string };
type Plan = { planToken: string; fileName: string; targetTitle: string; tmdbId: number; season: number; episode: number };
export function ManualAssignment({ path, revision, fileId, options, retryChoice, onChanged, existingChoice }: {
  path: string; revision: number; fileId: string; options: Option[];
  retryChoice?: Choice | null; onChanged: () => Promise<void>; existingChoice: boolean;
}) {
  const [show, setShow] = useState(!existingChoice);
  const [sub, setSub] = useState(retryChoice?.subscriptionId ?? "");
  const [tmdb, setTmdb] = useState(retryChoice ? String(retryChoice.tmdbId) : "");
  const [season, setSeason] = useState(retryChoice ? String(retryChoice.season) : "");
  const [episode, setEpisode] = useState(retryChoice ? String(retryChoice.episode) : "");
  const action = useActionFeedback();
  const confirm = useConfirm();
  const selected = options.find(o => o.subscriptionId === sub);
  const valid = !!selected && /^\d+$/.test(tmdb) && Number(tmdb) > 0 && /^\d+$/.test(season) && /^\d+$/.test(episode) && (selected.kind === "movie" ? Number(season)===0&&Number(episode)===0 : Number(episode)>0);
  const plan = () => void action.run(async () => {
    const p = await post<Plan>(path + "/plan", { revision, fileId, subscriptionId: sub, kind: selected!.kind, tmdbId: Number(tmdb), season: Number(season), episode: Number(episode), retry: !!retryChoice });
    confirm.ask({
      title: retryChoice ? "重试尚未执行的入库" : "核对文件与目标",
      message: p.fileName + " → " + p.targetTitle + (selected?.kind === "movie" ? "" : " · S"+p.season+"E"+p.episode) + "。仅入库此文件，不覆盖已有版本。",
      confirmLabel: retryChoice ? "确认重试" : "确认入库",
      onConfirm: () => void action.run(async () => {
        const result = await post<{jobId:string; state:string}>(path + (retryChoice ? "/retry" : "/import"), { planToken: p.planToken });
        await onChanged(); return result;
      }, "已提交入库作业"),
    });
  }, "");
  if (!show) return <Button variant="outline" onClick={()=>setShow(true)}>纠正作品或集数</Button>;
  if (!options.length) return <p>暂无可选订阅，请先添加订阅。</p>;
  return <div className="temp-import-detail">
    {confirm.element}
    <ActionNotice feedback={action.feedback}/>
    <Label>目标订阅<NativeSelect aria-label="目标订阅" value={sub} disabled={!!retryChoice||action.busy} onChange={e=>{
      const option=options.find(o=>o.subscriptionId===e.target.value);
      setSub(e.target.value);setTmdb(option?String(option.tmdbId):"");
      setSeason(option?(option.kind==="movie"?"0":String(option.season||1)):"");setEpisode(option?.kind==="movie"?"0":"");
    }}>
      <option value="">请选择订阅</option>
      {options.map(o=><option key={o.subscriptionId} value={o.subscriptionId}>{o.title}{o.season>0?" · 第"+o.season+"季":""}</option>)}
    </NativeSelect></Label>
    {selected && <>
      <Label>TMDB 编号<Input aria-label="TMDB 编号" inputMode="numeric" value={tmdb} disabled={!!retryChoice||action.busy} onChange={e=>setTmdb(e.target.value)}/></Label>
      {selected.kind==="tv"&&<>
        <Label>季<Input aria-label="季" inputMode="numeric" value={season} disabled={!!retryChoice||action.busy} onChange={e=>setSeason(e.target.value)}/></Label>
        <Label>集<Input aria-label="集" inputMode="numeric" value={episode} disabled={!!retryChoice||action.busy} onChange={e=>setEpisode(e.target.value)}/></Label>
      </>}
    </>}
    <Button disabled={!valid||action.busy} onClick={plan}>{retryChoice?"核对原重试目标":"核对入库目标"}</Button>
  </div>;
}
