'use strict';

// Render only fictional fixtures for public documentation; no live backend is loaded.
const {app, BrowserWindow} = require('electron');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'lm-monitor-demo-'));
const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="960" height="640" viewBox="0 0 960 640"><rect width="960" height="640" fill="#eff6ed"/><path d="M0 505H960" stroke="#bbd0b9" stroke-width="4"/><g fill="none" stroke="#345b51" stroke-width="10"><circle cx="320" cy="420" r="88"/><circle cx="650" cy="420" r="88"/><path d="M320 420L413 292L500 420H320L465 330L545 420L620 270L650 420M597 270H650M390 292H447"/></g><ellipse cx="490" cy="245" rx="88" ry="72" fill="#fff" stroke="#b4c9bb" stroke-width="3"/><path d="M496 259Q400 220 443 300Q480 322 516 270" fill="#dae6dd"/><path d="M541 250Q554 225 535 160Q518 95 573 106L581 152Q566 182 580 220" fill="#fff" stroke="#b4c9bb" stroke-width="3"/><path d="M574 132L730 156L579 180Z" fill="#e9a253"/><circle cx="562" cy="123" r="7" fill="#243f37"/><path d="M468 310L460 355L507 372M520 310L555 340L539 375" fill="none" stroke="#d39a55" stroke-width="12"/><text x="480" y="582" text-anchor="middle" fill="#6a866f" font-size="24" font-family="sans-serif">模拟作品 · 用于界面演示</text></svg>`;
const providers = ['A', 'B', 'C'].map((letter, index) => {
  const assessment = index === 0 ? {code:'grouped',label:'无法区分',tone:'warning',score:null,prediction_name:'gpt-6-astra/6.1-sol',probability:.999} : index === 1 ? {code:'mismatch',label:'疑似不符',tone:'danger',score:99.8,prediction_name:'gpt-5.6-luna',probability:.998} : {code:'review',label:'待复核',tone:'warning',score:null,prediction_name:null,probability:null};
  const base = {provider_id:`demo-${letter.toLowerCase()}`,provider_name:`示例渠道 ${letter}`,provider_source:index===1?'local':'ccswitch',batch_id:`demo-round-${index}`,base_url:`https://api.provider-${letter.toLowerCase()}.invalid/v1`,model:'gpt-6.1-sol',reasoning_effort:index ? 'high' : 'xhigh',api:index ? 'chat_completions' : 'responses',created_at:'2026-12-03T09:00:00+08:00',started_at:'2026-12-03T09:00:00+08:00',finished_at:'2026-12-03T09:01:20+08:00',status:'completed'};
  const usage = {input_tokens:2000,output_tokens:6000,total_tokens:8000,request_count:4,reported_requests:4,complete:true};
  const fingerprint = {...base,id:`demo-f-${index}`,job_id:`demo-f-${index}`,kind:'fingerprint',request_count:3,assessment,status:index===2?'failed':'completed',usage:{input_tokens:1500,output_tokens:4500,total_tokens:6000,request_count:3,reported_requests:3,complete:true}};
  const pelican = {...base,id:`demo-v-${index}`,job_id:`demo-v-${index}`,kind:'pelican',request_count:1,has_html:true,usage:{input_tokens:500,output_tokens:1500,total_tokens:2000,request_count:1,reported_requests:1,complete:true}};
  return {id:base.provider_id,name:base.provider_name,current:index===0,provider_source:index===1?'local':'ccswitch',...base,ready:true,enabled:true,monitor_settings:{model_override:base.model,reasoning_effort:base.reasoning_effort},assessment,latest_round:{...base,id:`demo-round-${index}`,batch_id:`demo-round-${index}`,fingerprint,pelican,assessment,usage}};
});
const plans = [
  {id:'demo-daily',name:'每日供应商巡检',enabled:true,mode:'daily',at:'09:00',provider_ids:[],kinds:['fingerprint','pelican'],use_provider_settings:true,next_run:'2026-12-04T09:00:00+08:00',last_run:'2026-12-03T09:00:00+08:00',last_status:'completed'},
  {id:'demo-interval',name:'重点线路指纹观察',enabled:false,mode:'interval',interval_minutes:120,provider_ids:['demo-b'],kinds:['fingerprint'],use_provider_settings:true,last_run:null}
];
const snapshot = {providers,jobs:[],plans,stats:{},engine:{ready:true,version:'0.2.0'},data_dir:'仅用于演示的虚构工作空间'};
const history = {items:providers.flatMap(provider=>[provider.latest_round.fingerprint,provider.latest_round.pelican]),
  stats:{total:6,completed:5,failed:1,request_count:12,usage:{input_tokens:6000,output_tokens:18000,total_tokens:24000,request_count:12,reported_requests:12,complete:true}},
  pagination:{page:1,page_size:20,total_rounds:3,total_pages:1,has_next:false,has_previous:false}};

