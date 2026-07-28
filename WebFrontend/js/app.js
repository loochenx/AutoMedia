'use strict';

const PAGE_META = {
  dashboard:['首页概览','OVERVIEW'], discovery:['媒体发现','DISCOVERY'], resources:['资源库','RESOURCE LIBRARY'], library:['媒体库','EMBY SNAPSHOT'],
  subscriptions:['我的订阅','SUBSCRIPTIONS'], tasks:['任务中心','UNIFIED JOBS'], drives:['云盘管理','CLOUD DRIVES'],
  servers:['媒体服务器','MEDIA SERVERS'], automations:['自动化管理','AUTOMATION'], notifications:['通知中心','NOTIFICATIONS'],
  logs:['系统日志','SYSTEM LOGS'], settings:['系统设置','SETTINGS']
};
const TASK_STEPS = ['pending_search','searching','awaiting_selection','pending_transfer','transferring','pending_organize','organizing','pending_strm','generating_strm','pending_emby','awaiting_emby','completed'];
const STATUS_LABEL = {in_library:'已入库',not_in_library:'未入库',not_aired:'未播出',importing:'入库中',partial:'部分入库',current_complete:'当前完整',complete:'完整入库',paused:'已暂停',pending_search:'待搜索',searching:'搜索中',awaiting_selection:'待人工选源',pending_transfer:'待转存',transferring:'转存中',pending_organize:'待整理',organizing:'整理中',pending_strm:'待生成 STRM',generating_strm:'生成中',pending_emby:'待 Emby 入库',awaiting_emby:'入库确认中',completed:'已入库',queued:'排队中',running:'执行中',waiting_user:'等待人工',waiting_retry:'等待重试',succeeded:'成功',failed:'失败',cancelled:'已取消',ok:'可用',unchecked:'待检测',bad:'检测失效',locked:'需要访问码',uncertain:'状态不确定',unsupported:'暂不支持检测',permanent_invalid:'永久失效',suspected_invalid:'疑似失效',no_active_source:'无活跃来源',restored:'已恢复',pansou_blocked:'PanSou 未通过',not_restored:'未恢复',access_code_invalid:'访问码错误',credential_invalid:'凭证失效'};
const JOB_STAGE_LABEL = {queued:'等待执行',connect:'连接服务',fetch:'拉取数据',snapshot:'写入快照',missing:'缺集计算',reconcile:'缺集核对',prewarm:'资源预热',search:'资源检索',sync:'同步索引',clear:'清理索引',retry:'批量重试',link_check:'链接检测',pansou_recheck:'PanSou 预检',pan115_recheck:'115 只读复核',completed:'已完成',succeeded:'已完成',failed:'执行失败',cancelled:'已取消'};
const JOB_MODULES = {media:'媒体入库',resources:'资源检索',sync:'同步与索引',system:'系统任务'};
const JOB_SOURCES = {manual:'手动',scheduled:'定时',subscription:'订阅',system:'系统'};

function el(tag, className, text) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (text !== undefined && text !== null) item.textContent = String(text);
  return item;
}
function icon(name) { const item = el('i'); item.dataset.lucide = name; return item; }
function button(text, className='button', handler) { const item=el('button',className,text); item.type='button'; if(handler)item.addEventListener('click',handler); return item; }
function field(label, input) { const wrap=el('label','field'); wrap.append(el('span','',label),input); return wrap; }
function input(type='text', value='', placeholder='') { const item=el('input'); item.type=type; item.value=value ?? ''; item.placeholder=placeholder; return item; }
function select(options, value) { const item=el('select'); options.forEach(([v,t])=>{const option=el('option','',t);option.value=v;option.selected=v===value;item.append(option)}); return item; }
function safeURL(value) { try { const u=new URL(value,location.origin); return ['http:','https:'].includes(u.protocol)?u.href:null; } catch { return null; } }
async function copyText(value) {
  const text=String(value||'');
  if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(text);return true}
  const area=el('textarea');area.value=text;area.setAttribute('readonly','');area.className='clipboard-fallback';document.body.append(area);area.select();area.setSelectionRange(0,text.length);
  try{return document.execCommand('copy')}finally{area.remove()}
}
function formatTime(value) { if(!value)return '—'; const date=new Date(value); return Number.isNaN(date.valueOf())?'—':date.toLocaleString('zh-CN',{hour12:false}); }
function statusPill(status) { const tone=['completed','complete','current_complete','in_library','succeeded','ok','restored'].includes(status)?'ok':['failed','bad','permanent_invalid'].includes(status)?'error':['queued','running','waiting_user','waiting_retry','locked','uncertain','suspected_invalid'].includes(status)||status?.includes('ing')||status?.includes('pending')||status==='importing'?'warn':''; return el('span',`status-pill ${tone}`,STATUS_LABEL[status]||status||'未知'); }
function poster(path, title) { const box=el('div','poster'); const placeholder=()=>{const ph=el('div','poster-placeholder');ph.append(icon('image'));return ph}; const url=path?.startsWith('/') && !path.startsWith('/api/')?`https://image.tmdb.org/t/p/w500${path}`:path; const safe=safeURL(url); if(safe){const img=el('img');img.src=safe;img.alt=title||'海报';img.loading='lazy';img.addEventListener('error',()=>img.replaceWith(placeholder()),{once:true});box.append(img)}else{box.append(placeholder())} return box; }
function emptyState(message) { const box=el('div','empty');box.append(icon('inbox'),el('span','',message));return box; }
function pageHead(title, description, actions=[]) { const wrap=el('div','page-head');const copy=el('div');copy.append(el('h2','',title),el('p','',description));const tools=el('div','toolbar');actions.forEach(a=>tools.append(a));wrap.append(copy,tools);return wrap; }
function panel(title) { const box=el('section','panel'); const head=el('div','panel-header');head.append(el('h3','',title));box.append(head);return box; }
function stat(label,value,note) { const box=el('article','stat-card');box.append(el('span','',label),el('strong','',value),el('small','',note));return box; }
function refreshIcons(){ if(window.lucide) window.lucide.createIcons(); }
function durationText(start,end){if(!start)return '—';const from=new Date(start);const to=end?new Date(end):new Date();if(Number.isNaN(from.valueOf())||Number.isNaN(to.valueOf()))return '—';const seconds=Math.max(0,Math.floor((to-from)/1000));if(seconds<60)return `${seconds} 秒`;if(seconds<3600)return `${Math.floor(seconds/60)} 分 ${seconds%60} 秒`;return `${Math.floor(seconds/3600)} 小时 ${Math.floor(seconds%3600/60)} 分`}
function jobStageText(stage){return JOB_STAGE_LABEL[stage]||STATUS_LABEL[stage]||stage||'等待执行'}
function jobProgress(job){const wrap=el('div','job-progress');const progress=job.progress||{};if(progress.type==='steps'){const steps=el('div','stepper');const current=Number(progress.current||0);for(let index=0;index<Number(progress.total||11);index++){steps.append(el('span',index<current?'done':index===current?'current':''))}wrap.append(steps)}else if(progress.type==='indeterminate'){const track=el('div','progress-track indeterminate');track.append(el('span'));wrap.append(track,el('small','muted',`${progress.current||0} ${progress.unit||'项'}已处理`))}else if(progress.type==='count'){const track=el('div','progress-track');const fill=el('span');fill.style.width=`${Math.max(0,Math.min(100,Number(progress.percent||0)))}%`;track.append(fill);wrap.append(track,el('small','muted',`${progress.current||0}/${progress.total||0} ${progress.unit||'项'}`))}return wrap}
function jobCard(job,open){const card=el('article','task-card job-card');const top=el('div','task-top');const copy=el('div');copy.append(el('h3','',job.title),el('p','',`${JOB_SOURCES[job.source]||job.source||'系统'}触发 · ${jobStageText(job.stage)} · 更新于 ${formatTime(job.updatedAt)}`));top.append(copy,statusPill(job.state));card.append(top,jobProgress(job));const meta=el('div','job-meta');meta.append(el('span','muted',`开始 ${formatTime(job.startedAt)}`),el('span','muted',`耗时 ${durationText(job.startedAt,job.completedAt)}`));if(job.nextRunAt)meta.append(el('span','muted',`下次重试 ${formatTime(job.nextRunAt)}`));card.append(meta);if(job.error?.message)card.append(el('div','failure',job.error.message));card.addEventListener('click',open);return card}

const JOB_TRACK_STORAGE='mediaVaultTrackedJobs';
const JOB_TRACK_COLLAPSED='mediaVaultJobTrackerCollapsed';
const JOB_TRACK_TTL=24*60*60*1000;
const JOB_TRACK_PREFIXES=['job:','media:','resource:','telegram:'];
const JOB_FLOAT_ORDER={waiting_user:0,failed:1,running:2,queued:3,waiting_retry:4,succeeded:5,cancelled:6};

