import {expect,it} from "vitest";
import plan from "./fixtures/v68-config-report.json";
import {readLegacyReport} from "@/features/system/config/persistent/parseLegacyReport";

it("从真实 CLI 合成夹具读取只读报告，不输出外部标识、原名或摘要",()=>{
  const result=readLegacyReport(JSON.stringify(plan));
  expect(result.drafts).toEqual([{label:"TG 频道",count:1},{label:"外部来源",count:1},{label:"运维计划",count:1}]);
  expect(result.schedulesNeedingReview).toBe(1);
  expect(result.restore).toHaveLength(2);expect(result.outcomes).toContainEqual({label:"需重新提供凭据",count:1});
  expect(JSON.stringify(result)).not.toContain(plan.binding.planId);
});
it("拒绝普通配置、重复键、篡改计数与嵌入的地址等未知内容，错误不回显文件值",()=>{
  for(const bad of [
    {format:"automedia.settings.v1",settings:{}},
    {...plan,binding:{...plan.binding,secret:"sensitive-fake"}},
    {...plan,counts:{...plan.counts,disabled_draft:27}},
    {...plan,entries:[...plan.entries,{...plan.entries[0],reason:"sensitive-fake"}]},
    {...plan,entries:plan.entries.map((v,i)=>i===0?{...v,evidence:{toString:"sensitive-fake"}}:v)},
    {...plan,entries:plan.entries.map((v,i)=>i===0?{...v,key:"https://sensitive-fake.invalid"}:v)},
  ]) expect(()=>readLegacyReport(JSON.stringify(bad))).toThrow("请选择旧版配置迁移工具生成的脱敏报告。");
  expect(()=>readLegacyReport(JSON.stringify(plan).replace('"binding":','"binding":{"secret":"sensitive-fake"},"binding":'))).toThrow("脱敏报告");
});
