/* Local Muse family screen. The task store and all scheduling live on this device. */
(() => {
  'use strict';
  const by = id => document.getElementById(id);
  const parent = by('musePage'), entry = by('mfLaunch');
  if (!parent || !entry || typeof museApi !== 'function') return;
  const style = document.createElement('style');
  style.textContent = `
  #mfLaunch{color:var(--muse-ink);background:var(--muse-soft);white-space:nowrap}
  #mfLaunch[hidden],#mfPane[hidden],#mfPin[hidden],body.no-muse #mfPin,body.no-muse #mfPane{display:none!important}
  html[data-theme="light"] #mfPin{--muse-ink:#4a2a94;--muse-soft:#ede5fd}
  #mfPin{--muse-ink:#dccdff;--muse-soft:#292241;display:flex;flex:0 0 44px;min-width:0;width:100%;align-items:center;gap:10px;color:var(--t1);border-radius:15px;background:var(--muse-soft);font-size:18px;margin-top:5px;padding:0 13px}
  #mfPin span{overflow:hidden;white-space:nowrap;text-overflow:ellipsis;flex:1;text-align:left;font-weight:700}
  #mfPin small{font-size:16px;color:var(--t2);font-variant-numeric:tabular-nums;white-space:nowrap}
  #mfPin i{font-style:normal;font-weight:700;color:var(--muse-ink);flex:none;font-variant-numeric:tabular-nums}
  #mfPin svg{width:21px;height:21px;flex:none;stroke:var(--muse-ink);fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
  body:not(.no-muse) #calCard.mf-pinned .cal-week{margin:2px 0}
  body:not(.no-muse) #calCard.mf-pinned .cd b{font-size:20px;line-height:22px}
  body:not(.no-muse) #calCard.mf-pinned .cd small{font-size:15px;line-height:16px;margin-top:0}
  @media (max-height:740px){#calCard.mf-pinned .cal-grid{gap:0}body:not(.no-muse) #calCard.mf-pinned .cd b{font-size:18px;line-height:18px}}
  #mfPane{position:absolute;inset:0;z-index:10;background:var(--bg);color:var(--t1);display:flex;flex-direction:column;gap:14px;padding:18px 24px;font-size:20px}
  #mfPane *{box-sizing:border-box}
  #mfPane button,#mfPane input,#mfPane select{font:inherit;border-radius:15px;min-height:52px;padding:8px 18px;background:var(--ctl);color:var(--t1);max-width:100%}
  #mfPane button:active{background:var(--muse-line)}
  #mfPane button:disabled{opacity:.55}
  #mfPane button.hot,#mfPane button[aria-pressed=true]{background:var(--muse-soft);color:var(--muse-ink);box-shadow:inset 0 0 0 1px var(--muse-line)}
  #mfPane button.major{color:#fff;background:#6847cc;font-weight:650}
  #mfPane input,#mfPane select{min-width:0;max-width:100%;width:100%;border:1px solid var(--line);caret-color:var(--muse)}
  #mfPane .mfbar,#mfPane .mfactions,#mfPane .mfhead{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  #mfPane details {margin:18px 0 10px;overflow-wrap:anywhere}
  #mfPane summary {padding:12px 0;cursor:pointer;font-size:18px;color:var(--muse-ink)}
  #mfPane .mfbar{justify-content:space-between;flex:none}
  #mfPane .mfbar strong{font-size:25px;display:inline-flex;align-items:center;gap:10px}
  #mfPane .mfbar nav{display:flex;gap:9px;align-items:center}
  #mfPane .mfbar nav button{font-size:20px;font-weight:650}
  #mfPane #mfBody{flex:1;min-height:0;overflow:auto;overscroll-behavior:contain;touch-action:pan-y;padding-bottom:16px}
  #mfPane .mfgrid{display:grid;grid-template-columns:minmax(275px,31%) minmax(0,1fr);gap:18px;align-items:start}
  #mfPane .mfbox{background:var(--card);padding:22px;border-radius:22px;margin-bottom:14px;overflow-wrap:anywhere}
  #mfPane .mfhead{justify-content:space-between;margin:0 0 14px}
  #mfPane .mfhead b{font-size:24px;font-weight:700;line-height:1.35}
  #mfPane small,#mfPane .mfsub{font-size:17px;line-height:1.5;color:var(--t2)}
  #mfPane .mfsub{margin:6px 0 12px}
  #mfPane h3{font-size:20px;line-height:1.45;margin:16px 0 10px}
  #mfPane .mfselect{margin:0 0 9px;padding:14px 18px;text-align:left;width:100%;display:grid;gap:5px;overflow-wrap:anywhere}
  #mfPane .mfselect small{display:block}
  #mfPane .mfitems{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:18px 0}
  #mfPane .mfitem{display:flex;align-items:center;gap:13px;min-height:69px;text-align:left;overflow-wrap:anywhere}
  #mfPane .mfitem i{font-size:20px;width:29px;height:29px;display:grid;place-items:center;border-radius:9px;border:2px solid var(--t3);font-style:normal;flex:none}
  #mfPane .mfitem[aria-pressed=true]{box-shadow:none;background:var(--ctl);color:var(--t2)}
  #mfPane .mfitem[aria-pressed=true] i{background:var(--ok);color:#09291e;border-color:transparent}
  html[data-theme="light"] #mfPane .mfitem[aria-pressed=true] i{color:#fff}
  html[data-home-theme="vista"] #mfPane .mfbox{box-shadow:var(--vs-edge)}
  html.tskb-open #mfPane{padding-bottom:calc(var(--tskb-height,316px) + 12px)}
  #mfPane .mfitem[aria-pressed=true] span{text-decoration:line-through}
  #mfPane .mfprogress{height:8px;background:var(--ctl);border-radius:9px;overflow:hidden;margin:15px 0}
  #mfPane .mfprogress i{height:100%;display:block;background:var(--ok);border-radius:inherit}
  #mfPane .mfactions{margin:12px 0 0}
  #mfPane .mfactions input{flex:1 1 200px}
  #mfPane .mfactions button{font-size:18px}
  #mfPane form label{display:block;margin-bottom:15px;font-size:18px;color:var(--t2)}
  #mfPane form label input{display:block;margin-top:7px}
  #mfPane .mfquote{white-space:pre-wrap;line-height:1.7;border-left:4px solid var(--muse);margin:12px 0;padding:2px 0 2px 14px;overflow-wrap:anywhere}
  #mfPane .mfline{font-size:21px;line-height:1.5;padding:14px 0;border-top:1px solid var(--line);white-space:pre-wrap}
  #mfPane .mflink{color:var(--muse-ink);background:var(--muse-soft)}
  #mfPane #mfMsg{font-size:17px;line-height:1.4;color:var(--muse-ink);flex:none;overflow-wrap:anywhere}
  #mfPane #mfMsg:empty{display:none}
  @media (max-width:960px){
    #mfPane{padding:14px 16px;gap:12px}
    #mfPane .mfbar strong{display:none}
    #mfPane .mfbar button{padding:7px 14px}
    #mfPane .mfgrid{grid-template-columns:minmax(0,1fr)}
    #mfPane .mfmenu{display:flex;flex-wrap:wrap;align-items:center;gap:10px}
    #mfPane .mfmenu .mfselect{width:auto;flex:1 1 200px;margin:0;max-width:100%}
    #mfPane .mfmenu h3{flex-basis:100%;margin:0}
    #musePage .ms-head .ms-ttl{font-size:19px}
    #musePage .ms-head .ms-conn{max-width:160px}
    #musePage .ms-head #museClock{display:none}
  }
  @media(max-width:650px){#mfPane .mfitems{grid-template-columns:1fr}#mfPane .mfbar nav button{font-size:16px;padding:8px}}
  `;
  document.head.appendChild(style);
  const pane=document.createElement('div');
  pane.id='mfPane'; pane.hidden=true;
  pane.setAttribute('role','dialog'); pane.setAttribute('aria-label','Muse 家庭助手');
  pane.innerHTML=`<div class="mfbar"><button data-do="back">‹ 返回</button><strong><i class="ms-mark"></i>家庭助手</strong>
    <nav><button data-do="tasks">任务卡</button><button data-do="files">收件箱</button><button data-do="library">知识库</button><button data-do="digest">早晚报</button></nav>
    <button data-do="refresh">刷新</button></div><div id="mfMsg" role="status"></div><div id="mfBody"></div>`;
  parent.appendChild(pane);
  const pin=document.createElement('button');
  pin.id='mfPin'; pin.hidden=true; pin.type='button';
  pin.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="5"/><path d="m7 12 3 3 7-7"/></svg><span></span><small></small><i></i>';
  const calendar=by('calCard');
  calendar?.appendChild(pin);
  function showPin(on){
    pin.hidden=!on;
    calendar?.classList.toggle('mf-pinned',on);
  }
  entry.hidden=false;
  const body=by('mfBody'), msg=by('mfMsg');
  const api=p=>museApi('/api/home/muse/family',p,59000);
  let saving=0;
  const save=async p=>{saving++;try{return await api(p);}finally{saving--;}};

  const button=(action,label,cls='',id='')=>`<button type="button" class="${cls}" data-do="${action}" data-id="${esc(id)}">${esc(label)}</button>`;
  const field=(key,label,value='',cap=60,placeholder='')=>`<label>${esc(label)}<input type="text" name="${key}" data-kb-lang="zh" autocomplete="off" maxlength="${cap}" value="${esc(value)}" placeholder="${esc(placeholder)}"></label>`;
  const key=()=>window.crypto?.randomUUID?.()||Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);
  const count=t=>t.items.filter(i=>i.done).length;
  const status=t=>t.state==='done'?'已完成':t.state==='cancelled'?'已取消':t.pinned?'已置顶':'进行中';
  const short=t=>status(t)+' · '+count(t)+' / '+t.items.length+(t.due?' · '+t.due.slice(5):'');
  let data=null,tab='tasks',selected='',view='',busy=false,version=0,slot='morning',query='',hits=[],info={},preview=null,draft=null;
  const current=()=>data?.tasks.find(t=>t.id===selected);
  async function pinned(){
    if (!pluginOn('muse')) {showPin(false);return;}
    try {
      const row=(await api({action:'pin'})).pin;
      showPin(!!row && pluginOn('muse'));
      if(row){
        pin.dataset.id=row.id;
        pin.querySelector('span').textContent=row.title;
        pin.querySelector('small').textContent=row.due?row.due.slice(5)+' 截止':'';
        pin.lastChild.textContent='还差 '+(row.total-row.done)+' 项';
        pin.setAttribute('aria-label',row.title+'，已完成 '+row.done+' 项，共 '+row.total+' 项');
      }
    } catch(_){showPin(false);}
  }
  function taskScreen(){
    const tasks=data.tasks, t=current();
    const menu=tasks.map(x=>button('pick',x.title,'mfselect'+(x===t?' hot':''),x.id)
      .replace('</button>',`<small>${esc(short(x))}</small></button>`)).join('');
    let card='';
    if(view==='edit'||view==='new'||view==='draft'){
      const edit=view==='edit'&&t;
      const doc=view==='draft'&&draft;
      const opens=tasks.filter(x=>x.state==='open' && x.items.length<32);
      card=`<form data-form="edit">
        <div class="mfhead"><b>${doc?'确认任务草稿':edit?'编辑任务':'新建清单'}</b></div>
        ${doc?`<div class="mfsub">${esc(doc.file)} · 第 ${doc.page} ${doc.unit}</div>
          <p class="mfquote">${esc(doc.text)}</p>
          <label>保存到<select name="target"><option value="">新建任务卡</option>${opens.map(x=>`<option value="${esc(x.id)}">追加到 · ${esc(x.title)}</option>`).join('')}</select></label>`:''}
        <div class="mfmeta">${field('title','任务名称',edit?t.title:doc?doc.file.split('/').pop().replace(/\.[^.]+$/,'').slice(0,60):'')}
        ${field('who','负责人（可选）',edit?t.who:'',25)}
        ${field('due','截止时间（可选）',edit?t.due:'',16,'YYYY-MM-DD HH:MM')}</div>
        ${edit?'':field('items','待办条目，用逗号或顿号分隔',doc?doc.text.slice(0,72):'',800,'水壶、雨衣、学生证')}
        <div class="mfactions"><button type="submit" class="major">${doc?'确认加入':'保存'}</button>${button('dismiss','取消')}</div></form>`;
    }else if(t){
      const active=t.state==='open', can=data.editable;
      const controls=!can?'':view==='cancel'?button('cancelNow','确认取消这张清单','hot')+button('dismiss','保留'):
        active?button('edit','编辑')+button('togglePin',t.pinned?'取消置顶':'置顶')+button('snooze','15 分钟后提醒')+button('cancel','取消任务'):
        button('restore',t.state==='done'?'重新开始':'恢复任务','hot');
      card=`<div class="mfhead"><b>${esc(t.title)}</b><span>${count(t)} / ${t.items.length}</span></div>
        <div class="mfsub">${esc([status(t),t.who,t.due&&'截止 '+t.due,t.snooze?'提醒 '+new Date(t.snooze*1000).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'}):''].filter(Boolean).join(' · '))}</div>
        <div class="mfprogress"><i style="width:${100*count(t)/t.items.length}%"></i></div>
        <div class="mfitems">${t.items.map(i=>`<button type="button" data-do="check" data-id="${esc(i.id)}" class="mfitem" aria-pressed="${i.done}" ${!can||t.state==='cancelled'?'disabled':''}><i>${i.done?'✓':''}</i><span>${esc(i.text)}</span></button>`).join('')}</div>
        ${active&&can&&t.items.length<32?`<form class="mfactions" data-form="append"><input name="items" maxlength="72" data-kb-lang="zh" placeholder="添加一件事"><button class="hot" type="submit">追加</button></form>`:''}
        <div class="mfactions">${controls}</div>`;
    }else{
      card=`<div class="mfhead"><b>今天要做什么？</b></div>
        <p class="mfsub">可以在这里新建清单，或对手机 Muse 说「给这台联想屏建一张出门清单，带上水壶、雨衣和学生证」。</p>`;
    }
    return `<div class="mfgrid"><div class="mfmenu">${data.editable?button('new','＋ 新建任务','major'):''}
      <h3>待办与最近记录</h3>${menu||'<small>还没有任务</small>'}</div>
      <div><div class="mfbox">${card}</div>
      <div class="mfsub">${!data.editable?'家庭管理权限已关闭':data.report?'进度回传已开启':'进度保存在本屏'}${data.waiting?' · '+data.waiting+' 条待发送':''}</div></div></div>`;
  }
  function libraryScreen(){
    if(!data.library) return `<div class="mfbox"><div class="mfhead"><b>启用私人知识库</b></div>
      <div class="mfsub">在后台打开「Muse 云电脑 → 家庭与文件」，打开「家里的资料」，选好位置和文件夹，再到「权限」里允许「看文件」。没有 NAS 就只查本机的资料。</div></div>`;
    const meta=data.info||{};
    const source=(data.library_mode==='auto'?'自动 · ':'')+(data.library_source==='nas'?'本屏 NAS':'本机工作区');
    const note=meta.queued?'待更新索引':meta.error||('已索引 '+(info.count??meta.count??0)+' 份'+((info.partial||meta.partial)?' · 已达上限':'')+
      (meta.at?' · '+new Date(meta.at*1000).toLocaleString('zh-CN'):'')+(meta.ignored?' · 部分文件未完整读取':''));
    return `<div class="mfbox"><div class="mfhead"><b>搜索私人资料</b>${button('scan','更新索引')}</div>
      <small id="mfLibMeta">${esc(source)} · ${esc(note)}</small>
      <form class="mfactions" data-form="search"><input type="text" name="query" data-kb-lang="zh" maxlength="100" placeholder="输入关键词，如集合、保修、发票" value="${esc(query)}"><button type="submit" class="major">搜索</button></form></div>
      ${hits.length?hits.map((r,i)=>`<section class="mfbox"><div class="mfhead"><b>${esc(r.file.split('/').pop())}</b><span>第 ${r.page} ${r.unit}</span></div>
      <small>${esc(r.file)}${r.modified?' · '+new Date(r.modified*1000).toLocaleDateString('zh-CN'):''}${r.partial?' · 部分索引':''}</small>
      <div class="mfquote">${esc(r.text)}</div><div class="mfactions">${button('source','核对原文','',i)}${data.editable?button('draft','生成任务草稿','mflink',i):''}</div></section>`).join(''):
        `<div class="mfsub">${query?'没有找到对应原文，请换一个关键词。':'支持文字版 PDF、TXT、MD、CSV 和 LOG。搜索只返回能核对的原文。'}</div>`}`;
  }
  let files=[],fileId='',choice='';
  const fileStatus={pending:'待核对',task:'已加入任务',remind:'已设提醒',save:'已保存'};
  function filesScreen(){
    const f=files.find(x=>x.id===fileId)||files[0];
    if(!f)return '<div class="mfbox"><div class="mfhead"><b>智能文件收件箱</b></div><p>在手机 Muse 里说「把这份学校通知发到联想屏的智能收件箱，识别并归档」。</p><p class="mfsub">支持图片、PDF 和文字通知。原件存入本屏所选位置，确认后才会加入任务或设置提醒。</p></div>';
    fileId=f.id;
    const pending=f.state==='pending', editing=pending&&choice&&choice!=='save'&&data.editable;
    const title=f.title.slice(0,60), items=f.items.join('、');
    const menu=files.map(r=>button('file',r.title+' · '+fileStatus[r.state],'mfselect'+(r.id===fileId?' hot':''),r.id)).join('');
    const confirm=editing?`<form data-form="receipt">
      <div class="mfmeta">${field('title',choice==='remind'?'提醒名称':'任务名称',title)}
      ${field('due',choice==='remind'?'提醒时间 · 本屏当地时间':'截止时间（可选）',f.due,16,'YYYY-MM-DD HH:MM')}</div>
      ${field('items','条目（用顿号分隔，可改）',items || f.place || title,1200)}
      <div class="mfactions"><button class="major" type="submit">${choice==='remind'?'确认提醒':'确认加入'}</button>${button('fileCancel','返回核对')}</div></form>`:
      `<div class="mfactions">${pending?((data.editable?button('fileTask','加入任务','major')+button('fileRemind','设置提醒'):'')+button('fileSave','仅保存')):
        (f.task_id?button('fileGo','查看任务','major'):'')}</div>`;
    return `<div class="mfgrid"><div class="mfmenu"><h3>最近收件 · ${files.length}</h3>${menu}</div>
      <section class="mfbox"><div class="mfhead"><b>${esc(f.title)}</b><span>${fileStatus[f.state]}</span></div>
      <div class="mfsub">${esc(f.category)} · ${esc(f.at.slice(5,16).replace('T',' '))} · ${esc(f.method)}</div>
      ${[f.due&&'时间 · '+f.due,f.place&&'地点 · '+f.place,items&&'准备 · '+items].filter(Boolean).map(x=>'<div class="mfline">'+esc(x)+'</div>').join('')}
      ${pending?'<div class="mfsub">请对照原件核对。没有明确的未来时间时，请手动填写。</div>':''}
      ${confirm}
      <details><summary>查看文字摘录</summary><div class="mfquote">${esc(f.excerpt||'未识别到文字')}</div></details>
      <div class="mfsub">原件 · ${f.source==='nas'?'NAS':'本机'} / ${esc(f.path)}</div></section></div>`;
  }
  async function acceptFile(mode,fields={}){
    const v=version;
    const result=await save({action:'confirm_file',mode,id:fileId,...fields});
    if(v!==version)return;
    choice='';
    msg.textContent=fileStatus[result.state]||'已处理';
    if(result.task_id){selected=result.task_id;tab='tasks';}
    await reload();
    pinned();
  }
  window.openMuseReceipt=aid=>{
    const m=/^mi_(task|remind|save)_([0-9a-f]{16})$/.exec(aid);
    if(!m||!pluginOn('muse'))return false;
    if(!mpMuseOpen())openMusePage();
    version++;busy=false;data=null;files=[];hits=[];draft=null;query='';view='';
    fileId=m[2];choice=m[1];tab='files';pane.hidden=false;body.textContent='正在读取收件箱…';
    run(async()=>{
      const v=version, requested=fileId;
      await reload();
      if(v!==version)return;
      if(!files.some(f=>f.id===requested)){
        choice='';msg.textContent='记录已过期或资料位置已变化';display();return;
      }
      if(choice==='save')await acceptFile('save');
    });
    return true;
  };
  function digestScreen(){
    const history=data.editions||[], d=preview||history[0];
    const controls=['morning','evening'].map((k,n)=>button(k,(n?'晚报 ':'晨报 ')+(data.times[k]||'未开启')+' · 预览','mfselect'+(preview&&slot===k?' hot':''))).join('');
    return `<div class="mfgrid"><div class="mfmenu">${controls}<h3>最近简报</h3>
      ${history.map((h,i)=>button('archive',h.at.slice(5,16).replace('T',' ')+' '+(h.slot==='morning'?'晨报':'晚报'),'mfselect'+(d===h?' hot':''),i)).join('')||'<small>还没有定时简报</small>'}</div>
      <div class="mfbox">${d?`<div class="mfhead"><b>${esc(d.title)}</b><small>${history.includes(d)?'历史记录':'实时预览 · 不推送'}</small></div>
      <div class="mfsub">${esc(d.at.slice(0,16).replace('T',' '))} · 按本屏时间</div>
      ${d.lines.map(x=>`<div class="mfline">${esc(x)}</div>`).join('')}
      <div class="mfactions">${button('tasks','查看当前任务','hot')}</div>`:
      '<div class="mfhead"><b>晨报和晚报</b></div><p>选择晨报或晚报，即可提前查看本屏的简报内容。</p>'}
      <div class="mfsub">时间、内容和推送，在后台的「Muse 云电脑 → 家庭与文件」里设置。</div></div></div>`;
  }
  function display(keep=false){
    if(pane.hidden||!data)return;
    if(!current()) selected=data.tasks[0]?.id||'';
    pane.querySelectorAll('nav button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.do===tab)));
    const y=keep?body.scrollTop:0;
    body.innerHTML=(tab==='files'?filesScreen():tab==='library'?libraryScreen():tab==='digest'?digestScreen():taskScreen());
    body.scrollTop=y;
  }
  async function reload(){
    const v=version;
    const result=await api({action:'list',history:true});
    if(v!==version)return;
    if(tab==='files'){
      const r=await api({action:'receipts'});
      if(v!==version)return;
      files=r.receipts||[];
      if(fileId&&!files.some(f=>f.id===fileId))choice='';
    }
    if(v!==version)return;
    if(!result.library || data?.library_scope!==result.library_scope){
      hits=[];draft=null;query='';info={};
      if(view==='draft')view='';
    }
    data=result;
    display(true);
  }
  function close(){
    if(pane.hidden)return;
    if(pane.contains(document.activeElement)) document.activeElement.blur();
    files=[];fileId='';choice='';
    version++; pane.hidden=true; by('mfBody').innerHTML=''; hits=[]; data=null; draft=null; info={}; query='';
    view=''; preview=null; msg.textContent=''; busy=false;
    if(typeof hideMuseKeyboard==='function') hideMuseKeyboard();
    pinned();
  }
  window.closeMuseFamily=close;
  async function run(fn){
    if(busy)return;
    busy=true;
    const v=version;
    msg.textContent='';
    try {await fn();}
    catch(e){if(v===version){
      if(/已被修改/.test(e.message)){view='';await reload().catch(()=>{});}
      msg.textContent=e.message||'操作未完成';
    }}finally{if(v===version)busy=false;}
  }
  function open(id=''){
    if (!pluginOn('muse'))return;
    if(!mpMuseOpen())openMusePage();
    selected=id;tab='tasks';view='';pane.hidden=false;body.textContent='读取中…';
    run(reload);
  }
  pin.onclick=e=>{e.preventDefault();e.stopPropagation();open(pin.dataset.id);};
  entry.onclick=()=>open();
  // Retrying a form after a lost response must not create another task.
  const submissions=new WeakMap();
  async function change(action,args={},t=current(),form=null){
    const v=version;
    const payload={action,...args};
    if(action!=='create')Object.assign(payload,{id:t.id,version:t.version});
    const signature=JSON.stringify(payload);
    const last=form&&submissions.get(form);
    payload.request_id=last?.signature===signature?last.id:key();
    if(form)submissions.set(form,{signature,id:payload.request_id});
    const res=await save(payload);
    if(v!==version)return;
    selected=res.task.id;view='';draft=null;tab='tasks';
    await reload();
    pinned();
  }

  async function find(p) {
    const v=version;
    msg.textContent='正在核对资料源…';
    hits=[];display();
    const res=await api(p);
    if(v!==version)return;
    msg.textContent='';
    hits=res.hits||[]; info=res.info||{};
    if(data&&res.info) data.info={...(data.info||{}),...res.info};
    display();
  }
  pane.addEventListener('change',e=>{
    if(e.target.name==='target') pane.querySelector('.mfmeta').hidden=!!e.target.value;
  });
  pane.addEventListener('submit',e=>{
    e.preventDefault();
    window.ThinkSmartKeyboard?.commit?.();
    const form=e.target, values=Object.fromEntries(new FormData(form));
    run(async()=>{
      if(form.dataset.form==='search'){
        query=values.query.trim();
        if(!query) throw Error('请输入关键词');
        return find({action:'search',query});
      }
      const items=(values.items||'').split(/[，,、]/).map(x=>x.trim()).filter(Boolean);
      if(form.dataset.form==='receipt')return acceptFile(choice,{title:values.title.trim(),due:values.due.trim(),items});
      if(form.dataset.form==='append')return change('append',{items},current(),form);
      if(values.target)return change('append',{items},data.tasks.find(t=>t.id===values.target),form);
      const args={title:values.title.trim(),who:values.who.trim(),due:values.due.trim()};
      return view==='edit'?change('update',args,current(),form):change('create',{...args,items},null,form);
    });
  });
  pane.addEventListener('click',e=>{
    const b=e.target.closest('button[data-do]');
    if(!b)return;
    const a=b.dataset.do,id=b.dataset.id;
    if(a==='back'){close();return;}
    // Another tab need not wait for a slow index or NAS read. A save still finishes first.
    if(busy&&!saving&&['tasks','library','files','digest'].includes(a)){version++;busy=false;}
    run(async()=>{
      const t=current(),v=version;
      if(a==='file'){fileId=id;choice='';}
      if(a==='fileTask')choice='task';
      if(a==='fileRemind')choice='remind';
      if(a==='fileCancel')choice='';
      if(a==='fileSave')return acceptFile('save');
      if(a==='fileGo'){selected=files.find(x=>x.id===fileId)?.task_id;tab='tasks';return reload();}
      if(['tasks','library','files','digest'].includes(a)){
        fileId='';files=[];choice='';
        tab=a;view='';preview=null;draft=null;body.scrollTop=0;
        if(tab==='library'){hits=[];query='';info={};}
        return reload();
      }
      if(a==='refresh'){choice='';hits=[];view='';preview=null;return reload();}
      if(a==='pick'){selected=id;view='';}
      if(a==='new'||a==='edit'||a==='cancel')view=a;
      if(a==='dismiss'){view='';draft=null;}
      if(a==='cancelNow'){if(!t)return;return change('cancel');}
      if(a==='restore'){if(!t)return;return change('restore');}
      if(a==='togglePin'){if(!t)return;return change('update',{pinned:!t.pinned});}
      if(a==='snooze'){if(!t)return;return change('snooze',{minutes:15});}
      if(a==='check'){if(!t)return;const it=t.items.find(i=>i.id===id);if(!it)return;return change('set',{item_id:id,done:!it.done});}
      if(a==='archive')preview=data.editions[Number(id)];
      if(a==='morning'||a==='evening'){
        slot=a;msg.textContent='正在生成本地预览…';
        const result=await api({action:'brief',slot});
        if(v!==version)return;
        preview=result.edition;msg.textContent='';
      }
      if(a==='scan'){
        query='';hits=[];msg.textContent='正在更新资料索引…';
        await api({action:'refresh'});
        if(v!==version)return;
        msg.textContent='已更新';info={};return reload();
      }
      if(a==='source'){
        const r=hits[Number(id)];
        if(!r)return;
        return find({action:'source',tag:r.tag,page:r.page});
      }
      if(a==='draft'){
        const r=hits[Number(id)];
        if(!r)return;
        draft=r;tab='tasks';view='draft';
      }
      display();
      if(window.innerWidth<=960&&['pick','file','archive','morning','evening','new','edit','draft'].includes(a)){
        body.querySelector('.mfbox')?.scrollIntoView?.({behavior:'smooth',block:'nearest'});
      }
    });
  });
  document.addEventListener('keydown',e=>{
    if(e.key==='Escape'&&!pane.hidden){e.preventDefault();e.stopImmediatePropagation();close();}
  },true);
  const refreshVisible=async()=>{
    if(!pluginOn('muse')){showPin(false);close();return;}
    if(document.hidden||document.body.classList.contains('paused'))return;
    if(pane.hidden){
      if(calendar&&calendar.offsetParent!==null)return pinned();
      return;
    }
    if(!busy && !view && !pane.contains(document.activeElement?.closest('input,select'))){
      if(tab==='tasks'){
        if(!pane.querySelector('[data-form=append] [name=items]')?.value)await run(reload);
      }else if(tab==='files'&&!choice&&!pane.querySelector('details[open]'))await run(reload);
      else if(tab==='library'&&data?.library){
        const v=version;
        const latest=await api({action:'list',history:true}).catch(()=>null);
        if(!latest||v!==version||tab!=='library'||!data)return;
        if(!latest.library||latest.library_scope!==data.library_scope){
          hits=[];info={};query='';data=latest;display();
        }else{
          data=latest;
          const metaEl=by('mfLibMeta');
          if(metaEl){
            const meta=data.info||{};
            const source=(data.library_mode==='auto'?'自动 · ':'')+(data.library_source==='nas'?'本屏 NAS':'本机工作区');
            const note=meta.queued?'待更新索引':meta.error||('已索引 '+(info.count??meta.count??0)+' 份'+((info.partial||meta.partial)?' · 已达上限':'')+
              (meta.at?' · '+new Date(meta.at*1000).toLocaleString('zh-CN'):'')+(meta.ignored?' · 部分文件未完整读取':''));
            metaEl.textContent=source+' · '+note;
          }
        }
      }
    }
  };
  setTimeout(refreshVisible,4200);
  setInterval(refreshVisible,15000);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden) refreshVisible();});
})();
