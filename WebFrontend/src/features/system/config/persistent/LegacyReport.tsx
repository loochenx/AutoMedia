import {useRef,useState} from "react";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { readLegacyReport,reportLimit,type Summary } from "./parseLegacyReport";

// File contents never enter React state or a server request. This section has
// no mutation, upload, approval token or live-data binding.
export function LegacyReport(){
  const input=useRef<HTMLInputElement>(null);
  const [summary,setSummary]=useState<Summary|null>(null),[error,setError]=useState(""),[loading,setLoading]=useState(false);
  async function open(file:File){
    setSummary(null);setError("");setLoading(true);
    try {if(!file.size||file.size>reportLimit)throw Error("请选择 4 MB 以内的脱敏报告。");setSummary(readLegacyReport(await file.text()));}
    catch(err){setError(err instanceof Error?err.message:"无法读取报告。");}
    finally {setLoading(false);if(input.current)input.current.value="";}
  }
  return <details className="secondary-details"><summary>旧版配置迁移报告</summary>
    <p>只在本机查看离线报告，不会导入配置或启用来源。</p>
    <Input hidden ref={input} type="file" accept=".json,application/json" aria-label="旧版迁移报告文件" disabled={loading} onChange={e=>{const file=e.target.files?.[0];if(file)void open(file);}}/>
    <Button variant="outline" type="button" disabled={loading} onClick={()=>input.current?.click()}>{loading?"读取中…":"打开脱敏报告"}</Button>
    {error&&<p role="alert">{error}</p>}
    {summary&&<section aria-label="旧版迁移报告摘要">
      <p>可补回的设置：{summary.restore.length?summary.restore.join("、"):"无"}</p>
      <p>可恢复为停用草稿：{summary.drafts.length?summary.drafts.map(x=>x.label+" "+x.count).join("、"):"无"}</p>
      {summary.schedulesNeedingReview>0&&<p>{summary.schedulesNeedingReview} 条计划保留了旧版时间，启用前需核对。</p>}
      <details><summary>其他设置与待核实项</summary><ul>{summary.outcomes.map(x=><li key={x.label}>{x.label}：{x.count}</li>)}{summary.unmapped>0&&<li>未识别的配置项：{summary.unmapped}</li>}</ul></details>
    </section>}
  </details>;
}