const JobTracker={
  element:document.getElementById('job-float'),entries:[],items:new Map(),timer:null,tickPromise:null,pollPromise:null,expiryTimers:new Map(),initialized:false,authenticated:false,collapsed:false,
  init(){
    if(this.initialized)return;
    this.initialized=true;
    const now=Date.now();
    try{
      const stored=JSON.parse(localStorage.getItem(JOB_TRACK_STORAGE)||'[]');
      this.entries=(Array.isArray(stored)?stored:[]).filter(item=>item&&JOB_TRACK_PREFIXES.some(prefix=>String(item.id).startsWith(prefix))&&now-Number(item.createdAt||0)<JOB_TRACK_TTL).slice(-20);
      this.collapsed=localStorage.getItem(JOB_TRACK_COLLAPSED)==='true'
    }catch{this.entries=[]}
    document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')this.resume();else this.pause()});
    this.render()
  },
  save(){
    try{localStorage.setItem(JOB_TRACK_STORAGE,JSON.stringify(this.entries.slice(-20)));localStorage.setItem(JOB_TRACK_COLLAPSED,String(this.collapsed))}catch{}
  },
  pruneExpired(){
    const cutoff=Date.now()-JOB_TRACK_TTL;
    const expired=this.entries.filter(item=>Number(item.createdAt||0)<cutoff).map(item=>item.id);
    if(!expired.length)return false;
    this.entries=this.entries.filter(item=>!expired.includes(item.id));
    expired.forEach(id=>{this.items.delete(id);const timer=this.expiryTimers.get(id);if(timer)clearTimeout(timer);this.expiryTimers.delete(id)});
    this.save();return true
  },
  capture(result){if(result?.jobId)this.register(result.jobId);return result},
  register(rawId){
    this.pruneExpired();
    let id=String(rawId||'').trim();
    if(id&&!JOB_TRACK_PREFIXES.some(prefix=>id.startsWith(prefix)))id=`job:${id}`;
    if(!JOB_TRACK_PREFIXES.some(prefix=>id.startsWith(prefix)))return;
    const existing=this.entries.find(item=>item.id===id);
    if(existing){existing.terminalAt=null;existing.createdAt=Date.now()}
    else this.entries.push({id,createdAt:Date.now(),terminalAt:null});
    const expiry=this.expiryTimers.get(id);if(expiry)clearTimeout(expiry);
    this.expiryTimers.delete(id);
    this.entries=this.entries.slice(-20);
    this.save();this.render();this.highlight();this.resume()
  },
  dismiss(id){
    this.entries=this.entries.filter(item=>item.id!==id);
    this.items.delete(id);
    const timer=this.expiryTimers.get(id);if(timer)clearTimeout(timer);
    this.expiryTimers.delete(id);
    this.save();this.render();this.syncTimer()
  },
  setCollapsed(value){this.collapsed=Boolean(value);this.save();this.render()},
  highlight(){this.element.classList.remove('attention');requestAnimationFrame(()=>this.element.classList.add('attention'));setTimeout(()=>this.element.classList.remove('attention'),900)},
  resume(){this.authenticated=true;this.render();this.syncTimer();this.tick()},
  pause(hide=false){this.authenticated=!hide&&this.authenticated;if(this.timer){clearInterval(this.timer);this.timer=null}if(hide)this.element.classList.add('hidden')},
  syncTimer(){
    if(this.timer){clearInterval(this.timer);this.timer=null}
    if(this.authenticated&&(this.entries.length||App.page==='tasks')&&document.visibilityState==='visible')this.timer=setInterval(()=>this.tick(),3000)
  },
  async tick(){
    if(!this.authenticated||document.visibilityState!=='visible')return;
    if(this.tickPromise)return this.tickPromise;
    this.tickPromise=(async()=>{
      let covered=[];
      if(App.page==='tasks'&&App.jobRefresh)covered=await App.jobRefresh()||[];
      await this.poll(new Set(covered.map(item=>item.id)))
    })().finally(()=>{this.tickPromise=null});
    return this.tickPromise
  },
  consume(items){
    const tracked=new Set(this.entries.map(entry=>entry.id));
    (items||[]).forEach(item=>{if(tracked.has(item.id))this.items.set(item.id,item)});
    this.scheduleTerminalRemoval();this.render()
  },
  async poll(excludedIds=new Set()){
    if(this.pruneExpired()){this.render();this.syncTimer()}
    if(!this.authenticated||!this.entries.length||document.visibilityState!=='visible')return;
    if(this.pollPromise)return this.pollPromise;
    const pending=this.entries.filter(item=>!excludedIds.has(item.id));
    if(!pending.length)return;
    const query=pending.map(item=>`ids=${encodeURIComponent(item.id)}`).join('&');
    this.pollPromise=API.get(`/api/v1/jobs/track?${query}`).then(data=>{
      (data.items||[]).forEach(item=>this.items.set(item.id,item));
      (data.missingIds||[]).forEach(id=>this.dismiss(id));
      this.scheduleTerminalRemoval();
      this.render()
    }).catch(error=>{if(!String(error.message).includes('401'))console.warn('任务浮窗刷新失败')}).finally(()=>{this.pollPromise=null});
    return this.pollPromise
  },
  scheduleTerminalRemoval(){
    const now=Date.now();
    for(const entry of [...this.entries]){
      const item=this.items.get(entry.id);
      if(!item||!['succeeded','cancelled'].includes(item.state)){
        entry.terminalAt=null;
        const old=this.expiryTimers.get(entry.id);if(old)clearTimeout(old);
        this.expiryTimers.delete(entry.id);
        continue
      }
      if(!entry.terminalAt)entry.terminalAt=now;
      const delay=item.state==='succeeded'?8000:5000;
      const remaining=delay-(now-entry.terminalAt);
      if(remaining<=0){this.dismiss(entry.id);continue}
      if(!this.expiryTimers.has(entry.id)){
        this.expiryTimers.set(entry.id,setTimeout(()=>this.dismiss(entry.id),remaining))
      }
    }
    this.save()
  },
  sortedItems(){
    return this.entries.map(entry=>this.items.get(entry.id)||{id:entry.id,title:'正在载入任务…',state:'queued',stage:'读取状态',progress:{type:'indeterminate',current:0,unit:'项'}}).sort((a,b)=>(JOB_FLOAT_ORDER[a.state]??99)-(JOB_FLOAT_ORDER[b.state]??99)||new Date(b.updatedAt||0)-new Date(a.updatedAt||0))
  },
  open(item){
    if(item.id.startsWith('media:')&&item.state==='waiting_user')App.openTask(item.domainTaskId||item.id.slice(6));
    else App.openJob(item.id)
  },
  async retry(item){
    const result=await API.post(`/api/v1/jobs/${encodeURIComponent(item.id)}/retry`);
    this.register(item.id);this.items.set(item.id,result);App.toast('作业已重新排队');await this.poll()
  },
  async cancel(item){
    const message=item.state==='running'?'将在下一个安全检查点停止，不会中断正在执行的写入操作。继续吗？':'确认取消这个作业？';
    if(!confirm(message))return;
    const result=await API.post(`/api/v1/jobs/${encodeURIComponent(item.id)}/cancel`);
    this.register(item.id);this.items.set(item.id,result);App.toast(item.state==='running'?'已提交安全取消请求':'作业已取消');await this.poll()
  },
  render(){
    if(!this.element)return;
    if(!this.authenticated||!this.entries.length){this.element.classList.add('hidden');return}
    const items=this.sortedItems();
    const active=items.filter(item=>['queued','running','waiting_retry'].includes(item.state)).length;
    const attention=items.filter(item=>['waiting_user','failed'].includes(item.state)).length;
    this.element.classList.remove('hidden');
    if(this.collapsed){
      const capsule=button('','job-float-collapsed',()=>this.setCollapsed(false));
      capsule.append(icon('activity'),el('strong','',`${active} 个执行中`),el('span','',attention?`${attention} 个待处理`:'查看进度'));
      this.element.replaceChildren(capsule);refreshIcons();return
    }
    const panelBox=el('section','job-float-panel');
    const header=el('header','job-float-header');const copy=el('div','job-float-header-copy');copy.append(el('strong','','主动任务'),el('span','',`${active} 个执行中${attention?` · ${attention} 个待处理`:''}`));
    const collapse=button('','icon-button',()=>this.setCollapsed(true));collapse.title='收起任务进度';collapse.append(icon('chevron-down'));header.append(copy,collapse);panelBox.append(header);
    const list=el('div','job-float-list');
    items.slice(0,3).forEach(item=>{
      const row=el('article','job-float-item');const head=el('div','job-float-item-head');
      const main=button('','job-float-main',()=>this.open(item));main.append(el('strong','',item.title),el('p','',`${jobStageText(item.stage)} · ${STATUS_LABEL[item.state]||item.state}`),jobProgress(item));head.append(main,statusPill(item.state));
      if(['waiting_user','failed','succeeded','cancelled'].includes(item.state)){const close=button('','job-float-dismiss',()=>this.dismiss(item.id));close.title='从浮窗移除';close.append(icon('x'));head.append(close)}
      row.append(head);
      const actions=el('div','job-float-item-actions');
      if(item.state==='waiting_user'&&item.id.startsWith('media:'))actions.append(button('处理人工选源','button primary',()=>this.open(item)));
      if(item.canRetry)actions.append(button('重试','button primary',()=>this.retry(item)));
      if(item.canCancel)actions.append(button(item.state==='running'?'安全取消':'取消','button ghost danger',()=>this.cancel(item)));
      if(actions.childElementCount)row.append(actions);
      list.append(row)
    });
    panelBox.append(list);
    const footer=el('footer','job-float-footer');footer.append(el('span','',items.length>3?`另有 ${items.length-3} 个任务`:'仅显示本设备主动任务'),button('查看全部','button ghost',()=>{const first=items[0];if(first?.module)localStorage.setItem('mediaVaultJobModule',first.module);App.render('tasks')}));
    panelBox.append(footer);this.element.replaceChildren(panelBox);refreshIcons()
  }
};

