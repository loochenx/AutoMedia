// Usage: node list-benchmark.mjs BASE_DIST HEAD_DIST OUT_JSON {desktop|mobile}
// Browser runs with ordinary Playwright defaults; no route interception or cache disabling.
import {chromium} from '@playwright/test';
import {createServer} from 'node:http';
import {createHash} from 'node:crypto';
import {readFile,readdir,writeFile} from 'node:fs/promises';
import {join,extname} from 'node:path';
import {cpus,platform,arch} from 'node:os';
import {baseline,fixture,marker,serveIdleConsoleEvents,sizes,stats,views} from './list-fixture.mjs';

const [baseDir,headDir,output,profile]=process.argv.slice(2);
const viewport=({desktop:{width:1440,height:900},mobile:{width:390,height:844}})[profile];
if(!viewport||!output) throw Error('expected baseDist headDist report.json desktop|mobile');
const N=30, pages=new Set(Object.values(views).map(([route])=>route.split('?')[0]));
const mime={'.html':'text/html','.js':'text/javascript','.css':'text/css','.svg':'image/svg+xml','.woff2':'font/woff2','.png':'image/png','.ico':'image/x-icon','.webp':'image/webp','.json':'application/json'};
async function serve(root) {
  const files=new Map();
  async function collect(dir) {
    for(const item of await readdir(join(root,dir),{withFileTypes:true})){
      const name=join(dir,item.name);
      if(item.isDirectory()) await collect(name);
      else if(item.isFile()) files.set('/'+name,await readFile(join(root,name)));
    }
  }
  await collect(''); if(!files.has('/index.html')) throw Error('missing production index: '+root);
  const hash=createHash('sha256');
  for(const key of [...files.keys()].sort()) hash.update(key).update('\0').update(files.get(key));
  const origin={fixture:null,requests:[],errors:[]};
  const server=createServer((req,res)=>{
    const url=new URL(req.url,'http://localhost'); const p=url.pathname;
    const deny=(reason,status=500)=>{origin.errors.push(reason);res.writeHead(status).end(reason);};
    if(!['GET','HEAD'].includes(req.method)) return deny('unexpected '+req.method+' '+p,405);
    if(p.startsWith('/api/')){
      origin.requests.push(p);
      if(serveIdleConsoleEvents(req,res)) return;
      const data=origin.fixture?.(url);
      if(data===undefined) return deny('unmocked api: '+p);
      res.writeHead(200,{'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'}).end(JSON.stringify(data));return;
    }
    const key=pages.has(p)?'/index.html':p, body=files.get(key);
    if(!body) {if(p!=='/favicon.ico') return deny('unknown local asset '+p,404); res.writeHead(204).end();return;}
    res.writeHead(200,{'Content-Type':mime[extname(key)]||'application/octet-stream',
      'Cache-Control':key.startsWith('/assets/')?'public, max-age=31536000, immutable':'no-store',
      'Content-Security-Policy':"default-src 'self'; connect-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; frame-src 'none'; object-src 'none'"}).end(body);
  });
  await new Promise((ok,no)=>{server.once('error',no);server.listen(0,'127.0.0.1',ok);});
  return Object.assign(origin,{url:'http://127.0.0.1:'+server.address().port,hash:hash.digest('hex'),stop:()=>new Promise(ok=>{server.close(ok);server.closeAllConnections();})});
}
const hosts={}, samples=[], summaries=[], copies={}, errors=[], gates=[];
const fixtureSha256=createHash('sha256').update(await readFile(new URL('./list-fixture.mjs',import.meta.url))).digest('hex');
const report={baseline,fixtureSha256,candidate:process.env.CANDIDATE_SHA||null,profile,viewport,N,host:{os:platform(),arch:arch(),cpu:cpus()[0]?.model,node:process.version},bundleSha256:{},samples,summaries,copies,errors,gates};
let browser;
try {
  for(const [key,dir] of [['baseline',baseDir],['candidate',headDir]]){
    hosts[key]=await serve(dir);report.bundleSha256[key]=hosts[key].hash;
  }
  browser=await chromium.launch();report.chromium=browser.version();
  for(const size of sizes) {
    const read=fixture(size);
    for(const host of Object.values(hosts)) host.fixture=read;
    for(const [view,[path,selector]] of Object.entries(views)){
      for(let round=0;round<N;round++)for(const side of (round%2?['candidate','baseline']:['baseline','candidate'])){
        const host=hosts[side];
        const context=await browser.newContext({viewport,isMobile:profile==='mobile',hasTouch:profile==='mobile',locale:'zh-CN',timezoneId:'Asia/Shanghai',reducedMotion:'reduce',serviceWorkers:'block'});
        try {
          await context.addInitScript(({selector,title})=>{
            let previous;
            const tick=()=>{
              const el=document.querySelector(selector), box=el?.getBoundingClientRect();
              if(el&&box&&el.textContent.includes(title)&&!el.disabled&&Math.min(box.bottom,innerHeight)>Math.max(box.top,0)&&Math.min(box.right,innerWidth)>Math.max(box.left,0)){
                const hit=document.elementFromPoint((Math.max(box.left,0)+Math.min(box.right,innerWidth))/2,(Math.max(box.top,0)+Math.min(box.bottom,innerHeight))/2);
                if(hit&&el.contains(hit)){
                  if(previous===el){window.__firstReady=performance.now();return;}
                  previous=el;requestAnimationFrame(tick);return;
                }
              }
              previous=null;requestAnimationFrame(tick);
            };requestAnimationFrame(tick);
          },{selector,title:marker});
          const page=await context.newPage(), pageErrors=[];
          page.on('pageerror',e=>pageErrors.push(e.message));
          page.on('request',r=>{if(/^https?:/.test(r.url())&&new URL(r.url()).origin!==host.url) pageErrors.push('external request '+new URL(r.url()).origin);});
          for(const cache of ['cold','warm']){
            host.requests.length=0;host.errors.length=0;
            // A second normal navigation (not browser hard reload) retains immutable HTTP assets.
            await page.goto(host.url+path,{waitUntil:'commit'});
            try {await page.waitForFunction(()=>Number.isFinite(window.__firstReady),{},{timeout:10000});}
            catch {throw Error([side,size,view,cache,'first data row not visible/actionable',...(host.errors),...pageErrors,(await page.locator('body').innerText()).slice(0,250)].join(': '));}
            const sample=await page.evaluate(()=>{
              const end=window.__firstReady, entries=performance.getEntriesByType('resource').filter(e=>e.responseEnd>0&&e.responseEnd<=end);
              return {ms:end,assetTransferBytes:entries.filter(e=>new URL(e.name).pathname.startsWith('/assets/')).reduce((n,e)=>n+e.transferSize,0),
                api:entries.filter(e=>new URL(e.name).pathname.startsWith('/api/')).map(e=>new URL(e.name).pathname).sort()};
            });
            if(host.errors.length||pageErrors.length)throw Error([...host.errors,...pageErrors].join('; '));
            samples.push({size,view,round,side,cache,...sample});
            // Record non-data explanatory text as review material, not an all-path reduction score.
            if(size===sizes[0]&&round===0&&cache==='cold') copies[side+'/'+view]=await page.locator('main p:visible').allTextContents().then(xs=>[...new Set(xs.map(s=>s.trim()).filter(Boolean))]);
          }
        } finally {await context.close();}
      }
      for(const cache of ['cold','warm']){
        const get=side=>samples.filter(s=>s.view===view&&s.size===size&&s.cache===cache&&s.side===side);
        const [old,cur]=['baseline','candidate'].map(side=>{const xs=get(side);return {readyMs:stats(xs.map(x=>x.ms)),fetchedAssetBytes:stats(xs.map(x=>x.assetTransferBytes)),apiCount:stats(xs.map(x=>x.api.length))};});
        const change=(cur.readyMs.p95/old.readyMs.p95-1)*100;
        const summary={size,view,cache,old,cur,changePercent:change,investigate:Math.abs(change)>10};
        if(cur.readyMs.p95>=1000) gates.push(size+'/'+view+'/'+cache+' P95 >= 1s');
        summaries.push(summary);
      }
      for(const side of ['baseline','candidate']){
        const b=samples.filter(s=>s.view===view&&s.size===size&&s.side===side);
        const cold=stats(b.filter(s=>s.cache==='cold').map(s=>s.assetTransferBytes)).median;
        const warm=stats(b.filter(s=>s.cache==='warm').map(s=>s.assetTransferBytes)).median;
        if(cold===0||warm>=cold)gates.push([size,view,side,'static cache separation not observed'].join('/'));
      }
      await writeFile(output,JSON.stringify(report,null,2));console.log(profile,size,view,JSON.stringify(summaries.slice(-2)));
    }
  }
} catch(e) {errors.push(String(e));}
finally {await browser?.close();await Promise.all(Object.values(hosts).map(h=>h.stop()));await writeFile(output,JSON.stringify(report,null,2));}
if(errors.length||gates.length){console.error([...errors,...gates].join('\n'));process.exitCode=1;}
