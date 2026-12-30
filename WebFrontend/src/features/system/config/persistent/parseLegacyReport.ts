import { parseUniqueJSON } from "./manifest";
import { labels } from "./model";

// Accept only the value-free public Plan emitted by the offline CLI. No file,
// path, key, text supplied by the report, or target identifier is rendered.
export const reportLimit = 4 * 1024 * 1024;
const bad = () => { throw new Error("请选择旧版配置迁移工具生成的脱敏报告。"); };
const obj = (v:unknown):v is Record<string,unknown> => !!v && typeof v==="object" && !Array.isArray(v);
const exact = (v:unknown, keys:string[], optional:string[]=[]):v is Record<string,unknown> =>
  obj(v) && keys.every(k=>Object.hasOwn(v,k)) && Object.keys(v).every(k=>keys.includes(k)||optional.includes(k));
const number = (v:unknown,min=0,max=20000):v is number => typeof v==="number" && Number.isSafeInteger(v) && v>=min && v<=max;
const digest = (v:unknown) => typeof v==="string" && /^[0-9a-f]{64}$/.test(v);
const tables = {telegram_channels:"telegram_channel",external_sources:"external_source",operation_schedule:"automation_schedule",inventory_schedule:"asset_scan_schedule"} as const;
const collectionTitles={telegram_channels:"TG 频道",external_sources:"外部来源",operation_schedule:"运维计划",inventory_schedule:"扫描计划"};
const decisions={
  can_restore:"可补回的设置",disabled_draft:"待恢复为停用草稿",already_matches:"与当前一致",keep_current:"保留现有设置",
  keep_explicit_clear:"保留已清除设置",absent_in_backup:"备份中无记录",needs_credential:"需重新提供凭据",
  needs_binding:"需核实绑定",separate_activation:"需另行启用",review:"需人工核实",unsupported:"当前版本不支持",out_of_scope:"不在迁移范围",
} as const;
const reasons = new Set(`bind_current_telegram_account channel_identity_or_settings_unproven check_schedule_before_separate_activation compatible current_binding_protected current_feed_identity_unproven current_value_protected empty_source_value explicit_clear_wins invalid_path invalid_text invalid_type invalid_url inventory_interval_not_supported inventory_root_not_proven no_active_runtime_consumer no_lossless_dedicated_mapping no_source_reference no_source_value no_verified_feed_credential_reference not_a_v68_choice peer_already_present policy_has_no_exact_equivalent preserve_legacy_schedule_for_manual_review presence_only_no_secret_import private_endpoint_requires_local_binding provider_identity_must_be_bound_separately rebind_private_feed_endpoint registry_constraints_reject_value requires_separate_activation same_value schedule_semantics_not_proven schedule_timezone_not_proven separate_scan_activation source_null_not_clear target_collection_unverified target_record_exists target_tombstone target_unreadable unsupported_feed_type`.split(" "));
const extra=new Set(["pan115LoginApp","assetDelivery","inventory","strReplaceRules","monitoredTgChannels","cloudPathPickerResetVersion"]);
export type Summary={restore:string[]; drafts:{label:string;count:number}[]; outcomes:{label:string;count:number}[];unmapped:number; schedulesNeedingReview:number};
export function readLegacyReport(text:string):Summary {
  if(text.length>reportLimit) return bad();
  let x:unknown;
  try{x=parseUniqueJSON(text);}catch{return bad();}
  if(!exact(x,["binding","counts","unmappedConfigFields","entries"]) || !number(x.unmappedConfigFields) || !obj(x.counts) || !Array.isArray(x.entries) || x.entries.length===0 || x.entries.length>80064) return bad();
  const b=x.binding, hashes=["sourceConfigDigest","sourceDatabaseDigest","sourceInstance","targetInstance","planId"];
  if(!exact(b,[...hashes,"targetRevision","sourceCutoff"]) || !hashes.every(k=>digest(b[k])) || !number(b.targetRevision,1,Number.MAX_SAFE_INTEGER) || typeof b.sourceCutoff!=="string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)$/.test(b.sourceCutoff) || !Number.isFinite(Date.parse(b.sourceCutoff)))return bad();
  const tallies=new Map<string,number>(),seen=new Set<string>(),drafts={telegram_channels:0,external_sources:0,operation_schedule:0,inventory_schedule:0}, restore:string[]=[];
  let schedulesNeedingReview=0;
  for(const r of x.entries) {
    if(!exact(r,["key","decision","evidence","reason","current"],["wasEnabled"]) || typeof r.key!=="string" || seen.has(r.key) || typeof r.decision!=="string" || !Object.hasOwn(decisions,r.decision) || typeof r.reason!=="string" || !reasons.has(r.reason) || (typeof r.current!=="string" || !["","unset","stored","cleared","deployment","invalid"].includes(r.current)))return bad();
    seen.add(r.key);
    const [group,id,...rest]=r.key.split(":");
    if(Object.hasOwn(tables,group)){
      const key=group as keyof typeof tables;
      if(rest.length || !digest(id) || r.evidence!==tables[key] || typeof r.wasEnabled!=="boolean" || r.decision==="can_restore")return bad();
      if(r.decision==="disabled_draft"){drafts[key]++;if(key==="operation_schedule" && r.reason==="preserve_legacy_schedule_for_manual_review")schedulesNeedingReview++;}
    } else{
      if((!Object.hasOwn(labels,r.key)&&!extra.has(r.key)) || (typeof r.evidence!=="string" || !["config.json","credential_index","identity_policy"].includes(r.evidence)) || Object.hasOwn(r,"wasEnabled") || r.decision==="disabled_draft")return bad();
      if(r.decision==="can_restore" && Object.hasOwn(labels,r.key))restore.push(labels[r.key]);
    }
    tallies.set(r.decision,(tallies.get(r.decision)??0)+1);
  }
  const counts=x.counts;
  if(Object.entries(counts).some(([k,n])=>!Object.hasOwn(decisions,k)||!number(n,0,80064)||(tallies.get(k)??0)!==n) || [...tallies].some(([k,n])=>counts[k]!==n))return bad();
  return {restore,drafts:Object.entries(drafts).filter(([,count])=>count>0).map(([k,count])=>({label:collectionTitles[k as keyof typeof drafts],count})),
    outcomes:Object.entries(decisions).filter(([k])=>!["disabled_draft","can_restore"].includes(k)&&tallies.has(k)).map(([k,label])=>({label,count:tallies.get(k)!})),unmapped:x.unmappedConfigFields,schedulesNeedingReview};
}
