// Offline touchscreen regression. Run with Node & Playwright WebKit. No connection to a real display.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const pw = require('playwright');
const web = path.resolve(__dirname, '../device/home/web');
const flags = {muse:true, messages:true, photos:false, monitor:false};
async function check(browser,width,height) {
  const page = await browser.newPage({viewport:{width,height},hasTouch:true});
  const errors=[], tasks=[], writes=[];
  page.on('pageerror', e=>{ errors.push(e.message);console.error(e.message.slice(0,150)); });
  page.setDefaultTimeout(4800);
  await page.addInitScript(()=>{
    window.EventSource=class extends EventTarget { close(){} };
    window.WebSocket=class extends EventTarget { close(){} send(){} };
  });
  await page.route('**/*', async route=>{
    const req=route.request(),url=new URL(req.url()),p=url.pathname;
    if(url.hostname!=='127.0.0.1')return route.abort();
    const file=p.split('/').pop()||'index.html';
    const local=path.join(web,p.startsWith('/wx/')?'wx':'',file);
    if(/^[\w.-]+\.(html|js|css|svg|json|png|webp|jpg)$/.test(file)&&fs.existsSync(local))return route.fulfill({path:local});
    if(p==='/qrcode.js')return route.fulfill({path:path.resolve(web,'../../kiosk/web/qrcode.js')});
    const reply=json=>route.fulfill({json:{ok:true,...json}});
    if(p==='/api/home/muse/family'){
      const r=req.postDataJSON(),t=tasks.find(x=>x.id===r.id);
      if(r.action==='receipts')return reply({receipts:[{id:'0123456789abcdef',state:'pending',at:'2026-12-24T18:00',
        category:'学校',title:'周五研学通知',items:['水壶','雨衣','学生证'],place:'学校东门',due:'2026-12-25 09:35',
        path:'知识库/收件箱/学校/研学通知-0123456789abcd.png',source:width>1000?'nas':'local',method:'图片识别',excerpt:'请携带水壶、雨衣和学生证。'}]});
      if(r.action==='confirm_file'){writes.push(r);return reply({state:r.mode,task_id:r.mode==='save'?'':'1'});}
      if(r.action==='pin'){
        const pin=tasks.find(x=>x.pinned);
        return reply({pin:pin?{...pin,total:pin.items.length,done:pin.items.filter(x=>x.done).length}:null});
      }
      if(r.action==='list')return reply({tasks,editable:true,library:true,info:{count:1},editions:[],times:{morning:'08:00',evening:'21:00'}});
      if(r.query==='慢')await new Promise(done=>setTimeout(done,900));
      if(['search','source'].includes(r.action))return reply({hits:[{file:'研学安排.md',page:2,unit:'行',text:'携带学生证、雨具',tag:'a'.repeat(32)}]});
      if(r.action==='brief')return reply({edition:{title:r.slot==='morning'?'早上好 · 晨报':'晚上好 · 晚报',at:'2026-12-24T08:00',lines:['还有 1 项待办 · 周五研学','今天小雨，记得带伞','今天课表 · 语文、数学、科学']}});
      writes.push(r);
      if(r.action==='create' && tasks.some(t=>t.request_id===r.request_id)){
        return reply({task:tasks.find(t=>t.request_id===r.request_id)});
      }
      const items=()=>r.items.map((text,i)=>({id:String((t?.items.length||0)+i),text,done:false}));
      if(r.action==='create')tasks.push({...r,id:String(tasks.length+1),items:items(),version:1,state:'open'});
      else if(r.action==='append')t.items.push(...items());
      else if(r.action==='set')t.items.find(x=>x.id===r.item_id).done=r.done;
      else if(r.action==='update')t.pinned=r.pinned;
      // The first save reaches the store, but its reply never reaches the form.
      if(r.action==='create' && writes.length===1)
        return route.fulfill({status:504,json:{ok:false,error:'回包超时'}});
      if(t)t.version++;
      return reply({task:t||tasks.at(-1)});
    }
    if(p==='/api/home/state')return reply({music:{},home_theme:{active:'classic'},alarms:[],plugins:flags,messages:{recent:[]}});
    if(p==='/api/home/muse/status')return reply({plugin_enabled:true,paired:true,connected:true,inbox:[]});
    if(p==='/api/home/inbox')return reply({count:0,unread:[],muse_pending_cards:[]});
    if(p.includes('calendar'))return reply({month:{days:Array.from({length:42},(_,i)=>({
      d:i===0?30:(i-1)%31+1,label:i===21?'冬至':'初二',weekend:i%7>4,inMonth:i>0&&i<=31,today:i===20
    }))},today:{}});
    if(p.includes('weather'))return reply({ok:false});
    return reply({flags,plugins:flags,items:[],settings:{}});
  });
  const tap=k=>page.tap('#mfPane [data-do="'+k+'"]'), submit=()=>page.tap('#mfPane button[type=submit]');
  const capture=async name=>{
    assert.ok(await page.evaluate(()=>document.querySelector('#mfBody').scrollWidth<=document.querySelector('#mfBody').clientWidth+1));
    if(process.env.MUSE_OUTPUT)await page.screenshot({path:path.join(process.env.MUSE_OUTPUT,'family-'+width+'-'+name+'.png')});
  };
  try{
    await page.goto('http://127.0.0.1:8095/');
    await page.evaluate(()=>{pluginFlags.muse=true;openMusePage();});
    await page.tap('#mfLaunch');
    await tap('new');
    await page.fill('#mfPane [name=title]','周五研学');
    await page.fill('#mfPane [name=items]','水壶、雨衣');
    await page.fill('#mfPane [name=due]','2026-12-25 08:10');
    await submit();
    await page.waitForSelector('#mfMsg:has-text("回包超时")');
    await submit();
    await page.waitForSelector('#mfPane [data-form=append]');
    assert.equal(writes[0].request_id,writes[1].request_id,'reuse the original save id on retry');
    assert.equal(tasks.length,1);
    await page.fill('#mfPane [data-form=append] [name=items]','午餐');
    await submit();
    await page.waitForSelector('#mfPane .mfitem:nth-child(3)');
    await tap('check');await page.waitForSelector('.mfitem[aria-pressed=true]');
    await tap('togglePin');await page.waitForFunction(()=>!document.getElementById('mfPin').hidden);
    await capture('tasks');
    assert.equal(tasks[0].items.length,3);assert.equal(tasks[0].items[0].done,true);
    await tap('library');
    await page.fill('#mfPane [name=query]','学生证');await submit();await tap('source');
    await page.waitForSelector('[data-do=draft]');await capture('library');
    // A slow source must not hold the other tabs, and its late answer must not replace them.
    await page.fill('#mfPane [name=query]','慢');await submit();
    await tap('digest');
    await page.waitForSelector('#mfPane [data-do=evening]',{timeout:700});
    await page.waitForTimeout(1000);
    assert.equal(await page.locator('#mfPane [data-do=draft]').count(),0);
    assert.equal(await page.locator('#mfMsg').textContent(),'');
    await tap('library');
    await page.fill('#mfPane [name=query]','学生证');await submit();
    await page.waitForSelector('[data-do=draft]');
    const n=writes.length;
    await tap('draft');await page.waitForSelector('#mfPane [name=target]');
    assert.equal(writes.length,n);
    await page.selectOption('#mfPane [name=target]','1');await submit();
    await page.waitForSelector('#mfPane .mfitem:nth-child(5)');
    assert.equal(tasks.length,1);assert.equal(tasks[0].items.length,5);
    assert.ok(writes.every(x=>x.request_id&&(x.action==='create'||x.version)));
    await tap('digest');await tap('morning');await page.waitForSelector('.mfhead:has-text("早上好")');
    await capture('morning');await tap('evening');await page.waitForSelector('.mfhead:has-text("晚上好")');
    await tap('back');await page.waitForSelector('#mfPane',{state:'hidden'});
    await page.evaluate(()=>closeMusePage());
    await page.waitForSelector('#mfPin');
    await page.waitForTimeout(520);
    if(process.env.MUSE_OUTPUT)await page.screenshot({path:path.join(process.env.MUSE_OUTPUT,'family-home-'+width+'.png')});
    assert.ok(await page.locator('#mfPin').textContent().then(x=>x.includes('周五研学')&&x.includes('还差 4 项')));
    assert.ok(await page.evaluate(()=>document.getElementById('calCard').scrollHeight<=document.getElementById('calCard').clientHeight+1));
    if(process.env.MUSE_OUTPUT)await page.locator('#calCard').screenshot({path:path.join(process.env.MUSE_OUTPUT,'family-pin-'+width+'.png')});
    await page.tap('#mfPin');
    await page.waitForSelector('#mfPane .mfitem[aria-pressed=true]');
    await tap('files');
    await page.waitForSelector('[data-do=fileTask]');
    await page.waitForTimeout(450);await capture('inbox');
    await tap('fileTask');
    await page.fill('[data-form=receipt] [name=items]','雨衣、学生证');
    await submit();
    await page.waitForSelector('.mfitem');
    assert.deepEqual(writes.at(-1).items,['雨衣','学生证']);
    await tap('back');
    await page.evaluate(()=>window.openMuseReceipt('mi_remind_0123456789abcdef'));
    await page.waitForSelector('[data-form=receipt]');
    await capture('reminder');
    await page.fill('[data-form=receipt] [name=due]','2026-12-25 09:00');
    await submit();
    await page.waitForSelector('.mfitem');
    assert.equal(writes.at(-1).due,'2026-12-25 09:00');
    await tap('back');
    await page.evaluate(()=>window.openMuseReceipt('mi_save_0123456789abcdef'));
    await page.waitForSelector('#mfMsg:has-text("已保存")');
    assert.equal(writes.at(-1).mode,'save');
    await tap('back');
    assert.deepEqual(errors,[]);
    console.log('PASS',width,height,'tasks, pin, search, source, confirm, both editions');
  }catch(e){
    console.error(await page.locator('#mfMsg').allTextContents());
    if(process.env.MUSE_OUTPUT)await page.screenshot({path:path.join(process.env.MUSE_OUTPUT,'failure.png')});
    throw e;
  }finally{await page.close();}
}
async function checkAdmin(browser){
  const page=await browser.newPage({viewport:{width:1060,height:850}});
  const errors=[],requests=[];
  page.on('pageerror',e=>{errors.push(e.message);console.log('error',e.message.slice(0,120));});
  page.setDefaultTimeout(4500);
  const src=fs.readFileSync(path.resolve(__dirname,'../device/admin/web/index.html'),'utf8');
  const setup="cur='muse';document.getElementById('app').hidden=false;document.querySelector('section[data-view=muse]').hidden=false;";
  let nasRevision='';
  let settings={library_mode:'auto',morning_on:true,evening_on:true,morning:'08:00',evening:'21:00',sections:['tasks','weather','alarms'],library:false,folder:'知识库'};
  await page.route('**/*',route=>{
    const url=new URL(route.request().url());
    if(url.pathname==='/admin/')return route.fulfill({contentType:'text/html',body:src.replace('\nbootSession();\n','\n'+setup+'\n')});
    if(url.pathname==='/admin/api/muse/family'){
      const r=route.request().postDataJSON();
      if(r){
        requests.push(r);
        if(r.action==='save')settings=r.settings;
      }
      const nas=nasRevision && settings.library_mode!=='local';
      return route.fulfill({json:{ok:true,nas_revision:nasRevision,revision:nas?nasRevision:'local',source:nas?'nas':'local',settings,index:{}}});
    }
    if(url.pathname==='/admin/api/muse/storage'){
      const r=route.request().postDataJSON(),target={host:'nas.local',port:445,share:'demo',folder:'muse'};
      if(r?.action==='test')return route.fulfill({json:{ok:true,tested:target}});
      if(r?.action==='grant')nasRevision='authorized';
      if(r?.action==='revoke')nasRevision='';
      return route.fulfill({json:{ok:true,revision:nasRevision,default:nasRevision?'nas':'local',configured:!!nasRevision,nas:nasRevision?target:null}});
    }
    return route.abort();
  });
  try{
    await page.goto('http://127.0.0.1:8097/admin/');
    await page.click('[data-msub=family]');
    await page.waitForSelector('#mfaMode:enabled');
    assert.ok(await page.isHidden('#mfaSaveBar'),'没改东西，不出保存条');
    assert.equal(await page.inputValue('#mfaMorning'),'08:00');
    assert.equal(await page.inputValue('#mfaEvening'),'21:00');
    assert.ok(await page.isDisabled('#mfaCloud'));
    await page.setViewportSize({width:390,height:844});
    await page.locator('#mfaMorning').scrollIntoViewIfNeeded();
    if(process.env.MUSE_OUTPUT)await page.screenshot({path:path.join(process.env.MUSE_OUTPUT,'family-mobile.png')});
    assert.ok(await page.evaluate(()=>document.getElementById('museSec-family').scrollWidth<=document.getElementById('museSec-family').clientWidth+1));
    assert.ok(await page.isHidden('#mfaFeedRow'));
    await page.check('#mfaLibrary');
    assert.ok(await page.isEnabled('#mfaCloud'));
    await page.click('#mfaSave');
    await page.waitForSelector('#mfaRefresh:enabled');
    assert.ok(requests[0].settings.library && !requests[0].settings.cloud);
    assert.equal(requests[0].source,'local');
    assert.equal(requests[0].settings.library_mode,'auto');
    assert.ok(await page.isDisabled('#mfaMode option[value=nas]'));
    assert.ok(await page.isHidden('#mfaSaveBar'),'存好以后保存条收起来');
    // 改到一半去授权 NAS：上面的卡片马上能选 NAS，没保存的内容还在
    await page.fill('#mfaMorning','07:30');
    await page.click('#msEdit');
    for(const [id,v] of [['msHost','nas.local'],['msShare','demo'],['msFolder','muse'],['msUsername','demo'],['msPassword','demo']])
      await page.fill('#'+id,v);
    await page.click('#msTest');
    await page.click('#msGrant');
    await page.waitForSelector('#mfaMode option[value=nas]:not([disabled])',{state:'attached'});
    assert.equal(await page.inputValue('#mfaMorning'),'07:30');
    assert.equal(await page.textContent('#mfaSource'),'NAS');
    await page.click('#mfaReload');
    await page.waitForSelector('#mfaMode:enabled');
    assert.equal(await page.inputValue('#mfaMorning'),'08:00','「不改了」回到存着的内容');
    assert.ok(await page.isHidden('#mfaSaveBar'));
    for (const mode of ['local','nas','auto']){
      await page.selectOption('#mfaMode',mode);
      await page.click('#mfaSave');
      await page.waitForSelector('#mfaRefresh:enabled');
      const sent=requests.at(-1);
      assert.equal(sent.settings.library_mode,mode);
      assert.equal(sent.source,mode==='local'?'local':'nas');
      assert.equal(sent.revision,mode==='local'?'local':'authorized');
    }
    await page.locator('#mfaMode').scrollIntoViewIfNeeded();
    if(process.env.MUSE_OUTPUT)await page.locator('#museSec-family .card').last().screenshot({path:path.join(process.env.MUSE_OUTPUT,'kb-mobile.png')});
    if(process.env.MUSE_OUTPUT)await page.locator('#museSec-family').screenshot({path:path.join(process.env.MUSE_OUTPUT,'family-admin.png')});
    assert.deepEqual(errors,[]);
    console.log('PASS admin tab, both times, no NAS, save, privacy controls');
  }finally{await page.close();}
}
// 「家里的资料」：没有那个文件夹时说清楚，点一下就能建，整理完自己更新
async function checkFolder(browser){
  const page=await browser.newPage({viewport:{width:1060,height:850}});
  const errors=[],sent=[];
  page.on('pageerror',e=>errors.push(e.message));
  page.setDefaultTimeout(4500);
  await page.clock.install();
  const src=fs.readFileSync(path.resolve(__dirname,'../device/admin/web/index.html'),'utf8');
  const setup="cur='muse';document.getElementById('app').hidden=false;document.querySelector('section[data-view=muse]').hidden=false;";
  const settings={library_mode:'auto',morning:'08:00',evening:'21:00',sections:['tasks'],library:true,folder:'知识库'};
  let index={missing:true,error:'NAS 里还没有「知识库」文件夹',at:1};
  await page.route('**/*',route=>{
    const url=new URL(route.request().url());
    if(url.pathname==='/admin/')return route.fulfill({contentType:'text/html',body:src.replace('\nbootSession();\n','\n'+setup+'\n')});
    if(url.pathname==='/admin/api/muse/family'){
      const r=route.request().postDataJSON();
      if(r){sent.push(r.action);index={queued:true};}
      return route.fulfill({json:{ok:true,nas_revision:'n',revision:'n',source:'nas',settings,index}});
    }
    if(url.pathname==='/admin/api/muse/storage')return route.fulfill({json:{ok:true,revision:'n',default:'nas',configured:true,nas:{host:'nas.local',port:445,share:'demo',folder:'muse'}}});
    return route.abort();
  });
  try{
    await page.goto('http://127.0.0.1:8097/admin/');
    await page.click('[data-msub=family]');
    await page.waitForSelector('#mfaMake:visible');
    assert.equal(await page.textContent('#mfaStatus'),'NAS 里还没有「知识库」文件夹。');
    for(const width of [1060,390]){
      await page.setViewportSize({width,height:850});
      await page.locator('#mfaMake').scrollIntoViewIfNeeded();
      assert.ok(await page.evaluate(()=>document.getElementById('museSec-family').scrollWidth<=document.getElementById('museSec-family').clientWidth+1));
      if(process.env.MUSE_OUTPUT)await page.locator('#museSec-family .card:has(#mfaMake)').screenshot({path:path.join(process.env.MUSE_OUTPUT,`kb-missing-${width}.png`)});
    }
    await page.fill('#mfaFolder','知识库/通知');
    assert.ok(await page.isHidden('#mfaMake'),'改了名字还没保存，先不给建');
    await page.fill('#mfaFolder','知识库');
    await page.click('#mfaMake');
    await page.waitForFunction(()=>document.getElementById('mfaStatus').textContent.includes('正在整理'));
    assert.deepEqual(sent,['make_folder']);
    assert.ok(await page.isHidden('#mfaMake'));
    index={count:2,at:Math.floor(Date.now()/1000)};
    await page.clock.runFor(10500);
    await page.waitForFunction(()=>document.getElementById('mfaStatus').textContent.startsWith('整理好 2 份'));
    assert.deepEqual(errors,[]);
    console.log('PASS admin missing folder: named, made with one tap, status updates by itself');
  }finally{await page.close();}
}

(async()=>{
  const browser=await pw[process.env.BROWSER||'webkit'].launch({executablePath:process.env.BROWSER_PATH||undefined});
  try{
    await checkAdmin(browser);
    await checkFolder(browser);
    for(const [width,height] of [[1280,800],[800,1280]])await check(browser,width,height);
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