const App = {
  page:'dashboard', qrTimer:null, jobTimer:null, jobRefresh:null, accessRevealTimers:[],
  content:document.getElementById('page-content'),
  showLogin(){ document.getElementById('login-screen').classList.remove('hidden');document.getElementById('app-shell').classList.add('hidden');JobTracker.pause(true) },
  showShell(){ document.getElementById('login-screen').classList.add('hidden');document.getElementById('app-shell').classList.remove('hidden');JobTracker.resume() },
  toast(message,error=false){const region=document.getElementById('toast-region');const item=el('div',`toast ${error?'error':''}`,message);region.append(item);setTimeout(()=>item.remove(),4200)},
  loading(){this.content.replaceChildren(el('div','loader'));this.content.firstChild.append(el('div','spinner'));},
  async refreshJobBadge(summary=null){summary=summary||await API.get('/api/v1/jobs/summary');let badge=document.querySelector('.nav-item[data-page="tasks"] .nav-badge');if(summary.attentionCount){if(!badge){badge=el('span','nav-badge');document.querySelector('.nav-item[data-page="tasks"]').append(badge)}badge.textContent=String(summary.attentionCount)}else if(badge)badge.remove();return summary},
  async render(page=this.page){if(page!=='tasks')this.jobRefresh=null;this.page=page;JobTracker.syncTimer();const meta=PAGE_META[page]||PAGE_META.dashboard;document.getElementById('page-title').textContent=meta[0];document.getElementById('page-eyebrow').textContent=meta[1];document.querySelectorAll('.nav-item').forEach(item=>item.classList.toggle('active',item.dataset.page===page));this.loading();try{await this[`render_${page}`]();this.refreshJobBadge().catch(()=>{})}catch(error){this.content.replaceChildren(emptyState(error.message));this.toast(error.message,true)}JobTracker.syncTimer();refreshIcons()},

  async render_dashboard(){
    const data=await API.get('/api/v1/dashboard');
    const stats=el('div','stats-grid');
    stats.append(
      stat('订阅项目',data.stats.subscriptions,'持续追踪 TMDB 已播出内容'),
      stat('统一资源',data.resources?.resourceCount||0,`PanSou ${data.resources?.origins?.pansou||0} · TG ${data.resources?.origins?.telegram||0}`),
      stat('进行中任务',data.stats.activeTasks,'可恢复状态机处理'),
      stat('失败任务',data.stats.failedTasks,'等待人工检查或重试')
    );
    const connections=panel('连接状态');
    const grid=el('div','connection-grid');
    const emby=connectionCard('Emby',data.connections.emby.configured?'已配置':'未配置',data.connections.emby.lastSyncAt?`上次同步 ${formatTime(data.connections.emby.lastSyncAt)}`:'尚无快照',Boolean(data.connections.emby.lastSyncAt));
    const ps=data.connections.pansou;
    const pansou=connectionCard('PanSou',!ps.configured?'未配置':ps.healthy?'健康':'待检查/异常',ps.lastCheckedAt?`频道 ${ps.channelCount||0} · 插件 ${ps.pluginCount||0} · ${formatTime(ps.lastCheckedAt)}`:(ps.errorCode||'后台资源预热'),Boolean(ps.healthy),!ps.healthy&&ps.configured);
    const tg=data.connections.telegram||{};
    const telegram=connectionCard('Telegram 资源',!tg.configured?'未配置':tg.status==='completed'?'已登录':tg.status==='needs_2fa'?'需要两步验证':'未登录',`${tg.channelCount||0} 个频道 · ${tg.resourceCount||0} 条资源 · ${formatTime(tg.lastSyncedAt)}`,tg.status==='completed',tg.status==='needs_2fa'||Boolean(tg.floodWaitUntil));
    const drive=data.connections.pan115[0];
    const driveText=drive?.circuitState==='open'?'风控熔断':drive?.credentialConfigured?'凭证已配置':'未配置';
    const driveNote=drive?`队列 ${drive.queueDepth} · 最近请求 ${formatTime(drive.lastRequestAt)}`:'请添加 115 云盘';
    grid.append(emby,pansou,telegram,connectionCard('115 网盘',driveText,driveNote,Boolean(drive?.credentialConfigured&&drive?.circuitState!=='open'),drive?.circuitState==='open'));
    connections.append(grid);
    const quick=panel('手动操作');
    const quickbar=el('div','toolbar');
    quickbar.append(button('同步 Emby','button primary',async()=>this.run(()=>API.post('/api/v1/library/sync'),'Emby 同步已进入任务中心')),button('核对全部订阅','button',async()=>this.run(()=>API.post('/api/v1/automations/subscription.reconcile/run'),'缺集核对已进入任务中心')),button('搜索媒体','button',()=>this.render('discovery')));
    quick.append(quickbar);
    const recent=panel('最近任务');
    const combined=[...(data.recentFailed||[]),...(data.recentImported||[])].slice(0,8);
    recent.append(combined.length?taskRows(combined,t=>this.openTask(t.id)):emptyState('还没有任务记录'));
    const layout=el('div','layout-two');const left=el('div');left.append(connections,recent);layout.append(left,quick);
    this.content.replaceChildren(stats,layout)
  },

  async render_discovery(){const query=input('search','','搜索电影、剧集、动漫或综艺');query.className='search-input';const type=select([['tv','剧集'],['movie','电影']],'tv');const search=button('搜索','button primary');const results=el('div','poster-grid');const perform=async()=>{const q=query.value.trim();if(!q)return;results.replaceChildren(el('div','loader','正在查询 TMDB…'));const data=await API.get(`/api/v1/discovery/search?query=${encodeURIComponent(q)}&mediaType=${encodeURIComponent(type.value)}`);results.replaceChildren();data.forEach(item=>results.append(discoveryCard(item)));if(!data.length)results.append(emptyState('没有找到匹配媒体'));refreshIcons()};search.addEventListener('click',perform);query.addEventListener('keydown',e=>{if(e.key==='Enter')perform()});this.content.replaceChildren(pageHead('发现媒体','只在这里查询 TMDB；盘搜候选会进入任务详情。',[query,type,search]),results)},

  async render_resources(){
    const selected=new Set();
    const known=new Map();
    let nextCursor=null;
    const query=input('search','','搜索标题、原始标题或 115 分享链接');query.className='search-input';
    const cloud=select([['','全部网盘'],['115','115 网盘']],'');
    const provider=select([['','全部来源'],['pansou','PanSou'],['telegram','Telegram']],'');
    const linkState=select([['','全部链接状态'],['ok','可用'],['unchecked','待检测'],['bad','检测失效'],['locked','需要访问码'],['uncertain','状态不确定'],['unsupported','暂不支持检测'],['suspected_invalid','疑似失效'],['permanent_invalid','永久失效'],['no_active_source','无活跃来源']],'');
    const access=select([['','全部访问码'],['configured','已配置访问码'],['missing','未配置访问码']],'');
    const sourceState=select([['','全部来源状态'],['active','正常来源'],['disabled','停用来源'],['stale','过期来源']],'');
    const sort=select([['last_seen','最近发现'],['first_seen','首次发现'],['title','标题排序']],'last_seen');
    const statsGrid=el('div','stats-grid resource-stats');
    const list=el('div','resource-list');
    const selectionBar=el('div','resource-selection hidden');
    const loadMore=button('加载更多','button ghost');
    const refreshSelection=()=>{
      const count=selected.size;
      selectionBar.classList.toggle('hidden',!count);
      selectionBar.replaceChildren();
      if(!count)return;
      const permanent=[...selected].filter(id=>known.get(id)?.permanentState);
      selectionBar.append(
        el('span','',`已选择 ${count} 个资源`),
        button('检测链接','button primary',async()=>{
          if(count>50){this.toast('普通检测单次最多选择 50 个资源',true);return}
          await this.run(()=>API.post('/api/v1/resources/check',{resourceIds:[...selected],force:false}),'链接检测已进入任务中心')
        }),
        button(`重新检测永久失效${permanent.length?` (${permanent.length})`:''}`,'button',async()=>{
          if(!permanent.length){this.toast('请选择永久失效资源',true);return}
          if(permanent.length>20){this.toast('永久失效复核单次最多选择 20 个资源',true);return}
          if(!confirm(`将先通过 PanSou 预检 ${permanent.length} 个资源；预检通过后会经保守队列执行 115 只读验证，不会转存文件。继续吗？`))return;
          await this.run(()=>API.post('/api/v1/resources/recheck-permanent',{resourceIds:permanent}),'永久失效复核已进入任务中心')
        }),
        button('清除选择','button ghost',()=>{selected.clear();document.querySelectorAll('.resource-select').forEach(item=>{item.checked=false});refreshSelection()})
      )
    };
    const resourceRow=item=>{
      known.set(item.id,item);
      const row=el('article','resource-row');
      const check=input('checkbox');check.className='resource-select';check.checked=selected.has(item.id);check.setAttribute('aria-label',`选择资源 ${item.title}`);check.addEventListener('click',event=>event.stopPropagation());check.addEventListener('change',()=>{if(check.checked)selected.add(item.id);else selected.delete(item.id);refreshSelection()});
      const main=el('div','resource-main');main.append(el('strong','',item.title),el('span','muted',item.workTitle||item.shareURL));
      const providers=el('div','resource-providers');(item.providers||[]).forEach(value=>providers.append(el('span','source-chip',value==='pansou'?'PanSou':value==='telegram'?'Telegram':value)));if(!providers.children.length)providers.append(el('span','muted','来源未知'));
      const accessState=el('span','muted',item.accessCodeConfigured?'访问码已配置':'无访问码');
      const seen=el('span','muted',formatTime(item.lastSeenAt));
      row.append(check,main,statusPill(item.linkState),providers,accessState,seen);
      row.addEventListener('click',()=>this.openResource(item.id));
      return row
    };
    const params=()=>{const values={query:query.value.trim(),cloudType:cloud.value,provider:provider.value,linkState:linkState.value,accessCode:access.value,sourceState:sourceState.value,sort:sort.value,limit:'50'};return new URLSearchParams(Object.entries(values).filter(([,value])=>value))};
    const load=async(append=false)=>{
      if(!append){nextCursor=null;known.clear();list.replaceChildren(el('div','loader','正在读取本地资源库…'))}
      const search=params();if(append&&nextCursor)search.set('cursor',nextCursor);
      const data=await API.get(`/api/v1/resources?${search}`);
      if(!append)list.replaceChildren();
      data.items.forEach(item=>list.append(resourceRow(item)));
      nextCursor=data.nextCursor;
      loadMore.classList.toggle('hidden',!nextCursor);
      if(!list.children.length)list.append(emptyState('没有符合条件的资源'));
      refreshSelection();refreshIcons()
    };
    const stats=await API.get('/api/v1/resources/stats');
    statsGrid.append(
      stat('资源总数',stats.resourceCount||0,'去重后的分享主体'),
      stat('当前可用',stats.availableCount||0,'存在有效活跃来源'),
      stat('待检测',stats.uncheckedCount||0,'尚无有效检测缓存'),
      stat('疑似失效',stats.suspectedCount||0,'保留重新检测能力'),
      stat('永久失效',stats.permanentInvalidCount||0,'可执行两段式复核'),
      stat('已恢复',stats.restoredCount||0,'115 复核确认恢复'),
      stat('来源记录',Object.values(stats.origins||{}).reduce((sum,value)=>sum+Number(value||0),0),`PanSou ${stats.origins?.pansou||0} · TG ${stats.origins?.telegram||0}`)
    );
    const filters=el('div','resource-filters');filters.append(query,cloud,provider,linkState,access,sourceState,sort,button('应用筛选','button primary',()=>load(false)));
    query.addEventListener('keydown',event=>{if(event.key==='Enter')load(false)});
    [cloud,provider,linkState,access,sourceState,sort].forEach(control=>control.addEventListener('change',()=>load(false)));
    loadMore.addEventListener('click',()=>load(true));
    this.content.replaceChildren(
      pageHead('统一资源库','查看数据库中的 115 分享及 PanSou、Telegram 来源；页面浏览不会触发外部请求。'),
      statsGrid,filters,selectionBar,
      el('div','resource-table-head','资源 · 状态 · 来源 · 访问码 · 最近发现'),
      list,loadMore
    );
    await load(false)
  },

  async render_library(){const data=await API.get('/api/v1/library');const grid=el('div','poster-grid');data.items.forEach(item=>{const card=el('article','media-card');card.append(poster(item.posterURL,item.title));const body=el('div','media-body');body.append(el('h3','',item.title),el('p','',`${item.libraryName||'Emby'} · ${item.productionYear||'年份未知'}`));const meta=el('div','media-meta');const type=item.kind==='tv'?(item.subscriptionTracked?`${item.presentEpisodeCount} 已入库 · ${item.missingEpisodeCount} 缺集`:`${item.presentEpisodeCount} 集 · 未订阅`):'电影';meta.append(statusPill(item.status),el('span','muted',type));body.append(meta);card.append(body);card.addEventListener('click',()=>this.openLibrary(item.id));grid.append(card)});this.content.replaceChildren(pageHead('Emby 媒体快照',`${data.total} 个项目 · 上次同步 ${formatTime(data.syncedAt)}`,[button('同步媒体库','button primary',async()=>this.run(()=>API.post('/api/v1/library/sync'),'同步作业已创建'))]),data.items.length?grid:emptyState('Emby 快照为空，请先同步媒体库'))},

  async render_subscriptions(){const data=await API.get('/api/v1/subscriptions');const list=el('div','task-list');data.forEach(item=>{const card=el('article','task-card subscription-card');const top=el('div','task-top');const copy=el('div');const preference=[item.resolution,item.quality].filter(Boolean).join(' · ')||'未设置质量偏好';copy.append(el('h3','',item.title),el('p','',`${item.kind==='movie'?'电影':`第 ${item.season||'全部'} 季`} · ${item.activeTaskCount} 个进行中任务 · ${preference}`));const actions=el('div','actions');const detail=el('div','subscription-detail hidden');const toggle=button(item.kind==='tv'?'查看分集':'查看任务','button ghost',async()=>{if(!detail.classList.contains('hidden')){detail.classList.add('hidden');toggle.textContent=item.kind==='tv'?'查看分集':'查看任务';return}toggle.textContent='收起';detail.replaceChildren(el('p','muted','正在加载状态…'));detail.classList.remove('hidden');try{const data=await API.get(`/api/v1/subscriptions/${item.id}`);detail.replaceChildren(subscriptionProgress(data))}catch(error){detail.replaceChildren(emptyState(error.message))}});actions.append(statusPill(item.enabled?item.status:'paused'),toggle,button('偏好设置','button ghost',()=>this.openSubscription(item)),button(item.enabled?'暂停追更':'恢复追更','button ghost',async()=>this.run(()=>API.put(`/api/v1/subscriptions/${item.id}`,{enabled:!item.enabled}),item.enabled?'订阅已暂停':'订阅已恢复')),button('立即核对','button ghost',async()=>this.run(()=>API.post(`/api/v1/subscriptions/${item.id}/reconcile`),'缺集核对已进入任务中心')),button('删除','button ghost danger',async()=>{if(confirm(`确认删除订阅「${item.title}」？`))await this.run(()=>API.delete(`/api/v1/subscriptions/${item.id}`),'订阅已删除')}));top.append(copy,actions);card.append(top,detail);list.append(card)});this.content.replaceChildren(pageHead('我的订阅','以剧集为单位管理追更、缺集与分集任务；暂停只停止新的资源搜索。',[button('发现新媒体','button primary',()=>this.render('discovery'))]),data.length?list:emptyState('还没有订阅，从媒体发现开始添加'))},

  async render_tasks(){
    const selectedModule=['media','resources','sync','system'].includes(localStorage.getItem('mediaVaultJobModule'))?localStorage.getItem('mediaVaultJobModule'):'media';
    const stateFilter=select([['','全部状态'],['queued','排队中'],['running','执行中'],['waiting_user','等待人工'],['waiting_retry','等待重试'],['failed','失败'],['succeeded','成功'],['cancelled','已取消']],'');
    const tabs=el('div','job-tabs');
    const list=el('div','task-list');
    let activeModule=selectedModule;
    const updateSummary=async()=>{
      const summary=await API.get('/api/v1/jobs/summary');
      tabs.replaceChildren();
      Object.entries(JOB_MODULES).forEach(([module,label])=>{
        const counts=summary.modules[module]||{};
        const attention=(counts.waitingUser||0)+(counts.failed||0);
        const running=(counts.queued||0)+(counts.running||0)+(counts.waitingRetry||0);
        const tab=button(label,'job-tab');
        if(module===activeModule)tab.classList.add('active');
        tab.append(el('span','job-tab-count',`${running} 进行 · ${attention} 待处理`));
        tab.addEventListener('click',async()=>{activeModule=module;localStorage.setItem('mediaVaultJobModule',module);await load()});
        tabs.append(tab)
      });
      await this.refreshJobBadge(summary);
    };
    const load=async()=>{
      const state=stateFilter.value?`&state=${encodeURIComponent(stateFilter.value)}`:'';
      const [data]=await Promise.all([API.get(`/api/v1/jobs?module=${encodeURIComponent(activeModule)}${state}&limit=200`),updateSummary()]);
      list.replaceChildren();
      data.items.forEach(job=>list.append(jobCard(job,()=>this.openJob(job.id))));
      if(!data.items.length)list.append(emptyState(`${JOB_MODULES[activeModule]}暂无符合条件的作业`));
      JobTracker.consume(data.items);refreshIcons();return data.items
    };
    stateFilter.addEventListener('change',load);
    this.content.replaceChildren(pageHead('统一任务中心','查看关键异步作业的执行阶段、进度与失败原因；媒体分集进度仍可从订阅中心进入。',[stateFilter]),tabs,list);
    this.jobRefresh=load;
    await load();
    JobTracker.syncTimer()
  },

  async render_drives(){const [drives,risk]=await Promise.all([API.get('/api/v1/drives'),API.get('/api/v1/drives/115/risk-status')]);const list=panel('已连接云盘');const rows=el('div','list');drives.forEach(d=>{const state=risk.find(s=>s.driveId===d.id);const row=el('div','list-row');const copy=el('div');copy.append(el('h4','',d.name),el('p','',`${d.kind==='pan115'?'115 网盘':'OpenList'} · ${d.cookieConfigured||d.tokenConfigured?'凭证已配置':'凭证未配置'}${state?.circuitState==='open'?' · 风控熔断':''}`));const actions=el('div','actions');actions.append(button('测试','button ghost',async()=>this.run(()=>API.post(`/api/v1/drives/${d.id}/test`),'连接测试完成')),button('删除','button ghost danger',async()=>{if(confirm(`确认删除「${d.name}」？`))await this.run(()=>API.delete(`/api/v1/drives/${d.id}`),'云盘已删除')}));row.append(copy,actions);rows.append(row)});list.append(drives.length?rows:emptyState('尚未添加云盘'));const form=driveForm();const layout=el('div','layout-two');layout.append(list,form);this.content.replaceChildren(pageHead('云盘管理','所有 115 请求统一串行调度，播放请求拥有最高优先级。'),layout)},

  async render_servers(){const servers=await API.get('/api/v1/servers');const list=panel('媒体服务器');const rows=el('div','list');servers.forEach(s=>{const row=el('div','list-row');const copy=el('div');copy.append(el('h4','',s.name),el('p','',`${s.url} · ${s.apiKeyConfigured?'API Key 已配置':'未配置 API Key'}`));const actions=el('div','actions');actions.append(button('分类映射','button ghost',()=>this.openServerMappings(s)),button('删除','button ghost danger',async()=>{if(confirm(`确认删除「${s.name}」？`))await this.run(()=>API.delete(`/api/v1/servers/${s.id}`),'服务器已删除')}));row.append(copy,actions);rows.append(row)});list.append(servers.length?rows:emptyState('尚未配置 Emby'));const form=serverForm();const layout=el('div','layout-two');layout.append(list,form);this.content.replaceChildren(pageHead('媒体服务器','媒体库页面只读取定时写入的 Emby 快照。'),layout)},

  async render_automations(){
    const [data,channels,tgStats]=await Promise.all([API.get('/api/v1/automations'),API.get('/api/v1/telegram/channels'),API.get('/api/v1/telegram/stats')]);
    const list=el('div','task-list');
    data.forEach(item=>{const card=el('article','task-card');const title=item.id==='emby.sync'?'Emby 快照同步':'订阅缺集核对';const top=el('div','task-top');const copy=el('div');copy.append(el('h3','',title),el('p','',`上次运行 ${formatTime(item.lastRunAt)} · 下次 ${formatTime(item.nextRunAt)}`));top.append(copy,statusPill(item.enabled?'completed':'disabled'));const cron=input('text',item.cron);const enabled=input('checkbox');enabled.checked=Boolean(item.enabled);const controls=el('div','toolbar');controls.append(field('Cron',cron),field('启用',enabled),button('保存','button',async()=>this.run(()=>API.put(`/api/v1/automations/${item.id}`,{enabled:enabled.checked,cron:cron.value}),'计划已保存')),button('立即运行','button primary',async()=>this.run(()=>API.post(`/api/v1/automations/${item.id}/run`),'自动化作业已进入任务中心')));card.append(top,controls);list.append(card)});
    list.append(telegramChannelManager(channels,tgStats));
    this.content.replaceChildren(pageHead('自动化管理','资源预热和 Telegram 索引只写入本地资源库，不会触发 115 请求。'),list)
  },

  async render_notifications(){const data=await API.get('/api/v1/notify_channels');const list=panel('通知通道');const rows=el('div','list');data.forEach(item=>{const row=el('div','list-row');const copy=el('div');copy.append(el('h4','',item.name),el('p','',`${item.kind} · ${item.enabled?'已启用':'已停用'}`));row.append(copy,button('删除','button ghost danger',async()=>this.run(()=>API.delete(`/api/v1/notify_channels/${item.id}`),'通知通道已删除')));rows.append(row)});list.append(data.length?rows:emptyState('未配置通知通道；可在系统设置中配置 Telegram'));this.content.replaceChildren(pageHead('通知中心','入库确认成功后发送通知。'),list)},

  async render_logs(){const data=await API.get('/api/v1/logs');const wrap=el('div','table-wrap panel');const table=el('table','data-table');const head=el('thead');const hr=el('tr');['时间','级别','分类','消息'].forEach(t=>hr.append(el('th','',t)));head.append(hr);const body=el('tbody');data.slice().reverse().forEach(item=>{const row=el('tr');row.append(el('td','code',formatTime(item.timestamp)),el('td','',item.level),el('td','code',item.category),el('td','log-message',item.message));body.append(row)});table.append(head,body);wrap.append(table);this.content.replaceChildren(pageHead('系统日志','授权头、Cookie、Token 和 API Key 会在写入前脱敏。'),data.length?wrap:emptyState('暂无日志'))},

  async render_settings(){
    const [data,tgAccount]=await Promise.all([API.get('/api/v1/settings'),API.get('/api/v1/telegram/account')]);
    const form=panel('运行设置');const grid=el('form','form-grid');
    const redirect=input('url',data.redirectBaseURL);const pansou=input('url',data.pansouAPIAddress||'');const pansouToken=input('password','',data.pansouTokenConfigured?'留空保留当前 Token':'可选 Bearer Token');const temp=input('text',data.tempDir);const target=input('text',data.targetDir);const local=input('text',data.localMediaRoot||'/media');const proxy=input('text',data.httpProxy||'');const tmdb=input('password','',data.tmdbAPIKeyConfigured?'留空保留当前 Key':'输入 TMDB API Key');const tg=input('password','',data.tgBotTokenConfigured?'留空保留当前 Token':'输入 Telegram Bot Token');const chat=input('text',data.tgChatId||'');const tgApiId=input('password','',data.telegramUserAPIConfigured?'留空保留 API ID':'Telegram API ID');const tgApiHash=input('password','',data.telegramUserAPIConfigured?'留空保留 API Hash':'Telegram API Hash');const clearTmdb=input('checkbox');const clearTg=input('checkbox');const clearPansou=input('checkbox');const clearTgUser=input('checkbox');const notify=input('checkbox');notify.checked=Boolean(data.enableTgNotify);
    grid.append(field('重定向服务地址',redirect),field('PanSou API 地址',pansou),field('PanSou Bearer Token',pansouToken),field('115 临时目录',temp),field('115 媒体根目录',target),field('NAS 本地媒体根目录',local),field('HTTP 代理',proxy),field('TMDB API Key',tmdb),field('Telegram API ID',tgApiId),field('Telegram API Hash',tgApiHash),field('Telegram Bot Token',tg),field('Telegram Chat ID',chat),field('清除 TMDB Key',clearTmdb),field('清除通知 Bot Token',clearTg),field('清除 PanSou Token',clearPansou),field('清除 Telegram 用户凭证',clearTgUser),field('启用入库通知',notify));
    const save=button('保存设置','button primary',async()=>{await this.run(()=>API.post('/api/v1/settings',{redirectBaseURL:redirect.value,pansouAPIAddress:pansou.value||null,pansouToken:pansouToken.value,monitoredTgChannels:null,strmMode:'incremental',strReplaceRules:[],httpProxy:proxy.value||null,tempDir:temp.value,targetDir:target.value,localMediaRoot:local.value,scrapeMode:'emby',enableTgNotify:notify.checked,resourcePrewarmScope:'subscriptions',tmdbAPIKey:tmdb.value,tgBotToken:tg.value,tgChatId:chat.value,telegramAPIId:tgApiId.value,telegramAPIHash:tgApiHash.value,clearTMDBAPIKey:clearTmdb.checked,clearTgBotToken:clearTg.checked,clearPansouToken:clearPansou.checked,clearTelegramAPICredentials:clearTgUser.checked}),'设置已保存')});
    grid.append(save);form.append(grid);
    this.content.replaceChildren(pageHead('系统设置','敏感凭证只保存在受限 secrets.json；Telegram Session 单独加密。'),form,telegramAccountManager(tgAccount))
  },

  async openJob(id){
    const job=await API.get(`/api/v1/jobs/${encodeURIComponent(id)}`);
    document.getElementById('drawer-title').textContent=job.title;
    const body=document.getElementById('drawer-body');
    const details=el('div','detail-grid');
    [['任务模块',JOB_MODULES[job.module]||job.module],['当前状态',STATUS_LABEL[job.state]||job.state],['当前阶段',jobStageText(job.stage)],['触发来源',JOB_SOURCES[job.source]||job.source],['开始时间',formatTime(job.startedAt)],['执行耗时',durationText(job.startedAt,job.completedAt)],['下次重试',formatTime(job.nextRunAt)],['更新时间',formatTime(job.updatedAt)]].forEach(([label,value])=>{const cell=el('div','detail-cell');cell.append(el('span','',label),el('strong','',value));details.append(cell)});
    const actions=el('div','toolbar job-actions');
    if(job.canRetry)actions.append(button('从失败阶段重试','button primary',async()=>{await API.post(`/api/v1/jobs/${encodeURIComponent(id)}/retry`);JobTracker.register(id);this.toast('作业已重新排队');this.closeDrawer();if(this.jobRefresh)await this.jobRefresh()}));
    if(job.canCancel)actions.append(button(job.state==='running'?'请求安全取消':'取消作业','button danger',async()=>{if(!confirm(job.state==='running'?'将在下一个安全检查点停止，不会中断正在执行的写入操作。继续吗？':'确认取消这个作业？'))return;await API.post(`/api/v1/jobs/${encodeURIComponent(id)}/cancel`);JobTracker.register(id);this.toast(job.state==='running'?'已提交安全取消请求':'作业已取消');this.closeDrawer();if(this.jobRefresh)await this.jobRefresh()}));
    if(job.kind==='media_pipeline'&&job.domainTaskId)actions.append(button(job.state==='waiting_user'?'处理人工选源':'查看媒体任务','button',()=>this.openTask(job.domainTaskId)));
    const progressPanel=panel('执行进度');progressPanel.append(jobProgress(job));
    if(job.error?.message)progressPanel.append(el('div','failure',job.error.message));
    const relations=panel('子项与关联任务');
    const relationRows=el('div','list');
    [...(job.children||[]),...(job.relatedTasks||[])].forEach(item=>{const row=el('div','list-row');const copy=el('div');copy.append(el('h4','',item.title),el('p','',`${item.relation==='blocking'?'阻塞子项':'关联任务'} · ${item.type}`));row.append(copy);if(item.type==='pipeline_task')row.append(button('查看','button ghost',()=>this.openTask(item.id)));if(item.type==='resource_item')row.append(button('查看资源','button ghost',()=>this.openResource(item.id)));relationRows.append(row)});
    relations.append(relationRows.childElementCount?relationRows:emptyState('没有子项或关联任务'));
    const timeline=panel('作业时间线');const events=el('div','timeline');
    (job.events||[]).forEach(event=>{const row=el('div','timeline-item');row.append(el('span','timeline-dot'));const copy=el('div');copy.append(el('strong','',`${event.stage||'状态变化'} · ${formatTime(event.createdAt)}`),el('p','',event.detail||`${event.fromState||'创建'} → ${event.toState||'—'}`));row.append(copy);events.append(row)});
    timeline.append(events.childElementCount?events:emptyState('暂无事件记录'));
    body.replaceChildren(details,actions,progressPanel,relations,timeline);
    document.getElementById('drawer-backdrop').classList.remove('hidden');
    refreshIcons()
  },

  async openResource(id){
    this.accessRevealTimers.forEach(timer=>clearTimeout(timer));this.accessRevealTimers=[];
    const item=await API.get(`/api/v1/resources/${encodeURIComponent(id)}`);
    document.getElementById('drawer-title').textContent=item.title;
    const body=document.getElementById('drawer-body');
    const summary=panel('资源主体');
    const top=el('div','resource-detail-top');top.append(statusPill(item.linkState),el('span','muted',`${item.cloudType} · ${item.sourceCount} 个来源`));
    const share=el('div','resource-link-box');share.append(el('code','code',item.shareURL));
    const shareActions=el('div','toolbar');
    const safe=safeURL(item.shareURL);
    if(safe){const open=el('a','button ghost','打开分享');open.href=safe;open.target='_blank';open.rel='noopener noreferrer';shareActions.append(open)}
    shareActions.append(button('复制链接','button ghost',async()=>{try{await copyText(item.shareURL);this.toast('分享链接已复制')}catch{this.toast('自动复制失败，请手工选择链接',true)}}));
    const actions=el('div','toolbar resource-detail-actions');
    if(item.canCheck)actions.append(button('检测链接','button',async()=>{const result=await API.post('/api/v1/resources/check',{resourceIds:[item.id],force:true});JobTracker.capture(result);this.toast('链接检测已进入任务中心');this.closeDrawer();await this.render('resources')}));
    if(item.canRecheckPermanent)actions.append(button('重新检测永久失效','button primary',async()=>{if(!confirm('将先通过 PanSou 预检；通过后会经保守队列执行一次 115 只读验证，不会转存文件。继续吗？'))return;const result=await API.post('/api/v1/resources/recheck-permanent',{resourceIds:[item.id]});JobTracker.capture(result);this.toast('永久失效复核已进入任务中心');this.closeDrawer();await this.render('resources')}));
    const details=el('div','detail-grid');
    [['作品标题',item.workTitle||'—'],['当前状态',STATUS_LABEL[item.linkState]||item.linkState],['首次发现',formatTime(item.firstSeenAt)],['最近发现',formatTime(item.lastSeenAt)],['最近检测',formatTime(item.linkCheckedAt)],['缓存有效期',formatTime(item.linkExpiresAt)],['永久确认',formatTime(item.permanentVerifiedAt)],['最近复核',formatTime(item.lastRecheckAt)]].forEach(([label,value])=>{const cell=el('div','detail-cell');cell.append(el('span','',label),el('strong','',value));details.append(cell)});
    summary.append(top,share,shareActions,actions,details);
    if(item.permanentReason)summary.append(el('div','failure',`永久失效：${item.permanentReason}`));
    if(item.suspectedReason)summary.append(el('div','resource-warning',`疑似失效：${item.suspectedReason}`));
    const origins=panel('来源记录');
    (item.origins||[]).forEach(origin=>{
      const card=el('article','resource-origin');
      const head=el('div','resource-origin-head');const copy=el('div');copy.append(el('strong','',origin.sourceName||origin.provider),el('span','muted',`${origin.provider==='pansou'?'PanSou':origin.provider==='telegram'?'Telegram':origin.provider} · 可信度 ${origin.trustScore}`));head.append(copy,statusPill(!origin.enabled?'no_active_source':origin.stale?'unchecked':origin.linkState||'unchecked'));
      const title=el('p','',origin.title);const metadata=el('p','muted',[origin.workTitle,origin.publishedAt&&formatTime(origin.publishedAt),origin.stale?'来源已过期':!origin.enabled?'来源已停用':'来源正常'].filter(Boolean).join(' · '));
      const originActions=el('div','toolbar');
      const sourceURL=safeURL(origin.sourceURL);if(sourceURL){const sourceLink=el('a','button ghost','查看原消息');sourceLink.href=sourceURL;sourceLink.target='_blank';sourceLink.rel='noopener noreferrer';originActions.append(sourceLink)}
      const secretBox=el('div','access-secret');
      if(origin.accessCodeConfigured){
        originActions.append(button('查看访问码','button ghost',async()=>{
          try{
            const secret=await API.post(`/api/v1/resources/${encodeURIComponent(item.id)}/origins/${encodeURIComponent(origin.id)}/reveal-access`);
            const codeLine=el('div','access-code-line');codeLine.append(el('span','muted','访问码'),el('code','code',secret.accessCode||'无'));
            const secretActions=el('div','toolbar');
            secretActions.append(button('复制访问码','button ghost',async()=>{try{await copyText(secret.accessCode||'');this.toast('访问码已复制')}catch{this.toast('自动复制失败，请手工选择',true)}}),button('复制完整链接','button ghost',async()=>{try{await copyText(secret.shareUrl);this.toast('完整链接已复制')}catch{this.toast('自动复制失败，请手工选择',true)}}));
            secretBox.replaceChildren(codeLine,secretActions,el('small','muted','将在 60 秒后自动隐藏'));
            const timer=setTimeout(()=>secretBox.replaceChildren(el('span','muted','访问码已自动隐藏')),60000);this.accessRevealTimers.push(timer)
          }catch(error){this.toast(error.message,true)}
        }))
      }else originActions.append(el('span','muted','未配置访问码'));
      if(origin.failureDetail)card.append(el('div','failure',origin.failureDetail));
      card.prepend(head,title,metadata,originActions,secretBox);origins.append(card)
    });
    if(!item.origins?.length)origins.append(emptyState('没有来源记录'));
    const history=panel('验证历史');const events=el('div','timeline');
    (item.validationEvents||[]).forEach(event=>{const row=el('div','timeline-item');row.append(el('span','timeline-dot'));const copy=el('div');copy.append(el('strong','',`${STATUS_LABEL[event.resultCode]||event.resultCode} · ${formatTime(event.createdAt)}`),el('p','',event.detail||`${event.previousState||'未检测'} → ${event.newState||'未变化'}`));row.append(copy);events.append(row)});
    history.append(events.childElementCount?events:emptyState('暂无验证历史'));
    body.replaceChildren(summary,origins,history);
    document.getElementById('drawer-backdrop').classList.remove('hidden');
    refreshIcons()
  },

  async openTask(id){let task=await API.get(`/api/v1/tasks/${id}`);if(task.state==='awaiting_selection'&&task.candidates.length){try{await API.post(`/api/v1/tasks/${id}/candidates/check`);task=await API.get(`/api/v1/tasks/${id}`)}catch(error){this.toast('候选链接检测暂时不可用，已展示现有候选资源',true)}}document.getElementById('drawer-title').textContent=task.mediaKind==='movie'?task.title:`${task.title} S${String(task.season).padStart(2,'0')}E${String(task.episode).padStart(2,'0')}`;const body=document.getElementById('drawer-body');const details=el('div','detail-grid');[['当前状态',STATUS_LABEL[task.state]||task.state],['失败阶段',task.failureStage||'—'],['下次运行',formatTime(task.nextRunAt)],['尝试次数',task.attemptCount||0],['云端路径',task.cloudPath||'—'],['STRM 路径',task.localStrmPath||'—']].forEach(([a,b])=>{const cell=el('div','detail-cell');cell.append(el('span','',a),el('strong','',b));details.append(cell)});const actions=el('div','toolbar');if(task.retryable)actions.append(button('从失败阶段重试','button primary',async()=>{await this.run(()=>API.post(`/api/v1/tasks/${id}/retry`),'任务已进入重试队列');this.closeDrawer()}));if(['pending_search','awaiting_selection','pending_transfer','failed'].includes(task.state))actions.append(button('取消任务','button danger',async()=>{if(confirm('确认取消这个尚未执行完成的任务？')){await this.run(()=>API.post(`/api/v1/tasks/${id}/cancel`),'任务已取消');this.closeDrawer()}}));const candidates=panel('候选资源');task.candidates.forEach(item=>{const card=el('div','candidate');const quality=[item.resolution,item.dynamicRange,item.videoCodec].filter(Boolean).join(' · ')||'未识别质量';const linkState=item.linkState||'未检测';const meta=[item.source,item.publishedAt&&formatTime(item.publishedAt),item.workTitle].filter(Boolean).join(' · ');card.append(el('strong','',item.title),el('p','',quality),el('p','',meta||'来源信息暂缺'),el('p','',item.linkSummary?`${linkState}：${item.linkSummary}`:`链接检测：${linkState}`),el('p','',item.linkExpiresAt?`缓存至 ${formatTime(item.linkExpiresAt)}${item.linkCacheHit?' · 命中缓存':''}`:'尚未缓存检测结果'));const foot=el('footer');foot.append(el('span','muted',`质量分 ${item.qualityScore||0}`),statusPill(item.linkState==='bad'?'failed':item.linkState==='ok'?'completed':'awaiting_selection'));if(task.state==='awaiting_selection'){if(item.linkState==='bad')foot.append(el('span','muted','失效链接不可选择'));else foot.append(button('选择此资源','button primary',async()=>{const needsForce=['locked','uncertain','unsupported'].includes(item.linkState);if(needsForce&&!confirm(`链接检测为${linkState}，仍交由 115 转存吗？`))return;await this.run(()=>API.post(`/api/v1/tasks/${id}/select-candidate`,{candidateId:item.id,force:needsForce}),'资源已选择');this.closeDrawer()}))}card.append(foot);candidates.append(card)});if(!task.candidates.length)candidates.append(emptyState(task.nextRunAt?`暂无候选，将于 ${formatTime(task.nextRunAt)} 重试`:'没有候选资源'));const timeline=panel('任务时间线');const events=el('div','timeline');task.events.forEach(event=>{const row=el('div','timeline-item');row.append(el('span','timeline-dot'));const copy=el('div');copy.append(el('strong','',`${event.stage} · ${formatTime(event.createdAt)}`),el('p','',event.detail||`${event.fromState||'创建'} → ${event.toState||'—'}`));row.append(copy);events.append(row)});timeline.append(events);body.replaceChildren(details,actions,candidates,timeline);document.getElementById('drawer-backdrop').classList.remove('hidden');refreshIcons()},
  closeDrawer(){this.accessRevealTimers.forEach(timer=>clearTimeout(timer));this.accessRevealTimers=[];document.getElementById('drawer-body').replaceChildren();document.getElementById('drawer-backdrop').classList.add('hidden')},
  async openLibrary(id){const item=await API.get(`/api/v1/library/${id}`);const body=document.getElementById('drawer-body');const hero=el('div','library-hero');const visual=poster(item.posterURL,item.title);const heroCopy=el('div','library-hero-copy');heroCopy.append(statusPill(item.status),el('p','muted',item.overview||'暂无简介'));hero.append(visual,heroCopy);const details=el('div','detail-grid');const episodeSummary=item.kind==='tv'?`${item.presentEpisodeCount} 集已入库${item.subscriptionTracked?` / ${item.missingEpisodeCount} 集缺失`:' / 未订阅追踪'}`:'—';[['类型',item.kind==='tv'?'剧集':'电影'],['分类',item.category||'—'],['媒体库',item.libraryName||'—'],['年份',item.productionYear||'—'],['片长',item.runtimeMinutes?`${item.runtimeMinutes} 分钟`:'—'],['集数状态',episodeSummary],['TMDB ID',item.tmdbId||'—'],['Emby ID',item.embyItemId||'—'],['快照同步',formatTime(item.syncedAt)],['订阅追踪',item.subscriptionTracked?'是':'否']].forEach(([a,b])=>{const cell=el('div','detail-cell');cell.append(el('span','',a),el('strong','',b));details.append(cell)});body.replaceChildren(hero,details);if(item.kind==='tv')body.append(episodeList(item));document.getElementById('drawer-title').textContent=item.title;document.getElementById('drawer-backdrop').classList.remove('hidden');refreshIcons()},
  async openSubscription(item){const body=document.getElementById('drawer-body');const form=panel('资源偏好');const resolution=select([['','无偏好'],['4K','4K'],['1080p','1080p'],['720p','720p']],item.resolution||'');const selectedQuality=new Set(String(item.quality||'').replaceAll('，',',').split(',').map(value=>value.trim()).filter(Boolean));const quality=el('div','quality-options');const qualityChecks=[];['Dolby Vision','HDR','HEVC','AVC','SDR'].forEach(name=>{const toggle=input('checkbox');toggle.checked=selectedQuality.has(name);qualityChecks.push([name,toggle]);const option=el('label','quality-option');option.append(toggle,el('span','',name));quality.append(option)});const start=input('number',item.startEpisode||1);start.min='1';const aliases=input('text',item.aliases||'','多个别名使用逗号分隔');const save=button('保存偏好','button primary',async()=>{const qualityValue=qualityChecks.filter(([,toggle])=>toggle.checked).map(([name])=>name).join(',');await this.run(()=>API.put(`/api/v1/subscriptions/${item.id}`,{resolution:resolution.value||null,quality:qualityValue||null,startEpisode:Math.max(1,Number(start.value)||1),aliases:aliases.value}),'订阅偏好已保存');this.closeDrawer()});form.append(field('分辨率',resolution),field('画质/编码（可多选）',quality),field('起始集数',start),field('搜索别名',aliases),save);body.replaceChildren(form);document.getElementById('drawer-title').textContent=`${item.title} · 订阅设置`;document.getElementById('drawer-backdrop').classList.remove('hidden')},
  async openDiscovery(type,id){const item=await API.get(`/api/v1/discovery/${type}/${id}`);const body=document.getElementById('drawer-body');const visual=poster(item.posterPath,item.title);visual.style.maxWidth='180px';const overview=panel('简介');overview.append(el('p','muted',item.overview||'暂无简介'));const info=el('div','detail-grid');[['类型',type==='movie'?'电影':'剧集'],['状态',item.status||'—'],['首播/上映',item.releaseDate||'—'],['季数',item.seasons?.length||'—']].forEach(([a,b])=>{const cell=el('div','detail-cell');cell.append(el('span','',a),el('strong','',b));info.append(cell)});body.replaceChildren(visual,info,overview);document.getElementById('drawer-title').textContent=item.title;document.getElementById('drawer-backdrop').classList.remove('hidden');refreshIcons()},
  async openServerMappings(server){const [libraries,mappings]=await Promise.all([API.get(`/api/v1/servers/${server.id}/libraries`),API.get('/api/v1/library-mappings')]);const body=document.getElementById('drawer-body');const form=panel('分类目录映射');for(const category of ['电影','剧集','动漫','综艺']){const current=mappings.find(item=>item.serverId===server.id&&item.category===category);const choice=select([['','请选择媒体库'],...libraries.map(item=>[item.id,item.name])],current?.libraryId||'');const row=el('div','candidate');row.append(field(category,choice),button('保存映射','button',async()=>{const library=libraries.find(item=>item.id===choice.value);if(!library){this.toast('请先选择媒体库',true);return}await this.run(()=>API.put(`/api/v1/library-mappings/${encodeURIComponent(category)}`,{serverId:server.id,libraryId:library.id,libraryName:library.name}),'媒体库映射已保存')}));form.append(row)}body.replaceChildren(form);document.getElementById('drawer-title').textContent=`${server.name} 分类映射`;document.getElementById('drawer-backdrop').classList.remove('hidden');refreshIcons()},
  async run(operation,success){try{const result=await operation();JobTracker.capture(result);this.toast(success);await this.render();return result}catch(error){this.toast(error.message,true);throw error}}
};

