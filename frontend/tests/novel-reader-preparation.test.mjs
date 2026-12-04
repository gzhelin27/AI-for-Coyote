import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import ts from 'typescript';
import { api, mapStoryError, storyErrorMessage } from '../src/api.ts';
import * as preparationModule from '../src/storyPreparation.ts';
const require = createRequire(import.meta.url);
const prepared = {task_id:'task-1',source_id:'source-1',generation:2,start_revision:3,status:'preparing',total_chapters:1,completed_chapters:0,total_units:2,saved_units:0,current_chapter_index:0,batch_start:0,batch_end:2,phase:'requesting',attempt:1,error_code:null};
const fixture = () => ({selected_source:{source_id:'source-1',filename:'synthetic.txt'},analysis:{status:'ready',analysis_version:'synthetic',hash_prefix:'synthetic'},chapters:[{chapter_id:'chapter-1',index:0,title:'synthetic',scene_count:2}],session:{status:'idle'},preparation:{...prepared,status:'missing',task_id:null}});
const flush = async () => { for(let i=0;i<16;i++) await Promise.resolve(); };
const deferred = () => {let resolve,reject;const promise=new Promise((yes,no)=>{resolve=yes;reject=no;});return {promise,resolve,reject};};
// Execute the production TSX and its real async event handlers. Only React hook storage,
// the store selector and refresh transport are controlled; no catch/finally is copied here.
// This is a component orchestration harness, not a React DOM/StrictMode mount test.
function readerHarness() {
 let story=fixture(), slots=[], cursor=0, effects=[], tree, active=true, lateSetters=0;
 const hooks={
  useState(initial){const i=cursor++;if(!(i in slots))slots[i]=initial;return [slots[i],value=>{if(!active)lateSetters++;slots[i]=typeof value==='function'?value(slots[i]):value;}];},
  useRef(initial){const i=cursor++;if(!(i in slots))slots[i]={current:initial};return slots[i];},
  useEffect(effect,deps){const i=cursor++;const old=slots[i];if(!old||deps.some((v,n)=>!Object.is(v,old.deps[n]))){effects.push(()=>{old?.cleanup?.();slots[i]={deps,cleanup:effect()};});}},
 };
 const source=readFileSync(new URL('../src/components/NovelReader.tsx',import.meta.url),'utf8');
 const code=ts.transpileModule(source,{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText;
 const mod={exports:{}};
 const imports={'./PresentationPreview':{default:()=>null},'react':hooks,'../api':{api,mapStoryError,storyErrorMessage},'../stateRefresh':{refreshAppState:async()=>null},'../store':{useApp:selector=>selector({state:{story}})},'../storyUi':{isStoryReady:status=>status==='ready'},'../storyPreparation':preparationModule};
 new Function('require','module','exports',code)(name=>imports[name]??require(name),mod,mod.exports);
 const render=()=>{cursor=0;tree=mod.exports.default();const pending=effects;effects=[];pending.forEach(effect=>effect());return tree;};
 const nodes=(node)=>node==null?[]:Array.isArray(node)?node.flatMap(nodes):typeof node==='object'?[node,...nodes(node.props?.children)]:[];
 const text=node=>node==null?'':Array.isArray(node)?node.map(text).join(''):typeof node==='object'?text(node.props?.children):String(node);
 const button=label=>{render();const node=nodes(tree).find(node=>node.type==='button'&&text(node)===label);assert.ok(node,`button ${label}`);assert.equal(node.props.disabled,false,`enabled ${label}`);node.props.onClick();};
 render();render();
 return {selectCsv(){render();const input=nodes(tree).find(node=>node.type==='input'&&node.props.type==='file');assert.ok(input);input.props.onChange({target:{files:[new File(['synthetic csv'],'synthetic.csv',{type:'text/csv'})],value:'synthetic.csv'}});},lateSetterCount:()=>lateSetters,button,observe(progress){story={...story,preparation:progress};render();},changeSource(){story={...fixture(),selected_source:{source_id:'source-2',filename:'synthetic-2.txt'},preparation:{...prepared,source_id:'source-2',status:'missing',task_id:null}};render();render();},unmount(){active=false;slots.forEach(slot=>slot?.cleanup?.());},text(){render();return text(tree);},alerts(){render();return nodes(tree).filter(node=>node.props?.role==='alert').map(text);}};
}

test('accepted prepare with lost HTTP response can cancel the task observed over websocket',async()=>{
 const old=globalThis.fetch;const preparing=deferred();const calls=[];
 globalThis.fetch=async(url,init)=>{calls.push([url,JSON.parse(init.body)]);if(url.endsWith('/cancel'))return {ok:true,json:async()=>({...prepared,status:'cancelled'})};return preparing.promise;};
 try {
  const reader=readerHarness();reader.button('准备全书并开始阅读');reader.observe(prepared);
  preparing.reject(new Error('transport failed'));await flush();
  reader.button('取消准备');await flush();
  assert.deepEqual(calls.map(([url])=>url),['/api/story/source-1/preparation','/api/story/source-1/preparation/cancel']);
  assert.deepEqual(calls[1][1],{task_id:'task-1'});
  assert.doesNotMatch(reader.text(),/取消中/);
 } finally {globalThis.fetch=old;}
});

test('late cancel failure appears on its page and allows retry without any play',async()=>{
 const old=globalThis.fetch;const preparing=deferred();const calls=[];let cancelCount=0;
 globalThis.fetch=async(url,init)=>{calls.push(url);if(url.endsWith('/cancel')){if(++cancelCount===1)return {ok:false,status:409,json:async()=>({code:'preparation_start_stale'})};return {ok:true,json:async()=>({...prepared,status:'cancelled'})};}return preparing.promise;};
 try {
  const reader=readerHarness();reader.button('准备全书并开始阅读');reader.button('取消准备');reader.observe(prepared);
  preparing.resolve({ok:true,json:async()=>prepared});await flush();
  assert.deepEqual(reader.alerts(),['准备条件已变化，请重新点击开始阅读']);
  reader.button('取消准备');await flush();
  assert.deepEqual(calls,['/api/story/source-1/preparation','/api/story/source-1/preparation/cancel','/api/story/source-1/preparation/cancel']);
  assert.deepEqual(reader.alerts(),[]);
 } finally {globalThis.fetch=old;}
});

for(const exit of ['source','unmount']) test(`late cancel failure after ${exit} cannot update a new UI`,async()=>{
 const old=globalThis.fetch;const preparing=deferred();const cancellation=deferred();
 globalThis.fetch=async url=>url.endsWith('/cancel')?cancellation.promise:preparing.promise;
 try {
  const reader=readerHarness();reader.button('准备全书并开始阅读');reader.button('取消准备');
  preparing.resolve({ok:true,json:async()=>prepared});await flush();
  if(exit==='source')reader.changeSource();else reader.unmount();
  cancellation.reject(new Error('transport failed'));await flush();
  if(exit==='unmount')assert.equal(reader.lateSetterCount(),0);
  assert.deepEqual(reader.alerts(),[]);
 } finally {globalThis.fetch=old;}
});

test('local adjustment entry loads once and never calls prepare or play',async()=>{
 const old=globalThis.fetch;const calls=[];
 globalThis.fetch=async(url,init)=>{calls.push(url);return {ok:true,json:async()=>({loaded_units:2})};};
 try {
  const reader=readerHarness();reader.observe({...prepared,status:'ready',adjustments_path:'C:/synthetic/adjustments.csv'});
  reader.button('加载 CSV');reader.selectCsv();await flush();
  assert.deepEqual(calls,['/api/story/source-1/adjustments/load']);
  assert.match(reader.text(),/已加载 2 段本地调整/);
  assert.match(reader.text(),/C:\/synthetic\/adjustments.csv/);
 } finally {globalThis.fetch=old;}
});
