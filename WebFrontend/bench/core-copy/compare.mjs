import {readFile,readdir} from "node:fs/promises";
import {join} from "node:path";
import {baselineSha,cases} from "./fixture.mjs";
async function reports(dir) {
  const result={};
  for(const path of await readdir(dir,{recursive:true}))
    if(/(^|\/)core-copy-(desktop|mobile)\.json$/u.test(path)){
      const report=JSON.parse(await readFile(join(dir,path),"utf8"));
      if(result[report.project])throw Error("duplicate project evidence "+report.project);
      result[report.project]=report;
    }
  return result;
}
const [old,cur]=await Promise.all(process.argv.slice(2).map(reports));
const comparison=[];
for(const profile of ["desktop","mobile"]){
  const a=old[profile], b=cur[profile];
  if(a?.commit!==baselineSha||!b?.commit||a.failures?.length||b.failures?.length)throw Error("missing or invalid source report "+profile);
  const pairs=cases.map(({key,newOnly})=>{
    const x=a.inventory.find(s=>s.key===key), y=b.inventory.find(s=>s.key===key);
    if(!y||(!x&&!newOnly))throw Error("missing comparable state "+key);
    return {key,old:x?.chars??null,new:y.chars,comparable:!newOnly};
  });
  const oldChars=pairs.reduce((n,p)=>n+(p.comparable?p.old:0),0),newChars=pairs.reduce((n,p)=>n+(p.comparable?p.new:0),0);
  if(oldChars===0)throw Error("invalid denominator "+profile);
  const percent=100*(oldChars-newChars)/oldChars;
  comparison.push({profile,old:a.commit,new:b.commit,oldChars,newChars,percent,pairs});
  if(percent<40)process.exitCode=1;
}
console.log(JSON.stringify(comparison,null,2));