App.openTask=async function(id){
  let task=await API.get(`/api/v1/tasks/${id}`);
  if(task.state==='awaiting_selection'&&task.candidates.length){
    try{
      await API.post(`/api/v1/tasks/${id}/candidates/check`);
      task=await API.get(`/api/v1/tasks/${id}`)
    }catch(error){
      this.toast('候选链接检测暂时不可用，已展示现有候选资源',true)
    }
  }
  document.getElementById('drawer-title').textContent=task.mediaKind==='movie'?task.title:`${task.title} S${String(task.season).padStart(2,'0')}E${String(task.episode).padStart(2,'0')}`;
  const body=document.getElementById('drawer-body');
  const details=el('div','detail-grid');
  [['当前状态',STATUS_LABEL[task.state]||task.state],['失败阶段',task.failureStage||'—'],['下次运行',formatTime(task.nextRunAt)],['尝试次数',task.attemptCount||0],['云端路径',task.cloudPath||'—'],['STRM 路径',task.localStrmPath||'—']].forEach(([a,b])=>{const cell=el('div','detail-cell');cell.append(el('span','',a),el('strong','',b));details.append(cell)});
  const actions=el('div','toolbar');
  if(task.retryable)actions.append(button('从失败阶段重试','button primary',async()=>{await this.run(()=>API.post(`/api/v1/tasks/${id}/retry`),'任务已进入重试队列');this.closeDrawer()}));
  if(['pending_search','awaiting_selection','pending_transfer','failed'].includes(task.state))actions.append(button('取消任务','button danger',async()=>{if(confirm('确认取消这个尚未执行完成的任务？')){await this.run(()=>API.post(`/api/v1/tasks/${id}/cancel`),'任务已取消');this.closeDrawer()}}));
  const candidates=panel('候选资源');
  task.candidates.forEach(item=>{
    const card=el('div','candidate');
    const quality=[item.resolution,item.dynamicRange,item.videoCodec].filter(Boolean).join(' · ')||'未识别质量';
    const linkState=item.linkState||'未检测';
    card.append(el('strong','',item.title),el('p','',quality));
    const sourceLine=el('p','muted',`${item.source||'来源未知'}${item.sourceCount>1?` · ${item.sourceCount} 个来源`:''}${item.publishedAt?` · ${formatTime(item.publishedAt)}`:''}`);
    card.append(sourceLine);
    if(item.matchReasons?.length)card.append(el('p','',`匹配依据：${item.matchReasons.join(' · ')}`));
    const sourceLinks=el('div','toolbar');
    (item.sources||[]).forEach(source=>{const url=safeURL(source.sourceUrl);if(!url)return;const link=el('a','button ghost',`${source.name||source.provider} 原消息`);link.href=url;link.target='_blank';link.rel='noopener noreferrer';sourceLinks.append(link)});
    if(sourceLinks.children.length)card.append(sourceLinks);
    card.append(el('p','',item.linkSummary?`${linkState}：${item.linkSummary}`:`链接检测：${linkState}`),el('p','',item.linkExpiresAt?`缓存至 ${formatTime(item.linkExpiresAt)}${item.linkCacheHit?' · 命中缓存':''}`:'尚未缓存检测结果'),el('p','muted',item.accessCodeConfigured?'访问码已安全配置':'未配置访问码'));
    const foot=el('footer');
    foot.append(el('span','muted',`质量分 ${item.qualityScore||0}`),statusPill(item.linkState==='bad'?'failed':item.linkState==='ok'?'completed':'awaiting_selection'));
    if(task.state==='awaiting_selection'){
      if(item.linkState==='bad')foot.append(el('span','muted','失效链接不可选择'));
      else foot.append(button('选择此资源','button primary',async()=>{const needsForce=['locked','uncertain','unsupported'].includes(item.linkState);if(needsForce&&!confirm(`链接检测为${linkState}，仍交由 115 转存吗？`))return;await this.run(()=>API.post(`/api/v1/tasks/${id}/select-candidate`,{candidateId:item.id,force:needsForce}),'资源已选择');this.closeDrawer()}))
    }
    card.append(foot);candidates.append(card)
  });
  if(!task.candidates.length)candidates.append(emptyState(task.nextRunAt?`暂无候选，将于 ${formatTime(task.nextRunAt)} 重试`:'没有候选资源'));
  const timeline=panel('任务时间线');const events=el('div','timeline');
  task.events.forEach(event=>{const row=el('div','timeline-item');row.append(el('span','timeline-dot'));const copy=el('div');copy.append(el('strong','',`${event.stage} · ${formatTime(event.createdAt)}`),el('p','',event.detail||`${event.fromState||'创建'} → ${event.toState||'—'}`));row.append(copy);events.append(row)});
  timeline.append(events);body.replaceChildren(details,actions,candidates,timeline);
  document.getElementById('drawer-backdrop').classList.remove('hidden');refreshIcons()
};

