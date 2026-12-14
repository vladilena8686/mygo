/* node --test test_tournament.js: no browser profile or chess server mutations. */
const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'web','tournament.html'),'utf8');
const ctx={module:{exports:{}},crypto:require('node:crypto').webcrypto};
vm.runInNewContext(source.match(/<script id="tournament-core">([\s\S]*?)<\/script>/)[1],ctx);
const C=ctx.module.exports,json=v=>JSON.parse(JSON.stringify(v)),key=(a,b)=>[a,b].sort().join('|');
function rng(seed){return()=>{seed=(seed*1664525+1013904223)>>>0;return seed/4294967296}}
function complete(cup,outcomes=['b','w','draw']){for(const [i,m] of cup.rounds.at(-1).matches.entries())cup=C.result(cup,m.id,outcomes[i%outcomes.length],'裁判记录',180+i);return cup}
function swiss(seed=1,outcomes=['b','w','draw'],rounds=4){let cup=C.create('测试杯',null,rng(seed));for(let r=0;r<rounds;r++){cup=complete(cup,outcomes);if(r<rounds-1)cup=C.advanceSwiss(cup)}return cup}
function legacy(finals=false,finished=false){
 const cup=json(swiss(15,['draw'],3));cup.schema='llm-go-cup.v1';cup.rules.swissRounds=3;cup.finalists=null;cup.qualificationNote='';
 if(finals){const [a,b]=cup.players.slice(0,2).map(p=>p.id);cup.finalists=[a,b];cup.qualificationNote='旧版并列抽签';cup.rounds.push({id:'final',number:1,phase:'final',createdAt:cup.updatedAt,matches:[['final-m1',a,b],['final-m2',b,a]].map(([id,black,white])=>({id,black,white,result:finished?'b':null,detail:finished?'原决赛结果':'',moves:finished?200:null,updatedAt:null}))});if(finished)cup.status='finished'}
 return cup;
}
function optimal(cup){
 const rows=C.standings(cup),map=new Map(rows.map(p=>[p.id,p])),seen=new Set(cup.rounds.flatMap(r=>r.matches.map(m=>key(m.black,m.white))));let best=[Infinity,Infinity];
 function search(ids,repeats,gap){if(!ids.length){if(repeats<best[0]||repeats===best[0]&&gap<best[1])best=[repeats,gap];return}const a=ids[0];for(let i=1;i<ids.length;i++){const b=ids[i];search(ids.slice(1).filter(id=>id!==b),repeats+Number(seen.has(key(a,b))),gap+Math.abs(map.get(a).points-map.get(b).points))}}
 search(rows.map(p=>p.id),0,0);return {best,map,seen};
}