/** Flush a hidden window's compositor before capturing documentation images. */
async function capture(win, selector = null) {
  await win.webContents.capturePage(undefined, {stayHidden:true,stayAwake:true});
  await new Promise(resolve=>setTimeout(resolve,250));
  // Crop a dialog with a little context so its labels remain readable on GitHub.
  const rectangle = selector ? await win.webContents.executeJavaScript(`(() => {
    const bounds=document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
    const x=Math.max(0,Math.floor(bounds.x)-32),y=Math.max(0,Math.floor(bounds.y)-32);
    return {x,y,width:Math.min(innerWidth-x,Math.ceil(bounds.width)+64),height:Math.min(innerHeight-y,Math.ceil(bounds.height)+64)};
  })()`) : undefined;
  return win.webContents.capturePage(rectangle, {stayHidden:true,stayAwake:true});
}

app.whenReady().then(async () => {
  const art = new BrowserWindow({show:false,width:960,height:640,useContentSize:true,webPreferences:{sandbox:true,backgroundThrottling:false}});
  await art.loadURL('data:text/html;charset=utf-8,'+encodeURIComponent(`<style>body{margin:0}svg{display:block;width:100vw;height:100vh}</style>${svg}`));
  const artwork = (await capture(art)).toDataURL();
  art.destroy();
  fs.writeFileSync(path.join(temporary,'preload.cjs'), `const {contextBridge}=require('electron');const snapshot=${JSON.stringify(snapshot)};const history=${JSON.stringify(history)};contextBridge.exposeInMainWorld('monitor',{call:async(method)=>{if(method==='snapshot')return snapshot;if(method==='history')return history;if(method==='provider_models')return{models:[{id:'gpt-6.1-sol',label:'gpt-6.1-sol',efforts:['low','medium','high','xhigh'],reference:'grouped'}],reference_ready:true,reference_models:{'gpt-6.1-sol':'grouped'},message:'该供应商提供的模拟模型目录。'};throw Error('演示窗口不发送监测请求');},thumbnail:async()=>({status:'ready',data_url:${JSON.stringify(artwork)}})});`);
  const win = new BrowserWindow({show:false,width:1420,height:1040,useContentSize:true,enableLargerThanScreen:true,webPreferences:{preload:path.join(temporary,'preload.cjs'),contextIsolation:true,nodeIntegration:false,backgroundThrottling:false}});
  win.webContents.session.webRequest.onBeforeRequest({urls:['http://*/*','https://*/*']}, (_details, done) => done({cancel:true}));
  await win.loadFile(path.join(root,'ui/index.html'));
  await win.webContents.executeJavaScript(`new Promise((resolve,reject)=>{const deadline=Date.now()+10000;const check=()=>{if(document.querySelectorAll('.provider-card').length===3&&document.querySelectorAll('.pelican-thumbnail:not([hidden])').length===3&&[...document.images].every(image=>image.complete&&image.naturalWidth))return resolve();if(Date.now()>deadline)return reject(Error('Demo images did not render'));setTimeout(check,20);};check();})`);
  await win.webContents.executeJavaScript(`document.getElementById('page-description').textContent='模拟数据演示 · 所有渠道、地址和结果均为虚构';new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))`);
  const output = path.join(root,'docs/images');
  fs.mkdirSync(output,{recursive:true});
  fs.writeFileSync(path.join(output,'monitor.png'),(await capture(win)).toPNG());
  await win.webContents.executeJavaScript(`openMonitor('demo-a')`);
  await win.webContents.executeJavaScript(`new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))`);
  fs.writeFileSync(path.join(output,'model-selection.png'),(await capture(win, '#monitor-dialog')).toPNG());
  await win.webContents.executeJavaScript(`document.getElementById('monitor-dialog').close();setPage('history');`);
  await win.webContents.executeJavaScript(`new Promise((resolve,reject)=>{const end=Date.now()+10000;const check=()=>{
    if(!state.historyLoading&&document.querySelectorAll('#history-cards .provider-card').length===3&&[...document.querySelectorAll('#history-cards img')].every(image=>image.complete&&image.naturalWidth))return resolve();
    if(Date.now()>end)return reject(Error('Demo history did not render'));setTimeout(check,20);
  };check();})`);
  await win.webContents.executeJavaScript(`document.getElementById('page-description').textContent='模拟数据演示 · 按轮次回看结果、筛选记录与用量';`);
  fs.writeFileSync(path.join(output,'history.png'),(await capture(win)).toPNG());
  win.setContentSize(1420,720);
  await win.webContents.executeJavaScript(`setPage('plans');document.getElementById('page-description').textContent='模拟计划演示 · 每日或按间隔监测，支持启用和暂停';`);
  fs.writeFileSync(path.join(output,'schedules.png'),(await capture(win)).toPNG());
  console.log('Rendered four public demo images from fictional fixtures; no backend or provider requests.');
  app.quit();
}).catch(error => {console.error(error);app.exit(1);});
app.on('will-quit',()=>fs.rmSync(temporary,{recursive:true,force:true}));
app.on('window-all-closed',()=>{});