const openLibraryBase=App.openLibrary;
App.openLibrary=async function(id){
  await openLibraryBase.call(this,id);
  const item=await API.get(`/api/v1/library/${id}`);
  if(item.subscriptionTracked){
    const tools=el('div','toolbar');
    tools.append(
      el('span','muted',`资源预热：${item.prewarm?.status||'idle'} · ${item.prewarm?.resultCount||0} 条结果`),
      button('手动预热','button',async()=>{const result=await API.post(`/api/v1/library/${id}/prewarm`);JobTracker.capture(result);this.toast('资源预热已进入任务中心')})
    );
    document.getElementById('drawer-body').append(tools)
  }
};

const openSubscriptionBase=App.openSubscription;
App.openSubscription=async function(item){
  await openSubscriptionBase.call(this,item);
  const detail=await API.get(`/api/v1/subscriptions/${item.id}`);
  const tools=el('div','toolbar');
  tools.append(
    el('span','muted',`资源预热：${detail.prewarm?.status||'idle'} · ${detail.prewarm?.resultCount||0} 条结果`),
    button('立即预热','button',async()=>{const result=await API.post(`/api/v1/subscriptions/${item.id}/prewarm`);JobTracker.capture(result);this.toast('资源预热已进入任务中心')})
  );
  document.getElementById('drawer-body').append(tools)
};

