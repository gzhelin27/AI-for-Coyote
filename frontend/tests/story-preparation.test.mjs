import assert from 'node:assert/strict';
import test from 'node:test';
import { consumePreparationStart, preparationLabel, PreparationPage } from '../src/storyPreparation.ts';
import { api, mapFullState } from '../src/api.ts';
const ready = {task_id:'task-1',source_id:'source-1',generation:2,start_revision:3,status:'ready',total_chapters:2,completed_chapters:2,total_units:23,saved_units:23,current_chapter_index:1,batch_start:null,batch_end:null,phase:'idle',attempt:0,error_code:null};
const intent = {taskId:'task-1',sourceId:'source-1',generation:2,startRevision:3,chapterId:'chapter-2',operationId:'start-1'};
test('ready consumes page intent once; refresh never starts',()=>{
 const r=consumePreparationStart(intent,ready,'source-1');
 assert.equal(r.next,null);
 assert.deepEqual(r.start,{start_operation_id:'start-1',expected_task_id:'task-1',expected_generation:2,expected_start_revision:3});
 assert.equal(consumePreparationStart(r.next,ready,'source-1').start,null);
 assert.equal(consumePreparationStart(null,ready,'source-1').start,null);
 for(const patch of [{start_revision:4},{generation:3},{task_id:'other'},{status:'failed'},{status:'cancelled'},{status:'missing'}]) assert.equal(consumePreparationStart(intent,{...ready,...patch},'source-1').next,null);
 assert.equal(consumePreparationStart(intent,ready,'other').next,null);
});
test('100 percent saved still validates and displayed counts stay bounded',()=>{
 assert.match(preparationLabel({...ready,status:'validating',phase:'validating'}),/正在验证/);
 assert.match(preparationLabel({...ready,saved_units:50,completed_chapters:8}),/23\/23.*2\/2/);
});
test('late prepare after cancel cannot recreate intent and yields task to cancel',()=>{
 const page=new PreparationPage(); const ticket=page.begin('source-1','chapter-2','start-1');
 page.invalidate(true);
 assert.equal(page.accept(ticket,ready,'source-1'),'cancel'); assert.equal(page.intent,null);
});
test('source change and unmount discard delayed responses; a new click can start once',()=>{
 const page=new PreparationPage(); const ticket=page.begin('source-1','chapter-2','start-1');
 page.invalidate(); assert.equal(page.accept(ticket,ready,'source-1'),'ignore');
 const next=page.begin('source-1','chapter-2','start-2');
 assert.equal(page.accept(next,ready,'other'),'ignore');
 const again=page.begin('source-1','chapter-2','start-3'); page.accept(again,ready,'source-1');
 assert.equal(page.consume(ready,'source-1').chapterId,'chapter-2');
 assert.equal(page.consume(ready,'source-1'),null);
 const failed=page.begin('source-1','chapter-2','start-4'); page.accept(failed,{...ready,status:'failed'},'source-1');
 assert.equal(page.consume({...ready,status:'failed'},'source-1'),null);
 assert.equal(page.intent,null);
});
test('API prepare cancel and explicit play serialize backend identity contract',async()=>{
 const calls=[]; const old=globalThis.fetch;
 globalThis.fetch=async(url,init)=>{calls.push([url,init?.method??'GET',init?.body?JSON.parse(init.body):null]);return {ok:true,json:async()=>ready};};
 try{
 await api.storyPreparation('source/1'); await api.storyPrepare('source/1','prepare-1'); await api.storyCancelPreparation('source/1','task-1');
 await api.storyPlay('source/1','chapter/2','standard',{start_operation_id:'local-1'});
 await api.storyPlay('source/1','chapter/2','standard',{start_operation_id:'start-1',expected_task_id:'task-1',expected_generation:2,expected_start_revision:3});
 assert.deepEqual(calls,[['/api/story/source%2F1/preparation','GET',null],['/api/story/source%2F1/preparation','POST',{operation_id:'prepare-1'}],['/api/story/source%2F1/preparation/cancel','POST',{task_id:'task-1'}],['/api/story/source%2F1/chapters/chapter%2F2/play','POST',{speed:'standard',start_operation_id:'local-1'}],['/api/story/source%2F1/chapters/chapter%2F2/play','POST',{speed:'standard',start_operation_id:'start-1',expected_task_id:'task-1',expected_generation:2,expected_start_revision:3}]]);
 }finally{globalThis.fetch=old;}
});
test('old running snapshot defaults missing preparation without inventing cache',()=>{
 const result=mapFullState({story:{selected_source:{source_id:'source-1'},chapters:[{scene_count:7},{scene_count:3}],session:{status:'running'}}});
 assert.equal(result.story.preparation.status,'missing');assert.equal(result.story.preparation.source_id,'source-1');assert.equal(result.story.preparation.total_units,10);assert.equal(result.story.preparation.saved_units,0);assert.equal(result.story.preparation.completed_chapters,0);
});

test('delayed real prepare API settles cancellation with no play side effect',async()=>{
 const old=globalThis.fetch;const calls=[];let resolvePrepare;
 globalThis.fetch=async(url,init)=>{
  calls.push([url,JSON.parse(init.body)]);
  if(url.endsWith('/cancel')) return {ok:true,json:async()=>({...ready,status:'cancelled'})};
  return new Promise(resolve=>{resolvePrepare=()=>resolve({ok:true,json:async()=>ready});});
 };
 try {
  const page=new PreparationPage();const ticket=page.begin('source-1','chapter-2','start-1');
  const response=api.storyPrepare('source-1','prepare-1');
  page.invalidate(true);resolvePrepare();
  const state=await response;
  if(page.accept(ticket,state,'source-1')==='cancel') await api.storyCancelPreparation('source-1',state.task_id);
  const action=page.consume(state,'source-1');
  if(action) await api.storyPlay('source-1',action.chapterId,'standard',action.start);
  assert.deepEqual(calls,[['/api/story/source-1/preparation',{operation_id:'prepare-1'}],['/api/story/source-1/preparation/cancel',{task_id:'task-1'}]]);
 } finally {globalThis.fetch=old;}
});

test('saved adjustment restore errors consume auto-start without playing',()=>{
 const state={...ready,adjustments_error:'adjustments_identity_changed'};
 assert.deepEqual(consumePreparationStart(intent,state,'source-1'),{next:null,start:null});
});