test('six updated entrants, seeded random first draw, fixed four-round Swiss format',()=>{
 const a=C.create('测试杯',null,rng(42)),b=C.create('测试杯',null,rng(42));
 assert.deepEqual(json(a.rounds[0].matches.map(m=>[m.black,m.white])),json(b.rounds[0].matches.map(m=>[m.black,m.white])));
 assert.equal(a.rules.swissRounds,4);assert.equal(C.SWISS_ROUNDS,4);assert.equal(new Set(a.rounds[0].matches.flatMap(m=>[m.black,m.white])).size,6);
 for(const name of ['MiniMax M3.1 Flash','MiMo V2.6 Pro','Qwen3.8 Flash'])assert(a.players.some(p=>p.name===name));
 assert(new Set(Array.from({length:100},(_,n)=>JSON.stringify(C.create('测试杯',null,rng(n)).rounds[0].matches.map(m=>[m.black,m.white])))).size>50);
});
test('incomplete rounds cannot advance or finish; immutable edits and half points',()=>{
 const cup=C.create('测试杯',null,rng(1)),before=JSON.stringify(cup),m=cup.rounds[0].matches[0];assert.throws(()=>C.advanceSwiss(cup),/全部三盘/);assert.throws(()=>C.finish(cup),/四轮/);
 const updated=C.result(cup,m.id,'draw','双方停一手',200);assert.equal(JSON.stringify(cup),before);
 for(const id of [m.black,m.white])assert.equal(C.standings(updated).find(p=>p.id===id).points,.5);
 assert.equal(C.result(updated,m.id,null).rounds[0].matches[0].result,null);assert.throws(()=>C.result(cup,m.id,'invalid'),/请选择/);assert.throws(()=>C.result(cup,m.id,'b','',-1),/手数/);
});
test('all four rounds minimize repeats first, total score gap next, preserving earlier draws',()=>{
 for(let seed=0;seed<120;seed++){
  let cup=C.create('测试杯',null,rng(seed));for(let round=1;round<=4;round++){
   assert.equal(new Set(cup.rounds.at(-1).matches.flatMap(m=>[m.black,m.white])).size,6);cup=complete(cup,round%2?['draw','w','b']:['b','w','draw']);
   if(round<4){const {best,map,seen}=optimal(cup),prior=json(cup.rounds);cup=C.advanceSwiss(cup);assert.deepEqual(json(cup.rounds.slice(0,-1)),prior);const pairs=cup.rounds.at(-1).matches,actual=[pairs.filter(m=>seen.has(key(m.black,m.white))).length,pairs.reduce((n,m)=>n+Math.abs(map.get(m.black).points-map.get(m.white).points),0)];assert.deepEqual(actual,best);if(round<3)assert.equal(actual[0],0)}
  }
  assert.equal(C.standings(cup).reduce((n,p)=>n+p.played,0),24);assert.equal(C.standings(cup).reduce((n,p)=>n+p.points,0),12);
 }
});
test('all 729 first-two-round outcome combinations can reach a valid fourth Swiss round',()=>{
 for(let mask=0;mask<729;mask++){let cup=C.create('测试杯',null,rng(81)),value=mask;for(let r=0;r<2;r++){const outcomes=[];for(let i=0;i<3;i++){outcomes.push(['b','w','draw'][value%3]);value=Math.floor(value/3)}cup=C.advanceSwiss(complete(cup,outcomes))}cup=C.advanceSwiss(complete(cup));assert.equal(cup.rounds.length,4);assert(cup.rounds.every(r=>r.phase==='swiss'&&r.matches.length===3));C.validate(cup)}
});
test('odd-cycle fourth-round dead end uses only one unavoidable rematch',()=>{
 let cup=swiss(1,['draw'],3);const [a,b,c,d,e,f]=cup.players.map(p=>p.id),schedules=[[[a,d],[b,e],[c,f]],[[a,e],[b,f],[c,d]],[[a,f],[b,d],[c,e]]];
 cup.rounds.forEach((r,ri)=>r.matches.forEach((m,mi)=>{[m.black,m.white]=schedules[ri][mi]}));C.validate(cup);const before=json(cup.rounds);cup=C.advanceSwiss(cup);assert.deepEqual(json(cup.rounds.slice(0,3)),before);assert.equal(C.repeatedMatches(cup,cup.rounds[3]).length,1);
 const bad=C.clone(cup);bad.rounds[3].matches.forEach((m,i)=>{[m.black,m.white]=schedules[0][i]});assert.throws(()=>C.validate(bad),/避免重复/);
});
test('four-round Buchholz and fully tied joint champions',()=>{
 const cup=swiss(15,['draw']);assert(C.standings(cup).every(p=>p.points===2&&p.buchholz===8&&p.rank===1&&p.played===4));assert.equal(C.finish(cup).status,'finished');assert.throws(()=>C.advanceSwiss(C.finish(cup)),/当前阶段/);
});
test('undefeated GPT wins after twelve games with no finals',()=>{
 let cup=C.create('测试杯',null,rng(31));for(let round=1;round<=4;round++){for(const m of cup.rounds.at(-1).matches)cup=C.result(cup,m.id,m.black==='gpt'?'b':m.white==='gpt'?'w':'draw');if(round<4)cup=C.advanceSwiss(cup)}
 const rows=C.standings(cup);assert.equal(rows[0].id,'gpt');assert.equal(rows[0].points,4);assert.equal(rows.filter(p=>p.rank===1).length,1);
 const finished=C.finish(cup),restored=json(finished);C.validate(restored);assert.equal(restored.rounds.flatMap(r=>r.matches).length,12);assert.equal(C.startFinals,undefined);assert.equal(C.addTiebreak,undefined);
 assert.throws(()=>C.advanceSwiss(cup),/当前阶段/);assert.throws(()=>C.finish(finished),/四轮/);assert.throws(()=>C.result(finished,'r4-m1','w'),/已结束/);assert.throws(()=>C.result(cup,'r1-m1','w'),/历史轮次/);
});
test('legacy Swiss migration preserves all results and is immutable and idempotent',()=>{
 for(const rounds of [1,2,3]){const old=legacy();old.rounds=old.rounds.slice(0,rounds);const original=JSON.stringify(old),next=C.migrate(old);assert.equal(JSON.stringify(old),original);assert.equal(next.schema,C.SCHEMA);assert.equal(next.rules.swissRounds,4);assert.deepEqual(json(next.rounds),json(old.rounds));assert.deepEqual(json(C.standings(next)),json(C.standings(old)));assert.deepEqual(json(C.migrate(next)),json(next))}
});
test('generated or completed legacy finals are archived and never enter Swiss standings',()=>{
 for(const finished of [false,true]){const old=legacy(true,finished),next=C.migrate(old);assert.deepEqual(json(next.previousFormat),json(old));assert.equal(next.rounds.length,3);assert.equal(next.status,'active');assert.deepEqual(json(C.standings(next)),json(C.standings(old)));const fourth=C.advanceSwiss(next);assert.equal(fourth.rounds[3].phase,'swiss');assert.equal(fourth.rounds[3].matches.length,3);const restored=C.migrate(json(C.finish(complete(fourth))));assert.deepEqual(json(restored.previousFormat),json(old));assert.equal(restored.status,'finished')}
 const bad=legacy(true);bad.rounds[3].matches[1].black=bad.rounds[3].matches[0].black;assert.throws(()=>C.migrate(bad),/交换黑白|选手无效/);
});
test('import rejects invalid round four, duplicate names, extra rounds and corrupt archives',()=>{
 const source=swiss(3);for(const corrupt of [c=>c.players.pop(),c=>c.players[0].name=c.players[1].name,c=>c.seedOrder[0]=c.seedOrder[1],c=>c.rounds[3].matches[0].white=c.rounds[3].matches[0].black,c=>c.rounds[3].matches[0].result='B+R',c=>c.rounds[3].matches[0].moves=-1,c=>c.rounds[3].phase='final',c=>c.rounds[2].matches[0].result=null,c=>c.rounds.push(C.clone(c.rounds[3])),c=>c.previousFormat={}]){const bad=C.clone(source);corrupt(bad);assert.throws(()=>C.validate(bad))}
 const incomplete=C.advanceSwiss(swiss(3,['draw'],3));incomplete.status='finished';assert.throws(()=>C.validate(incomplete),/未完成四轮/);
});
function loadUI(envelope){
 const values=new Map(),nodes=new Map(),events=new Map(),key='llmboard.independent-cup.v1';if(envelope)values.set(key,JSON.stringify(envelope));
 const element=()=>({hidden:false,disabled:false,innerHTML:'',textContent:'',addEventListener(){},append(){}});for(const [,id] of source.matchAll(/id="([^"]+)"/g))nodes.set(id,element());
 const sandbox={module:{exports:{}},crypto:require('node:crypto').webcrypto,document:{getElementById:id=>nodes.get(id),createElement:element},localStorage:{getItem:key=>values.get(key)??null,setItem:(key,value)=>values.set(key,value)},addEventListener:(name,fn)=>events.set(name,fn),setTimeout:()=>1,clearTimeout(){}};
 vm.createContext(sandbox);for(const [,code] of source.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g))vm.runInContext(code,sandbox);return {values,nodes,events,key};
}
test('page bootstrap backs up original storage, migrates history and preserves Swiss format on undo',()=>{
 const old=legacy(true,true),earlier=legacy(),envelope={format:'llm-go-cup.store.v1',revision:'old-revision',savedAt:old.updatedAt,tournament:old,undo:[earlier]},loaded=loadUI(envelope),{values,nodes,key}=loaded,saved=JSON.parse(values.get(key));
 assert.equal(saved.tournament.schema,C.SCHEMA);assert.equal(saved.undo[0].schema,C.SCHEMA);assert.notEqual(saved.revision,envelope.revision);assert.equal(values.get(key+'.before-swiss4'),JSON.stringify(envelope));assert.match(nodes.get('nextButton').textContent,/开始第四轮/);assert.match(nodes.get('cupSubtitle').textContent,/四轮瑞士赛/);assert.equal(nodes.get('legacyArchive').hidden,false);
 nodes.get('nextButton').onclick();assert.equal(JSON.parse(values.get(key)).tournament.rounds.length,4);nodes.get('undoButton').onclick();assert.equal(JSON.parse(values.get(key)).tournament.rounds.length,3);nodes.get('undoButton').onclick();assert.deepEqual(JSON.parse(values.get(key)).tournament.rounds,json(earlier.rounds));assert.equal(JSON.parse(values.get(key)).tournament.rules.swissRounds,4);
 assert.equal(loadUI(JSON.parse(values.get(key))).nodes.get('nextButton').disabled,false);
});
test('corrupt storage stays intact and stale tabs cannot overwrite another window',()=>{
 const bad=legacy();bad.players.pop();const raw={format:'llm-go-cup.store.v1',revision:'bad',tournament:bad,undo:[]},failed=loadUI(raw);assert.equal(failed.values.get(failed.key),JSON.stringify(raw));assert.match(failed.nodes.get('storageNotice').textContent,/未能读取/);
 const cup=swiss(4,['draw'],3),env={format:'llm-go-cup.store.v1',revision:'revision',savedAt:cup.updatedAt,tournament:cup,undo:[]},loaded=loadUI(env),replacement=JSON.stringify({...env,revision:'another-window'});loaded.values.set(loaded.key,replacement);loaded.nodes.get('nextButton').onclick();assert.equal(loaded.values.get(loaded.key),replacement);assert.match(loaded.nodes.get('toast').textContent,/另一窗口/);
});
function actualThreeRounds(){
 const cup=C.create('当前对阵验证',null,rng(7)),rounds=[[['glm','gpt','w'],['deepseek','mimo','b'],['minimax','qwen','b']],[['gpt','deepseek','b'],['mimo','minimax','b'],['qwen','glm','b']],[['minimax','gpt','w'],['deepseek','qwen','b'],['glm','mimo','b']]];
 cup.rounds=rounds.map((matches,i)=>({id:'r'+(i+1),number:i+1,phase:'swiss',createdAt:cup.createdAt,matches:matches.map(([black,white,result],j)=>({id:'r'+(i+1)+'-m'+(j+1),black,white,result,detail:'应保留的原备注',moves:180+i,updatedAt:cup.updatedAt}))}));C.validate(cup);return cup;
}
function rematchPlan(cup){const full=id=>cup.players.find(p=>p.id===id).name;return {format:'llm-go-cup.pairing.v1',round:4,basis:C.pairingBasis(cup,4),reason:'避免连续重赛，保留最少重复组数',matches:[['gpt','glm'],['minimax','deepseek'],['mimo','qwen']].map(([a,b])=>({black:full(a),white:full(b)}))}}
test('a referee pairing plan preserves every prior result, move count and note and archives original round',()=>{
 const prefix=actualThreeRounds(),cup=C.advanceSwiss(prefix),plan=rematchPlan(cup),before=JSON.stringify(cup),changed=C.applyPairingPlan(cup,plan);
 assert.equal(JSON.stringify(cup),before);assert.deepEqual(json(changed.rounds.slice(0,3)),json(cup.rounds.slice(0,3)));
 assert.deepEqual(json(changed.rounds[3].matches.map(m=>[m.black,m.white])),[['gpt','glm'],['minimax','deepseek'],['mimo','qwen']]);
 assert.deepEqual(json(changed.pairingChanges[0].previousRound),json(cup.rounds[3]));assert.equal(C.repeatedMatches(changed,changed.rounds[3]).length,1);
 assert.equal(C.applyPairingPlan(prefix,rematchPlan(prefix)).rounds.length,4);C.validate(json(changed));
});
test('plans reject mismatched histories, unknown or duplicate players, extra rematches and started rounds',()=>{
 const cup=C.advanceSwiss(actualThreeRounds()),plan=rematchPlan(cup);
 for(const corrupt of [p=>p.basis+='wrong',p=>p.round=3,p=>p.reason='',p=>p.matches[0].black='Unknown',p=>p.matches[1].black=p.matches[0].black,p=>p.matches.pop()]){const bad=json(plan);corrupt(bad);assert.throws(()=>C.applyPairingPlan(cup,bad))}
 const changed=C.clone(cup);changed.rounds[0].matches[0].result='b';assert.throws(()=>C.applyPairingPlan(changed,plan),/前三轮/);
 const played=C.result(cup,'r4-m1','b');assert.throws(()=>C.applyPairingPlan(played,plan),/已有结果/);
 const noted=C.result(cup,'r4-m1',null,'已有记录');assert.throws(()=>C.applyPairingPlan(noted,plan),/已有结果或记录/);
 const extra=json(plan),full=id=>cup.players.find(p=>p.id===id).name;extra.matches=[['gpt','deepseek'],['glm','qwen'],['minimax','mimo']].map(([a,b])=>({black:full(a),white:full(b)}));assert.throws(()=>C.applyPairingPlan(cup,extra),/避免重复/);
});
test('under the new draw, GPT winning leaves DeepSeek second on a win or draw and third on a loss',()=>{
 const prefix=actualThreeRounds(),cup=C.applyPairingPlan(prefix,rematchPlan(prefix));
 for(const dsResult of ['b','w','draw'])for(const third of ['b','w','draw']){
  let final=C.result(cup,'r4-m1','b');final=C.result(final,'r4-m2',dsResult);final=C.result(final,'r4-m3',third);
  const rows=C.standings(final);assert.equal(rows[0].id,'gpt');assert.equal(rows[0].points,4);
  assert.equal(rows.find(p=>p.id==='deepseek').rank,dsResult==='b'?3:2);
  if(dsResult==='b'){assert.equal(rows[1].id,'minimax');assert.equal(rows[1].buchholz,rows[2].buchholz);assert.equal(rows[1].head,1)}
 }
});
test('plan imports pass through normal page save history and can be undone',async()=>{
 const cup=C.advanceSwiss(actualThreeRounds()),env={format:'llm-go-cup.store.v1',revision:'before-plan',savedAt:cup.updatedAt,tournament:cup,undo:[]},loaded=loadUI(env),plan=rematchPlan(cup);
 loaded.nodes.get('importFile').files=[{size:2000,text:async()=>JSON.stringify(plan)}];await loaded.nodes.get('importFile').onchange();
 const saved=JSON.parse(loaded.values.get(loaded.key));assert.equal(saved.tournament.rounds[3].matches[0].white,'glm');assert.deepEqual(saved.undo.at(-1),json(cup));
 assert.match(loaded.nodes.get('toast').textContent,/配对已调整/);loaded.nodes.get('undoButton').onclick();assert.deepEqual(JSON.parse(loaded.values.get(loaded.key)).tournament,json(cup));
});
test('standalone page has no network, finals controls or external resources',()=>{
 assert(!/<script[^>]+src=|<link[^>]+href=|https?:\/\//i.test(source));assert(!/\bfetch\s*\(|XMLHttpRequest|WebSocket/.test(source));assert(!/id="finalistsDialog"|id="finishTiedButton"/.test(source));for(const [,code] of source.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g))new vm.Script(code);
});