function telegramAccountManager(account){
  const box=panel('Telegram 资源账号');
  const state=el('p','muted',`状态：${account.status||'logged_out'}${account.displayName?` · ${account.displayName}`:''}`);
  const actions=el('div','toolbar');
  const qrArea=el('div','empty');
  const refreshState=async()=>{const latest=await API.get('/api/v1/telegram/auth/qr/status');state.textContent=`状态：${latest.status}${latest.displayName?` · ${latest.displayName}`:''}`;if(latest.status==='completed'){qrArea.replaceChildren(el('span','',`已登录${latest.username?` · @${latest.username}`:''}`));clearInterval(App.qrTimer)}else if(latest.status==='needs_2fa'){clearInterval(App.qrTimer);const password=input('password','','输入 Telegram 两步验证密码');qrArea.replaceChildren(field('两步验证',password),button('提交验证','button primary',async()=>{await App.run(()=>API.post('/api/v1/telegram/auth/2fa',{password:password.value}),'Telegram 登录成功')}))}else if(['expired','failed'].includes(latest.status)){clearInterval(App.qrTimer);qrArea.replaceChildren(el('span','',latest.status==='expired'?'二维码已过期，请重新生成':'登录失败，请重新生成'))}};
  const qrButton=button('生成登录二维码','button primary',async()=>{qrButton.disabled=true;qrButton.textContent='正在连接…';qrArea.replaceChildren(el('span','muted','正在通过代理连接 Telegram，请稍候…'));try{const result=await API.post('/api/v1/telegram/auth/qr');if(result.status==='completed'){await refreshState();return}const img=el('img');img.src=`/api/v1/telegram/auth/qr/image?t=${Date.now()}`;img.alt='Telegram 登录二维码';img.width=220;img.height=220;qrArea.replaceChildren(img,el('span','muted',`二维码有效至 ${formatTime(result.expiresAt)}`));clearInterval(App.qrTimer);App.qrTimer=setInterval(()=>refreshState().catch(()=>{}),3000)}catch(error){qrArea.replaceChildren(el('span','failure',error.message));App.toast(error.message,true)}finally{qrButton.disabled=false;qrButton.textContent='生成登录二维码'}});
  actions.append(qrButton);
  if(account.status==='completed')actions.append(button('注销资源账号','button danger',async()=>App.run(()=>API.post('/api/v1/telegram/auth/logout'),'Telegram 已注销')));
  box.append(state,actions,qrArea);
  return box
}

