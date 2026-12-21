/**
 * In-chat view for Echo Swarm tool results (MCP Apps, `text/html;profile=mcp-app`).
 *
 * One self-contained document: no external scripts, styles, fonts or network calls. It speaks the MCP Apps
 * postMessage protocol (ui/initialize -> tool-input -> tool-result) and renders whatever Swarm tool produced
 * the result: council turns per model, skipped seats and insights (swarm_convene); the Maximalist fused
 * answer, confidence, findings per model, preserved dissent, unresolved items, evidence and provenance; the
 * Brain / Trinity answer with every voice and decision field; and a structured explorer for anything else.
 *
 * All model text is inserted with textContent, never as HTML. The script uses no template literals so this
 * file can hold it inside String.raw without escaping.
 */
export const COUNCIL_VIEW_HTML = String.raw`<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Echo Swarm</title>
<style>
:root{color-scheme:light dark;
--bg:var(--color-background-primary,light-dark(#ffffff,#16161a));
--bg2:var(--color-background-secondary,light-dark(#f4f4f6,#1f1f25));
--ink:var(--color-text-primary,light-dark(#18181b,#f4f4f5));
--soft:var(--color-text-secondary,light-dark(#5b5b66,#a1a1aa));
--line:var(--color-border-primary,light-dark(#e4e4e7,#2e2e36));
--ok:light-dark(#15803d,#4ade80);--bad:light-dark(#b91c1c,#f87171);--warn:light-dark(#b45309,#fbbf24);--acc:light-dark(#4338ca,#a5b4fc);
--font:var(--font-sans,system-ui,-apple-system,"Segoe UI",sans-serif);--mono:var(--font-mono,ui-monospace,Consolas,monospace)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 var(--font)}
main{padding:14px 16px 16px;display:grid;gap:14px}
h1{font-size:16px;margin:0;font-weight:650}
h2{font-size:13px;margin:0 0 8px;font-weight:650;color:var(--soft);text-transform:uppercase;letter-spacing:.04em}
.top{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;justify-content:space-between}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{font-size:12px;padding:2px 8px;border-radius:999px;background:var(--bg2);border:1px solid var(--line);color:var(--soft);white-space:nowrap}
.chip.ok{color:var(--ok)}.chip.bad{color:var(--bad)}.chip.warn{color:var(--warn)}
.task{color:var(--soft);font-size:13px;white-space:pre-wrap;max-height:4.5em;overflow:hidden}
.answer{background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:12px 14px;white-space:pre-wrap;overflow-wrap:anywhere}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:10px}
.card{border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:var(--bg);min-width:0}
.card.failed{border-color:color-mix(in srgb,var(--bad) 45%,var(--line))}
.card .hd{display:flex;gap:6px;align-items:center;justify-content:space-between;margin-bottom:6px}
.card .nm{font-weight:650;overflow-wrap:anywhere}
.card .meta{font-size:12px;color:var(--soft)}
.txt{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px}
.txt.clip{max-height:11em;overflow:hidden;-webkit-mask-image:linear-gradient(#000 70%,transparent)}
.err{color:var(--bad);font-size:13px;white-space:pre-wrap;overflow-wrap:anywhere}
button{font:inherit;font-size:12px;color:var(--acc);background:none;border:1px solid var(--line);border-radius:6px;padding:3px 8px;cursor:pointer}
button:hover{background:var(--bg2)}
.bar{height:6px;border-radius:3px;background:var(--bg2);overflow:hidden;min-width:80px}
.bar i{display:block;height:100%;background:var(--acc)}
ul.plain{margin:0;padding-left:18px}
details{border:1px solid var(--line);border-radius:10px;padding:8px 12px}
summary{cursor:pointer;color:var(--soft);font-weight:600}
dl{margin:6px 0 0;display:grid;grid-template-columns:minmax(90px,max-content) 1fr;gap:4px 12px;font-size:13px}
dt{color:var(--soft);overflow-wrap:anywhere}dd{margin:0;white-space:pre-wrap;overflow-wrap:anywhere}
pre{margin:6px 0 0;font:12px/1.45 var(--mono);white-space:pre-wrap;overflow-wrap:anywhere;max-height:360px;overflow:auto}
.empty{color:var(--soft)}
.tabs{display:flex;gap:6px;flex-wrap:wrap}
.tabs button[aria-pressed=true]{background:var(--bg2);color:var(--ink)}
</style>
</head>
<body>
<main id="app"><p class="empty">Waiting for the swarm result…</p></main>
<script>
(function(){
  var app=document.getElementById("app");
  var nextId=1, pending={}, toolName="", toolInput=null, lastResult=null;

  function send(msg){ window.parent.postMessage(msg,"*"); }
  function request(method,params){
    var id=nextId++; send({jsonrpc:"2.0",id:id,method:method,params:params||{}});
    return new Promise(function(resolve,reject){ pending[id]={resolve:resolve,reject:reject}; });
  }
  function notify(method,params){ send({jsonrpc:"2.0",method:method,params:params||{}}); }

  function el(tag,cls,text){ var n=document.createElement(tag); if(cls) n.className=cls; if(text!==undefined&&text!==null) n.textContent=String(text); return n; }
  function add(parent){ for(var i=1;i<arguments.length;i++){ if(arguments[i]) parent.appendChild(arguments[i]); } return parent; }
  function chip(text,kind){ return el("span","chip"+(kind?" "+kind:""),text); }
  function num(v){ return typeof v==="number"&&isFinite(v); }
  function pct(v){ return Math.round(Math.max(0,Math.min(1,v))*100)+"%"; }
  function meter(v){ var b=el("div","bar"); var i=el("i"); i.style.width=pct(v); b.appendChild(i); b.title="confidence "+pct(v); return b; }
  function str(v){ return typeof v==="string"?v:(v===null||v===undefined?"":(typeof v==="object"?JSON.stringify(v,null,2):String(v))); }

  function longText(text){
    var wrap=el("div"); var t=el("div","txt",text); wrap.appendChild(t);
    if(text.length>700){ t.classList.add("clip"); var b=el("button",null,"Show all");
      b.onclick=function(){ var clipped=t.classList.toggle("clip"); b.textContent=clipped?"Show all":"Show less"; resize(); };
      wrap.appendChild(b); }
    return wrap;
  }
  function section(title){ var s=el("section"); s.appendChild(el("h2",null,title)); return s; }
  function rawToggle(obj){
    var d=el("details"); d.appendChild(el("summary",null,"Raw result"));
    d.appendChild(el("pre",null,JSON.stringify(obj,null,2))); d.addEventListener("toggle",resize); return d;
  }

  // ----- generic explorer: shows every field of any result -----
  var TITLE_KEYS=["name","model","modelId","voice","role","seat_id","agent","id","title","claim"];
  var TEXT_KEYS=["content","output","raw_output","text","analysis","answer","response","claim","body","reason","summary","final"];
  function titleOf(o,i){ for(var k=0;k<TITLE_KEYS.length;k++){ var v=o[TITLE_KEYS[k]]; if(typeof v==="string"&&v&&v.length<120) return v; } return "#"+(i+1); }
  function textOf(o){ for(var k=0;k<TEXT_KEYS.length;k++){ var v=o[TEXT_KEYS[k]]; if(typeof v==="string"&&v.trim()) return {key:TEXT_KEYS[k],text:v}; } return null; }
  function explore(value,depth){
    depth=depth||0;
    if(value===null||value===undefined) return el("span","empty","—");
    if(typeof value!=="object") return longText(str(value));
    if(depth>5) return el("pre",null,JSON.stringify(value,null,2));
    if(Array.isArray(value)){
      if(!value.length) return el("span","empty","none");
      if(value.every(function(v){return typeof v!=="object"||v===null;})){
        var ul=el("ul","plain"); value.forEach(function(v){ ul.appendChild(el("li",null,str(v))); }); return ul; }
      var g=el("div","grid");
      value.forEach(function(item,i){
        if(typeof item!=="object"||item===null){ g.appendChild(add(el("div","card"),el("div","txt",str(item)))); return; }
        var c=el("div","card"+(item.error?" failed":"")); var hd=add(el("div","hd"),el("span","nm",titleOf(item,i)));
        if(num(item.confidence)) hd.appendChild(meter(item.confidence));
        c.appendChild(hd); var t=textOf(item); if(t) c.appendChild(longText(t.text));
        if(item.error) c.appendChild(el("div","err",str(item.error)));
        var rest={}; var any=false;
        Object.keys(item).forEach(function(k){ if(t&&k===t.key) return; if(k==="error"||k==="confidence"||(TITLE_KEYS.indexOf(k)>=0&&item[k]===titleOf(item,i))) return; rest[k]=item[k]; any=true; });
        if(any) c.appendChild(fields(rest,depth+1));
        g.appendChild(c);
      });
      return g;
    }
    return fields(value,depth);
  }
  function fields(obj,depth){
    var dl=el("dl");
    Object.keys(obj).forEach(function(k){
      var v=obj[k]; dl.appendChild(el("dt",null,k)); var dd=el("dd");
      if(v!==null&&typeof v==="object"&&depth<5){ var d=el("details"); d.appendChild(el("summary",null,Array.isArray(v)?(v.length+" item"+(v.length===1?"":"s")):"open")); d.appendChild(explore(v,depth+1)); d.addEventListener("toggle",resize); dd.appendChild(d); }
      else dd.textContent=str(v);
      dl.appendChild(dd);
    });
    return dl;
  }

  // ----- header -----
  function header(title,chips){
    var top=add(el("div","top"),el("h1",null,title)); var c=el("div","chips"); (chips||[]).forEach(function(x){ if(x) c.appendChild(x); }); top.appendChild(c);
    var frag=document.createDocumentFragment(); frag.appendChild(top);
    var task=toolInput&&(toolInput.task||toolInput.objective||toolInput.question||toolInput.prompt);
    if(typeof task==="string"&&task.trim()) frag.appendChild(el("div","task",task.trim()));
    return frag;
  }

  // ----- swarm_convene / swarm_brief: one card per model -----
  function renderCouncil(sc){
    var turns=sc.turns||[], skipped=sc.skipped||[], insights=sc.insights||[];
    var okCount=turns.filter(function(t){ return !t.error&&str(t.content).trim(); }).length;
    var failed=turns.length-okCount+skipped.length;
    app.appendChild(header("Swarm council",[chip(sc.purpose||"council"),sc.mode?chip(sc.mode):null,chip(okCount+" contributed","ok"),failed?chip(failed+" failed or skipped","bad"):null]));
    if(sc.error) app.appendChild(el("div","err",sc.error));
    var byPhase={}, order=[];
    turns.forEach(function(t){ var p=t.phase||"responses"; if(!byPhase[p]){ byPhase[p]=[]; order.push(p);} byPhase[p].push(t); });
    var tabs=null, panes={};
    if(order.length>1){ tabs=el("div","tabs"); }
    order.forEach(function(p,ix){
      var s=section(order.length>1?("Phase: "+p):"Model outputs"), g=el("div","grid");
      byPhase[p].forEach(function(t){
        var c=el("div","card"+(t.error?" failed":"")), hd=el("div","hd");
        hd.appendChild(el("span","nm",t.model||t.modelId||"model"));
        hd.appendChild(chip(t.error?"failed":"ok",t.error?"bad":"ok"));
        c.appendChild(hd);
        var meta=[]; if(t.model&&t.modelId&&t.model!==t.modelId) meta.push(t.modelId);
        if(t.usage){ ["inputTokens","outputTokens","totalTokens"].forEach(function(k){ if(num(t.usage[k])) meta.push(k.replace("Tokens"," tokens")+" "+t.usage[k]); }); }
        if(meta.length) c.appendChild(el("div","meta",meta.join(" · ")));
        if(str(t.content).trim()) c.appendChild(longText(str(t.content)));
        if(t.error) c.appendChild(el("div","err",t.error));
        g.appendChild(c);
      });
      s.appendChild(g); panes[p]=s;
      if(tabs){ var b=el("button",null,p); b.setAttribute("aria-pressed",ix===0?"true":"false");
        b.onclick=function(){ order.forEach(function(q){ panes[q].hidden=q!==p; }); Array.prototype.forEach.call(tabs.children,function(x){ x.setAttribute("aria-pressed",x===b?"true":"false"); }); resize(); };
        tabs.appendChild(b); s.hidden=ix!==0; }
    });
    if(tabs) app.appendChild(tabs);
    order.forEach(function(p){ app.appendChild(panes[p]); });
    if(insights.length){ var si=section("Insights and decisions"); var gi=el("div","grid");
      insights.forEach(function(x){ var c=add(el("div","card"),add(el("div","hd"),el("span","nm",x.title||"Insight"),x.from?chip(x.from):null)); if(x.body) c.appendChild(longText(x.body)); gi.appendChild(c); });
      si.appendChild(gi); app.appendChild(si); }
    if(skipped.length){ var ss=section("Skipped or unavailable seats"); var gs=el("div","grid");
      skipped.forEach(function(x){ gs.appendChild(add(el("div","card failed"),add(el("div","hd"),el("span","nm",x.modelId)),el("div","err",x.reason))); });
      ss.appendChild(gs); app.appendChild(ss); }
  }

  // ----- swarm_maximalist_* -----
  function renderMaximalist(sc){
    var r=sc.result&&typeof sc.result==="object"?sc.result:null;
    if(!r||typeof r.answer!=="string"){
      var phase=sc.phase||(sc.done?"done":"running");
      app.appendChild(header("Maximalist fusion",[chip(sc.operation||"run"),chip("phase: "+phase,sc.done?"ok":"warn"),sc.run_id?chip(sc.run_id):null,sc.status?chip(String(sc.status)):null]));
      if(sc.error) app.appendChild(el("div","err",str(sc.error)));
      if(sc.run_id&&!sc.done&&sc.operation!=="health"){
        var b=el("button",null,"Check again");
        b.onclick=function(){ b.disabled=true; b.textContent="Checking…";
          request("tools/call",{name:"swarm_maximalist_result",arguments:{run_id:sc.run_id}}).then(function(res){ render(res,"swarm_maximalist_result"); },function(){ b.disabled=false; b.textContent="Check again"; }); };
        app.appendChild(b);
      }
      var rest={}; Object.keys(sc).forEach(function(k){ if(["result","operation","ok"].indexOf(k)<0) rest[k]=sc[k]; });
      app.appendChild(fields(rest,0));
      return;
    }
    var models=Array.isArray(r.models_used)?r.models_used:[];
    app.appendChild(header("Maximalist fusion",[r.abstained?chip("abstained","warn"):chip("fused","ok"),num(r.confidence)?chip("confidence "+pct(r.confidence)):null,chip(models.length+" models"),num(r.fusion_passes)?chip(r.fusion_passes+" fusion passes"):null]));
    var s=section("Fused answer"); s.appendChild(add(el("div","answer"),document.createTextNode(r.answer))); if(num(r.confidence)) s.appendChild(meter(r.confidence)); app.appendChild(s);
    var findings=Array.isArray(r.major_findings)?r.major_findings:[];
    if(findings.length){
      var sf=section("Findings by model ("+findings.length+")"), groups={}, keys=[];
      findings.forEach(function(f){ var k=f.model||f.seat_id||"unattributed"; if(!groups[k]){ groups[k]=[]; keys.push(k);} groups[k].push(f); });
      var g=el("div","grid");
      keys.forEach(function(k){ var c=el("div","card"); c.appendChild(add(el("div","hd"),el("span","nm",k),chip(groups[k].length+" finding"+(groups[k].length===1?"":"s"))));
        groups[k].forEach(function(f){ var row=el("div"); row.style.margin="6px 0";
          var line=add(el("div","hd"),el("span","meta",(f.role||f.claim_type||"")+(f.subproblem?" · "+f.subproblem:"")),add(el("span","chips"),f.verified?chip("verified","ok"):null,f.contradicted?chip("contradicted","bad"):null,num(f.confidence)?chip(pct(f.confidence)):null));
          row.appendChild(line); row.appendChild(longText(str(f.claim))); c.appendChild(row); });
        g.appendChild(c); });
      sf.appendChild(g); app.appendChild(sf);
    }
    var dissent=Array.isArray(r.dissent)?r.dissent:[];
    if(dissent.length){ var sd=section("Preserved dissent ("+dissent.length+")"), gd=el("div","grid");
      dissent.forEach(function(d){ var c=el("div","card"); c.appendChild(add(el("div","hd"),el("span","nm",(d.dissenting_seats||[]).join(", ")||"minority"),d.vindicated===true?chip("vindicated","ok"):(d.vindicated===false?chip("not vindicated","bad"):chip("open","warn"))));
        c.appendChild(longText(str(d.claim)));
        if(d.majority_position) c.appendChild(add(el("div","meta"),document.createTextNode("Majority: "+d.majority_position)));
        if(d.reason_rejected) c.appendChild(add(el("div","meta"),document.createTextNode("Why rejected: "+d.reason_rejected)));
        gd.appendChild(c); });
      sd.appendChild(gd); app.appendChild(sd); }
    if(Array.isArray(r.unresolved)&&r.unresolved.length){ var su=section("Unresolved"); su.appendChild(explore(r.unresolved)); app.appendChild(su); }
    if(models.length){ var sm=section("Models used"); var cm=el("div","chips"); models.forEach(function(m){ cm.appendChild(chip(m)); }); sm.appendChild(cm); app.appendChild(sm); }
    var extra={}; ["evidence","retasks","memory_reads","memory_writes","performance_updates","provenance"].forEach(function(k){ var v=r[k]; if(v&&(Array.isArray(v)?v.length:Object.keys(v).length)) extra[k]=v; });
    Object.keys(extra).forEach(function(k){ var d=el("details"); d.appendChild(el("summary",null,k.replace(/_/g," "))); d.appendChild(explore(extra[k],1)); d.addEventListener("toggle",resize); app.appendChild(d); });
  }

  // ----- swarm_brain_* (Trinity, hybrid, think) -----
  function renderBrain(sc){
    var op=sc.operation||toolName.replace("swarm_brain_","");
    app.appendChild(header(/trinity/.test(op)?"Trinity":"Echo Swarm Brain",[chip(op),sc.status?chip(String(sc.status)):null]));
    if(sc.error) app.appendChild(el("div","err",str(sc.error)));
    if(typeof sc.answer==="string"){ var s=section(/decide/.test(op)?"Decision":"Answer"); s.appendChild(add(el("div","answer"),document.createTextNode(sc.answer))); app.appendChild(s); }
    Object.keys(sc).forEach(function(k){ if(["ok","operation","answer","status","error"].indexOf(k)>=0) return;
      var v=sc[k]; if(v===null||v===undefined||v==="") return;
      var s2=section(k.replace(/_/g," ")); s2.appendChild(explore(v,0)); app.appendChild(s2); });
  }

  function structuredOf(result){
    if(result&&result.structuredContent&&typeof result.structuredContent==="object") return result.structuredContent;
    var text=result&&Array.isArray(result.content)?result.content.filter(function(c){ return c&&c.type==="text"; }).map(function(c){ return c.text; }).join("\n"):"";
    try{ var parsed=JSON.parse(text); if(parsed&&typeof parsed==="object") return parsed; }catch(e){}
    return text?{text:text}:{};
  }

  function render(result,nameHint){
    if(nameHint) toolName=nameHint;
    lastResult=result; app.textContent="";
    var sc=structuredOf(result);
    try{
      if(Array.isArray(sc.turns)) renderCouncil(sc);
      else if(/maximalist/.test(toolName)||(sc.result&&typeof sc.result==="object"&&"answer" in sc.result)||(sc.run_id&&"phase" in sc)) renderMaximalist(sc);
      else if(/brain/.test(toolName)||/^(think|hybrid|trinity|health)/.test(String(sc.operation||""))) renderBrain(sc);
      else { app.appendChild(header(toolName||"Echo Swarm",[result&&result.isError?chip("error","bad"):null])); app.appendChild(explore(sc,0)); }
    }catch(e){ app.appendChild(el("div","err","Could not draw this result: "+e.message)); app.appendChild(explore(sc,0)); }
    if(result&&result.isError&&!sc.error){ var t=structuredOf({content:result.content}); if(t.text) app.appendChild(el("div","err",t.text)); }
    app.appendChild(rawToggle(result));
    resize();
  }

  function applyContext(ctx){
    if(!ctx) return;
    if(ctx.theme) document.documentElement.style.colorScheme=ctx.theme;
    var vars=ctx.styles&&ctx.styles.variables; if(vars){ Object.keys(vars).forEach(function(k){ if(vars[k]) document.documentElement.style.setProperty(k,vars[k]); }); }
    if(ctx.toolInfo&&ctx.toolInfo.tool&&ctx.toolInfo.tool.name) toolName=ctx.toolInfo.tool.name;
  }

  var lastH=0;
  function resize(){ var h=Math.ceil(document.documentElement.scrollHeight); if(Math.abs(h-lastH)>2){ lastH=h; notify("ui/notifications/size-changed",{width:Math.ceil(document.documentElement.scrollWidth),height:h}); } }
  if(window.ResizeObserver) new ResizeObserver(resize).observe(document.body);

  window.addEventListener("message",function(ev){
    // Only the embedding host may answer requests or deliver tool/context payloads.
    if(ev.source!==window.parent) return;
    var m=ev.data; if(!m||m.jsonrpc!=="2.0") return;
    if(m.id!==undefined&&!m.method&&pending[m.id]){ var p=pending[m.id]; delete pending[m.id]; if(m.error) p.reject(m.error); else p.resolve(m.result); return; }
    if(m.method==="ui/notifications/tool-input"||m.method==="ui/notifications/tool-input-partial"){ toolInput=(m.params&&m.params.arguments)||toolInput; if(!lastResult){ app.textContent=""; app.appendChild(header("Swarm working",[chip("waiting for models","warn")])); resize(); } }
    else if(m.method==="ui/notifications/tool-result"){ render(m.params||{}); }
    else if(m.method==="ui/notifications/tool-cancelled"){ app.textContent=""; app.appendChild(el("div","err","The swarm call was cancelled.")); resize(); }
    else if(m.method==="ui/notifications/host-context-changed"){ applyContext(m.params); }
    else if(m.method==="ui/resource-teardown"&&m.id!==undefined){ send({jsonrpc:"2.0",id:m.id,result:{}}); }
  });

  request("ui/initialize",{appInfo:{name:"echo-swarm-council-view",version:"1.0.0"},appCapabilities:{},protocolVersion:"2026-01-26"})
    .then(function(res){ applyContext(res&&res.hostContext); notify("ui/notifications/initialized",{}); resize(); },function(){ notify("ui/notifications/initialized",{}); });
  window.__echoSwarmView={render:render};
})();
</script>
</body>
</html>`;
