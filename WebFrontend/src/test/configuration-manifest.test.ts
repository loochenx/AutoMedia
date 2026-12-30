import { expect, it } from "vitest";
import { checkManifest, parseManifest, manifestFormat } from "@/features/system/config/persistent/manifest";
import { editable, revisioned, type Field, type Snapshot } from "@/features/system/config/persistent/model";

const ordinary:Field={sensitive:false,configured:false,editable:true,restartRequired:true,supported:true,source:"default",state:"unset"};
const fields=Object.fromEntries(["tempDir","pan115Cookie","tmdbAPIBaseURL","playBaseURL"].map(key=>[key,ordinary]));
const snapshot:Snapshot={revision:2,effectiveRevision:1,restartRequiredKeys:[],portableKeys:Object.keys(fields),fields};
const file=(settings:Record<string,unknown>)=>JSON.stringify({format:manifestFormat,settings});
it("拒绝含凭据、私有端点或隐藏重复字段的配置文件",()=>{
  for(const text of [file({pan115Cookie:"private-test-value"}),file({tmdbAPIBaseURL:"https://private.invalid"}),file({playBaseURL:"/proxy/custom-app"}),file({tempDir:["bad"]}),
    '{"format":"automedia.settings.v1","settings":{"pan115Cookie":"earlier-private"},"settings":{"tempDir":"/tmp"}}',
    '{"format":"automedia.settings.v1","settings":{"tempDir":"foo","temp\\u0044ir":"bar"}}']) {
    expect(()=>parseManifest(text,snapshot)).toThrow();
  }
});
it("允许明确的公开端点与不含值的脱敏说明",()=>{
  const file={format:manifestFormat,settings:{tmdbAPIBaseURL:"https://api.tmdb.org/3",playBaseURL:"/proxy/play"},omissions:[{key:"pan115Cookie",configured:true,reason:"private"}]};
  expect(()=>checkManifest(file,snapshot)).not.toThrow();
  expect(()=>checkManifest({...file,omissions:[{...file.omissions[0],value:"not-for-export"}]},snapshot)).toThrow();
});
it("只读部署凭据即便错误宣称可编辑也不能修改",()=>{
  expect(editable("pan115Cookie",ordinary)).toBe(false);
  expect(editable("tempDir",{...ordinary,editable:false})).toBe(false);
  expect(editable("tempDir",ordinary)).toBe(true);
  expect(revisioned(snapshot)).toBe(true);
  expect(revisioned({...snapshot,fields:{tempDir:{...ordinary,editable:undefined}}})).toBe(false);
});
it("客户端按字段和值双重白名单检查，不把错误类型、未支持字段或未识别字段传给服务器",()=>{
  const kinds=["httpProxy","privateFutureSetting","logBufferSize","tmdbUseProxy","targetDir","resourcePrewarmScope"];
  const s={...snapshot,fields:{...snapshot.fields,...Object.fromEntries(kinds.map(k=>[k,ordinary]))},portableKeys:[...snapshot.portableKeys,...kinds]};
  for(const settings of [{httpProxy:"secret"},{privateFutureSetting:"secret"},{logBufferSize:"secret"},{logBufferSize:1.23},{tmdbUseProxy:"true"},{targetDir:"https://example.invalid/token"},{targetDir:"/a/../b"},{resourcePrewarmScope:"disabled"}]){
    expect(()=>parseManifest(file(settings),s)).toThrow();
  }
  expect(()=>parseManifest(file({logBufferSize:3000,tmdbUseProxy:false,targetDir:"/Media"}),s)).not.toThrow();
  expect(()=>parseManifest(file({logBufferSize:3000}),{...s,fields:{...s.fields,logBufferSize:{...ordinary,supported:false}}})).toThrow();
});
it("脱敏说明不能重复或与可导入设置重叠",()=>{
  const omission={key:"tempDir",configured:true,reason:"not_portable"};
  for(const [settings,omissions] of [[{tempDir:"/media"},[omission]],[{},[omission,omission]]]){
    expect(()=>checkManifest({format:manifestFormat,settings,omissions},snapshot)).toThrow();
  }
});