function telegramChannelManager(channels,stats){
  const box=panel('Telegram 频道白名单');
  box.append(el('p','muted',`${stats.channelCount||0} 个频道 · ${stats.messageCount||0} 条含资源消息 · ${stats.resourceCount||0} 条资源 · 队列 ${stats.syncQueueDepth||0}`));
  const raw=document.createElement('textarea');raw.rows=4;raw.placeholder='支持 @username、t.me 链接、消息链接、-100 ID、频道名称或私有邀请链接';
  const category=input('text','','可选分类');const trust=input('number','50');trust.min='0';trust.max='100';
  const preview=el('div','list');
  const previewButton=button('解析预览','button',async()=>{const items=await API.post('/api/v1/telegram/channels/preview',{raw:raw.value,trustScore:Number(trust.value)||50});preview.replaceChildren();items.forEach(item=>{const row=el('div','list-row');row.append(el('div','',item.display||item.status),statusPill(item.canSave?'completed':'awaiting_selection'));preview.append(row)});if(!items.length)preview.append(emptyState('没有可解析的频道'))});
  const add=button('加入白名单','button primary',async()=>App.run(()=>API.post('/api/v1/telegram/channels',{raw:raw.value,category:category.value||null,trustScore:Number(trust.value)||50}),'频道已保存'));
  const controls=el('div','toolbar');controls.append(field('频道输入',raw),field('分类',category),field('可信度',trust),previewButton,add);box.append(controls,preview);
  const rows=el('div','list');
  channels.forEach(channel=>{const row=el('div','list-row');const copy=el('div');copy.append(el('h4','',channel.display),el('p','',`可信度 ${channel.trustScore} · 上次同步 ${formatTime(channel.lastSyncedAt)} · ${channel.accessState}`));const actions=el('div','actions');actions.append(button('增量同步','button ghost',async()=>App.run(()=>API.post('/api/v1/telegram/sync',{channelId:channel.id,mode:'incremental'}),'同步任务已创建')),button('回溯 30 天','button ghost',async()=>App.run(()=>API.post('/api/v1/telegram/sync',{channelId:channel.id,mode:'backfill'}),'回溯任务已创建')),button('删除','button ghost danger',async()=>{if(confirm(`确认删除「${channel.title}」及其索引吗？`))await App.run(()=>API.delete(`/api/v1/telegram/channels/${channel.id}`),'频道已删除')}));row.append(copy,actions);rows.append(row)});
  box.append(channels.length?rows:emptyState('尚未配置频道白名单'));
  return box
}

function connectionCard(name,status,note,ok,warn=false){const card=el('article','connection-card');const head=el('header');head.append(el('strong','',name),el('span',`status-dot ${warn?'warn':ok?'ok':'error'}`));card.append(head,el('p','',status),el('p','',note));return card}
function taskRows(tasks,open){const list=el('div','list');tasks.forEach(task=>{const row=el('div','list-row');const copy=el('div');copy.append(el('h4','',task.title),el('p','',`${task.stateLabel||STATUS_LABEL[task.state]} · ${formatTime(task.updatedAt)}`));row.append(copy,statusPill(task.state));row.addEventListener('click',()=>open(task));list.append(row)});return list}
function taskCard(task,open,selected){const card=el('article','task-card');const top=el('div','task-top');const copy=el('div');copy.append(el('h3','',task.mediaKind==='movie'?task.title:`${task.title} · S${String(task.season).padStart(2,'0')}E${String(task.episode).padStart(2,'0')}`),el('p','',`更新于 ${formatTime(task.updatedAt)}${task.nextRunAt?` · 下次 ${formatTime(task.nextRunAt)}`:''}`));const status=el('div','actions');if(selected&&task.state==='failed'&&task.retryable){const check=input('checkbox');check.setAttribute('aria-label',`选择 ${task.title}`);check.addEventListener('click',event=>event.stopPropagation());check.addEventListener('change',()=>check.checked?selected.add(task.id):selected.delete(task.id));status.append(check)}status.append(statusPill(task.state));top.append(copy,status);card.append(top);const steps=el('div','stepper');const index=TASK_STEPS.indexOf(task.state);for(let i=0;i<6;i++){const marker=el('span');const logical=Math.floor(i*(TASK_STEPS.length-1)/5);if(task.state==='completed'||logical<index)marker.classList.add('done');if(logical===index)marker.classList.add('current');steps.append(marker)}card.append(steps);if(task.failureDetail)card.append(el('div','failure',`${task.failureStage||'任务'}：${task.failureDetail}`));card.addEventListener('click',open);return card}
function episodeList(item){const box=panel('分集状态');const note=el('p','muted episode-note',item.subscriptionTracked?'状态来自 Emby 快照、TMDB 已播出缓存与任务状态。':'未订阅项目仅能确认 Emby 已存在的分集。');box.append(note);if(!item.episodes?.length){box.append(emptyState('暂无分集快照'));return box}const seasons=new Map();item.episodes.forEach(episode=>{if(!seasons.has(episode.season))seasons.set(episode.season,[]);seasons.get(episode.season).push(episode)});for(const [season,episodes] of seasons){const section=el('section','season-block');const head=el('div','season-head');const imported=episodes.filter(e=>e.status==='completed').length;head.append(el('strong','',`第 ${season} 季`),el('span','muted',`${imported} / ${episodes.length} 已入库`));section.append(head);const rows=el('div','episode-list');episodes.forEach(episode=>{const row=el('div',`episode-row${episode.taskId?' actionable':''}`);const copy=el('div');copy.append(el('strong','',`E${String(episode.episode).padStart(2,'0')} · ${episode.title||'标题未知'}`),el('span','muted',episode.airDate||'播出日期未知'));row.append(copy,statusPill(episode.status));if(episode.taskId)row.addEventListener('click',()=>App.openTask(episode.taskId));rows.append(row)});section.append(rows);box.append(section)}return box}
function subscriptionProgress(item){const wrap=el('div','subscription-progress');if(item.kind==='movie'){const tasks=el('div','episode-list');(item.tasks||[]).forEach(task=>tasks.append(taskCard(task,()=>App.openTask(task.id))));wrap.append(tasks.children.length?tasks:emptyState('该电影暂无任务'));return wrap}const seasons=new Map();(item.episodes||[]).forEach(episode=>{if(!seasons.has(episode.season))seasons.set(episode.season,[]);seasons.get(episode.season).push(episode)});if(!seasons.size){wrap.append(emptyState('暂无已播出分集或任务'));return wrap}for(const [season,episodes] of seasons){const section=el('section','season-block');const head=el('div','season-head');const imported=episodes.filter(episode=>episode.status==='completed').length;const pending=episodes.filter(episode=>!['completed','not_aired'].includes(episode.status)).length;head.append(el('strong','',`第 ${season} 季`),el('span','muted',`${imported} / ${episodes.length} 已入库${pending?` · ${pending} 待处理`:''}`));section.append(head);const rows=el('div','episode-list');episodes.forEach(episode=>{const row=el('div',`episode-row${episode.taskId?' actionable':''}`);const copy=el('div');copy.append(el('strong','',`E${String(episode.episode).padStart(2,'0')} · ${episode.title||'标题未知'}`),el('span','muted',episode.airDate||'播出日期未知'));row.append(copy,statusPill(episode.status));if(episode.taskId)row.addEventListener('click',()=>App.openTask(episode.taskId));rows.append(row)});section.append(rows);wrap.append(section)}return wrap}
function discoveryCard(item){const card=el('article','media-card');card.append(poster(item.posterPath,item.title));const body=el('div','media-body');body.append(el('h3','',item.title),el('p','',`${item.year||'年份未知'} · ${item.mediaType==='movie'?'电影':'剧集'}`));const meta=el('div','media-meta');meta.append(statusPill(item.inLibrary?'complete':item.subscribed?'importing':'not_in_library'));if(!item.subscribed){meta.append(button('订阅','button primary',async e=>{e.stopPropagation();const category=item.mediaType==='movie'?'电影':'剧集';await App.run(()=>API.post('/api/v1/subscriptions',{title:item.title,originalTitle:item.originalTitle,tmdbId:item.id,kind:item.mediaType,category,posterPath:item.posterPath,startEpisode:1}),'订阅已创建') }))}body.append(meta);card.append(body);card.addEventListener('click',()=>App.openDiscovery(item.mediaType,item.id));return card}
function driveForm(){const box=panel('添加 115 云盘');const name=input('text','家庭 115');const cookie=input('password','','手动 Cookie，或先扫码获取');let qrCookie='';const qrBox=el('div','empty','扫码状态：尚未开始');const qr=button('扫码登录','button',async()=>{try{const token=await API.get('/api/v1/drives/115/qrcode/token?app=tv');qrBox.replaceChildren();const safe=safeURL(token.qrcodeUrl);if(safe){const img=el('img');img.src=safe;img.alt='115 登录二维码';img.width=180;img.height=180;qrBox.append(img)}const text=el('span','muted','请使用 115 App 扫码并确认');qrBox.append(text);clearInterval(App.qrTimer);App.qrTimer=setInterval(async()=>{try{const state=await API.get(`/api/v1/drives/115/qrcode/status?uid=${encodeURIComponent(token.uid)}&time=${encodeURIComponent(token.time)}&sign=${encodeURIComponent(token.sign)}&app=tv`);text.textContent=state.message||state.status;if(state.status==='confirmed'){clearInterval(App.qrTimer);const result=await API.post(`/api/v1/drives/115/qrcode/cookie?uid=${encodeURIComponent(token.uid)}&time=${encodeURIComponent(token.time)}&sign=${encodeURIComponent(token.sign)}&app=tv`);qrCookie=result.cookie;text.textContent='凭证获取成功，可以保存云盘'}}catch(error){text.textContent=error.message}},3000)}catch(error){App.toast(error.message,true)}});const save=button('验证并添加','button primary',async()=>{const value=qrCookie||cookie.value.trim();if(!value){App.toast('请先扫码或输入 Cookie',true);return}await App.run(()=>API.post('/api/v1/drives',{name:name.value.trim()||'115 网盘',kind:'pan115',pan115:{cookie:value}}),'云盘已添加')});box.append(field('云盘名称',name),field('Cookie',cookie),qr,qrBox,save);return box}
function serverForm(){const box=panel('添加 Emby');const name=input('text','家庭 Emby');const url=input('url','','http://192.168.0.4:8096');const key=input('password','','API Key');const save=button('验证并添加','button primary',async()=>{await App.run(()=>API.post('/api/v1/servers',{name:name.value,kind:'emby',url:url.value,apiKey:key.value,isDefault:true,redirectPort:11580}),'媒体服务器已添加')});box.append(field('名称',name),field('服务器地址',url),field('API Key',key),save);return box}

document.addEventListener('DOMContentLoaded',async()=>{
  window.MediaVaultApp=App;
  JobTracker.init();
  document.getElementById('login-form').addEventListener('submit',async event=>{event.preventDefault();const error=document.getElementById('login-error');error.classList.add('hidden');try{await API.login(document.getElementById('admin-password').value);App.showShell();await App.render()}catch(exc){error.textContent=exc.message;error.classList.remove('hidden')}});
  document.querySelectorAll('.nav-item').forEach(item=>item.addEventListener('click',()=>App.render(item.dataset.page)));
  document.getElementById('refresh-button').addEventListener('click',()=>App.render());
  document.getElementById('logout-button').addEventListener('click',async()=>{await API.logout();App.showLogin()});
  document.getElementById('drawer-close').addEventListener('click',()=>App.closeDrawer());
  document.getElementById('drawer-backdrop').addEventListener('click',event=>{if(event.target.id==='drawer-backdrop')App.closeDrawer()});
  try{const session=await API.session();if(session.authenticated){App.showShell();await App.render()}else App.showLogin()}catch{App.showLogin()}
  refreshIcons();
});
