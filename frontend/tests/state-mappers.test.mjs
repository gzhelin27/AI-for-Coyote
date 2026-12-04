import assert from "node:assert/strict";
import test from "node:test";

import { api, mapStoryError, mapTimelineState, storyErrorMessage } from "../src/api.ts";
import { ReaderSliceGate, readerPageRange } from "../src/readerPaging.ts";
import { StateSyncGate } from "../src/stateRefreshGate.ts";
import { buildNovelMessages, finishNovelMessages, novelBubbleId, novelNextControl } from "../src/storyChat.ts";
import { analysisStatusGuidance, buildMissingAnalysisCommand, isStoryReady, resumePayload } from "../src/storyUi.ts";

test("replay session channel state overrides legacy runner fallback", () => {
  const timeline = mapTimelineState(
    {
      status: "replaying",
      mode: "replay",
      cursor: 2,
      channels: {
        A: {
          phase: "gap",
          pattern: "呼吸",
          strength: 17,
          cycle_index: 4,
          next_cycle_start_ms: 2300,
        },
        B: {
          phase: "idle",
          pattern: null,
          strength: 0,
          cycle_index: 0,
          next_cycle_start_ms: null,
        },
      },
    },
    { A: { phase: "idle", strength: 0 } },
  );

  assert.deepEqual(timeline.channels.A, {
    phase: "gap",
    pattern: "呼吸",
    strength: 17,
    cycleIndex: 4,
    nextCycleAtMs: 2300,
  });
});

test("idle replay state retains the last run outcome separately from live adjustment", () => {
  const timeline = mapTimelineState({
    status: "idle",
    adjusted: false,
    last_replay: { replay_id: "replay-7", outcome: "completed", adjusted: true },
  });
  assert.equal(timeline.adjusted, false);
  assert.deepEqual(timeline.lastReplay, {
    replayId: "replay-7", outcome: "completed", adjusted: true,
  });
  assert.equal(mapTimelineState({status: "replaying", adjusted: true}).adjusted, true);
});

test("state synchronization rejects stale HTTP and WebSocket snapshots across reconnect epochs", () => {
  const gate = new StateSyncGate();
  const epoch = gate.beginRealtimeEpoch();
  const http = gate.beginHttpRequest();
  assert.equal(gate.shouldApplyHttp(http, 9), true);
  assert.equal(gate.shouldApplyRealtime(epoch, 8), false);
  const oldHttp = gate.beginHttpRequest();
  const nextEpoch = gate.beginRealtimeEpoch();
  assert.equal(gate.shouldApplyRealtime(nextEpoch, 0), true);
  assert.equal(gate.shouldApplyHttp(oldHttp, 10), false);
  assert.equal(gate.shouldApplyRealtime(epoch, 11), false);
});

test("initial and reconnect fallback HTTP requests belong to their new realtime epoch", () => {
  const gate = new StateSyncGate();
  const initial = gate.beginRealtimeEpoch();
  const initialHttp = gate.beginHttpRequest();
  assert.equal(gate.shouldApplyHttp(initialHttp, 0), true);
  const staleHttp = gate.beginHttpRequest();
  const reconnect = gate.beginRealtimeEpoch();
  const reconnectHttp = gate.beginHttpRequest();
  assert.equal(gate.shouldApplyHttp(staleHttp, 1), false);
  assert.equal(gate.shouldApplyHttp(reconnectHttp, 0), true);
  assert.equal(gate.shouldApplyRealtime(initial, 2), false);
  assert.equal(gate.shouldApplyRealtime(reconnect, 1), true);
});

test("story failures map backend codes to stable reader messages", () => {
  const expected = {
    analysis_missing: "尚未导入匹配的离线分析",
    analysis_invalid: "离线分析无效，请重新生成并导入",
    reader_range_invalid: "无法读取当前正文片段",
    story_not_found: "当前小说不可用，请重新导入",
    story_reader_missing: "当前小说不可用，请重新导入",
    chapter_plan_failed: "章节规划未完成，无法启动阅读",
    chapter_plan_safety_rejected: "章节输出被安全设置拦截，请检查通道开关、急停和强度上限。DryRun 无需连接设备。",
    story_runtime_busy: "小说会话正在处理中",
    story_planning_active: "小说会话正在处理中",
    story_state_changed: "小说状态已变化，请重新选择章节",
    story_planning_cancelled: "章节规划已取消，请重试",
    story_next_stale: "小说状态已变化，请重新选择章节",
    story_import_invalid: "小说原文无效，请确认格式和编码",
    story_import_failed: "小说导入未完成，请稍后重试",
    story_output_failed: "设备输出未确认，小说会话未继续",
    story_at_final_unit: "已经是本章最后一段，请结束并保存",
    story_at_book_end: "已到小说末尾，请结束并保存",
    story_transition_invalid: "小说会话当前无法切换",
    story_transition_failed: "小说会话当前无法切换",
  };
  for (const [code, message] of Object.entries(expected)) {
    assert.equal(mapStoryError(code), message, code);
  }
  assert.equal(mapStoryError("unexpected_server_detail"), "小说操作失败");
});

test("chapter-final next control stays on-demand until the whole book ends", () => {
  assert.deepEqual(novelNextControl(false, true, false), {
    label: "下一段",
    requestsNext: true,
  });
  assert.deepEqual(novelNextControl(false, true, true), {
    label: "正在准备下一章…",
    requestsNext: true,
  });
  assert.deepEqual(novelNextControl(false, false, false), {
    label: "结束小说并保存",
    requestsNext: false,
  });
});

test("novel chat reconstruction appends source-order bubbles without replacing ordinary chat", () => {
  const ordinary = [
    { id: "chat:user:1", role: "user", text: "先保留这条普通聊天" },
    { id: "chat:ai:2", role: "ai", text: "普通回复也必须保留" },
  ];
  const session = {
    status: "running",
    hash_prefix: "source-hash",
    chapter_id: "chapter-7",
    current_scene_id: "scene-2",
  };
  const ranges = [
    { unit_index: 0, scene_id: "scene-1", start_offset: 0, end_offset: 4 },
    { unit_index: 1, scene_id: "scene-2", start_offset: 4, end_offset: 8 },
  ];
  const messages = buildNovelMessages(ordinary, session, ranges, {
    [novelBubbleId("source-hash", "chapter-7", "scene-1")]: "第一段原文",
    [novelBubbleId("source-hash", "chapter-7", "scene-2")]: "第二段原文",
  }, {
    A: { pattern: "呼吸", strength: 19 },
    B: { pattern: "无波形", strength: 0 },
  });

  assert.deepEqual(messages.map((message) => message.text), [
    "先保留这条普通聊天",
    "普通回复也必须保留",
    "—— 开始阅读 ——",
    "第一段原文",
    "第二段原文",
  ]);
  assert.equal(messages[3].id, "novel:source-hash:chapter-7:scene-1");
  assert.deepEqual(messages[4].novelOutput, {
    A: { pattern: "呼吸", strength: 19 },
    B: { pattern: "无波形", strength: 0 },
  });
});

test("novel chat reconstruction is idempotent for duplicate HTTP and WebSocket snapshots", () => {
  const session = {
    status: "running",
    hash_prefix: "source-hash",
    chapter_id: "chapter-7",
    current_scene_id: "scene-2",
  };
  const ranges = [
    { unit_index: 0, scene_id: "scene-1", start_offset: 0, end_offset: 4 },
    { unit_index: 1, scene_id: "scene-2", start_offset: 4, end_offset: 8 },
    { unit_index: 1, scene_id: "scene-2", start_offset: 4, end_offset: 8 },
  ];
  const texts = {
    [novelBubbleId("source-hash", "chapter-7", "scene-1")]: "第一段原文",
    [novelBubbleId("source-hash", "chapter-7", "scene-2")]: "第二段原文",
  };
  const first = buildNovelMessages([], session, ranges, texts, null);
  const duplicateRefresh = buildNovelMessages(first, session, ranges, texts, null);

  assert.equal(first.filter((message) => message.kind === "novel").length, 2);
  assert.deepEqual(duplicateRefresh, first);
});

test("a fresh chat store reconstructs the same novel bubbles from public reader state", () => {
  const ordinary = [{ id: "chat:sys:1", role: "sys", text: "已有系统消息" }];
  const session = {
    status: "paused",
    hash_prefix: "source-hash",
    chapter_id: "chapter-7",
    current_scene_id: "scene-1",
  };
  const ranges = [{ unit_index: 0, scene_id: "scene-1", start_offset: 0, end_offset: 4 }];
  const texts = { [novelBubbleId("source-hash", "chapter-7", "scene-1")]: "第一段原文" };
  const expected = buildNovelMessages(ordinary, session, ranges, texts, null);
  const afterReload = buildNovelMessages([{ id: "chat:sys:1", role: "sys", text: "已有系统消息" }], session, ranges, texts, null);

  assert.deepEqual(afterReload, expected);
});

test("public chapter switches retain old bubbles without an HTTP success callback", () => {
  const session = { status: "running", hash_prefix: "synthetic", chapter_id: "chapter-1", current_scene_id: "unit-1" };
  const ranges = [{ unit_index: 0, scene_id: "unit-1", start_offset: 0, end_offset: 4 }];
  const first = buildNovelMessages([], session, ranges, {
    "novel:synthetic:chapter-1:unit-1": "synthetic first",
  }, null);
  const nextSession = { ...session, chapter_id: "chapter-2" };
  // A broadcast arrives before next resolves, or after its caller was cancelled.
  const loading = buildNovelMessages(first, nextSession, [], {}, null);
  assert.equal(loading.filter((message) => message.kind === "novel-history").length, 1);
  assert.equal(loading.find((message) => message.kind === "novel-history")?.text, "synthetic first");
  const next = buildNovelMessages(loading, nextSession, ranges, {
    "novel:synthetic:chapter-2:unit-1": "synthetic second",
  }, null);
  const repeated = buildNovelMessages(next, nextSession, ranges, {
    "novel:synthetic:chapter-2:unit-1": "synthetic second",
  }, null);
  assert.deepEqual(repeated, next);
  assert.equal(repeated.filter((message) => message.kind === "novel-history").length, 1);
  assert.equal(repeated.filter((message) => message.kind === "novel").length, 1);
  assert.equal(new Set(repeated.map((message) => message.id)).size, repeated.length);
});

test("finished novel messages become retained history before the idle refresh", () => {
  const active = buildNovelMessages([], {
    status: "running",
    hash_prefix: "source-hash",
    chapter_id: "chapter-7",
    current_scene_id: "scene-1",
  }, [{ unit_index: 0, scene_id: "scene-1", start_offset: 0, end_offset: 4 }], {
    [novelBubbleId("source-hash", "chapter-7", "scene-1")]: "第一段原文",
  }, null);

  const finished = finishNovelMessages(active, "source-hash", "chapter-7");
  const nextActive = buildNovelMessages(finished, {
    status: "running",
    hash_prefix: "source-hash",
    chapter_id: "chapter-8",
    current_scene_id: "scene-2",
  }, [{ unit_index: 0, scene_id: "scene-2", start_offset: 4, end_offset: 8 }], {
    [novelBubbleId("source-hash", "chapter-8", "scene-2")]: "第二段原文",
  }, null);

  assert.deepEqual(finished.slice(-2).map((message) => [message.kind, message.text]), [
    ["novel-history", "第一段原文"],
    ["novel-history-divider", "—— 本章阅读结束并已保存 ——"],
  ]);
  assert.equal(nextActive.some((message) => message.text === "第一段原文"), true);
});

test("re-reading a finished chapter keeps prior history but gives the new active unit a unique key", () => {
  const session = {
    status: "running",
    hash_prefix: "source-hash",
    chapter_id: "chapter-7",
    current_scene_id: "scene-1",
  };
  const range = [{ unit_index: 0, scene_id: "scene-1", start_offset: 0, end_offset: 4 }];
  const firstRead = buildNovelMessages([], session, range, {
    [novelBubbleId("source-hash", "chapter-7", "scene-1")]: "第一次阅读",
  }, null);
  const finished = finishNovelMessages(firstRead, "source-hash", "chapter-7");
  const secondRead = buildNovelMessages(finished, session, range, {
    [novelBubbleId("source-hash", "chapter-7", "scene-1")]: "第二次阅读",
  }, null);
  const ids = secondRead.map((message) => message.id).filter(Boolean);

  assert.equal(new Set(ids).size, ids.length);
  assert.equal(secondRead.filter((message) => message.kind === "novel-history").at(-1)?.id, "novel-history:novel:source-hash:chapter-7:scene-1");
  assert.equal(secondRead.filter((message) => message.kind === "novel").at(-1)?.id, "novel:source-hash:chapter-7:scene-1");
  assert.equal(secondRead.some((message) => message.text === "第一次阅读"), true);
  assert.equal(secondRead.some((message) => message.text === "第二次阅读"), true);
});

test("story API errors preserve every mapped safe message without exposing backend detail", async () => {
  const previousFetch = globalThis.fetch;
  const cases = [
    ["chapter_plan_safety_rejected", "章节输出被安全设置拦截，请检查通道开关、急停和强度上限。DryRun 无需连接设备。"],
    ["story_output_failed", "设备输出未确认，小说会话未继续"],
    ["story_state_changed", "小说状态已变化，请重新选择章节"],
    ["story_planning_cancelled", "章节规划已取消，请重试"],
  ];
  try {
    for (const [code, expected] of cases) {
      globalThis.fetch = async () => ({
        ok: false,
        status: 409,
        statusText: "Conflict",
        json: async () => ({ code, error: "unsafe backend detail" }),
      });
      const error = await api.storyPause().catch((cause) => cause);
      assert.equal(storyErrorMessage(error), expected, code);
    }
    globalThis.fetch = async () => ({
      ok: false,
      status: 500,
      statusText: "Internal Server Error",
      json: async () => ({ code: "unknown_story_code", error: "unsafe backend detail" }),
    });
    const unknown = await api.storyPause().catch((cause) => cause);
    assert.equal(storyErrorMessage(unknown), "小说操作失败");
  } finally {
    globalThis.fetch = previousFetch;
  }
});

test("reader pages cover short and long scenes without exceeding the API slice bound", () => {
  assert.deepEqual(readerPageRange(10, 18, null), { start: 10, end: 18, hasPrevious: false, hasNext: false });
  assert.deepEqual(readerPageRange(0, 20000, null), { start: 0, end: 8192, hasPrevious: false, hasNext: true });
  assert.deepEqual(readerPageRange(0, 20000, 8192), { start: 8192, end: 16384, hasPrevious: true, hasNext: true });
  assert.deepEqual(readerPageRange(0, 20000, 16384), { start: 16384, end: 20000, hasPrevious: true, hasNext: false });
});

test("reader slice generation ignores an older success or error after the page changes", () => {
  const gate = new ReaderSliceGate();
  const first = gate.begin("scene-1:0:8192");
  const second = gate.begin("scene-1:8192:16384");
  assert.equal(gate.isCurrent(first, "scene-1:0:8192"), false);
  assert.equal(gate.isCurrent(second, "scene-1:8192:16384"), true);
});

test("reader slice invalidation rejects late active-to-inactive results and resets only on scene identity changes", () => {
  const gate = new ReaderSliceGate();
  const lastPage = gate.begin("later:16384:20000");
  const earlier = gate.begin("earlier:0:8192");
  assert.equal(gate.isCurrent(lastPage, "later:16384:20000"), false);
  assert.equal(gate.isCurrent(earlier, "earlier:0:8192"), true);
  assert.equal(gate.resetPageStart("earlier", 0, 16384), 0);
  assert.equal(gate.resetPageStart("earlier", 0, 8192), null);
  gate.invalidate();
  assert.equal(gate.isCurrent(earlier, "earlier:0:8192"), false);
});

test("offline-analysis guidance is actionable and start/resume controls stay bounded", () => {
  const command = buildMissingAnalysisCommand("a1b2c3d4e5f6", "gb18030");
  assert.match(command, /^\$storyPath = Read-Host '请输入小说完整路径'/);
  assert.match(command, /--source "\$storyPath" --map "data\/story_candidates\/a1b2c3d4e5f6\.json" --encoding gb18030$/);
  assert.equal(command.includes("<"), false);
  assert.equal(isStoryReady("ready"), true);
  assert.equal(isStoryReady("missing"), false);
  assert.deepEqual(resumePayload("current"), { from: "current" });
  assert.deepEqual(resumePayload("chapter_start"), { from: "chapter_start" });
  assert.deepEqual(resumePayload("beginning"), { from: "beginning" });
  assert.equal(analysisStatusGuidance("invalid"), "离线分析无效，请重新生成并导入");
});

import { canStartLocally, explicitStoryStart } from "../src/storyPreparation.ts";
const cached={task_id:null,source_id:'source-1',generation:2,start_revision:3,status:'missing',total_chapters:2,completed_chapters:0,total_units:23,saved_units:23,current_chapter_index:null,batch_start:null,batch_end:null,phase:'idle',attempt:0,error_code:null};
test('complete imported cache remains missing and explicit local start omits ready-only identity',()=>{
 assert.equal(canStartLocally(cached),true);
 assert.deepEqual(explicitStoryStart(cached,'local-1'),{start_operation_id:'local-1'});
 assert.equal(canStartLocally({...cached,saved_units:22}),false);
 assert.equal(canStartLocally({...cached,status:'validating'}),false);
});
test('refresh only reads preparation and state; cannot prepare or play',async()=>{
 const calls=[];const old=globalThis.fetch;
 globalThis.fetch=async(url,init)=>{calls.push([url,init?.method??'GET']);return {ok:true,json:async()=>url==='/api/state'?{story:{selected_source:{source_id:'source-1'},chapters:[],session:{status:'idle'},preparation:cached}}:cached};};
 try {await api.state();await api.storyPreparation('source-1');assert.deepEqual(calls,[['/api/state','GET'],['/api/story/source-1/preparation','GET']]);} finally {globalThis.fetch=old;}
});
test('next and resume retain safe preparation identity failure message',async()=>{
 const old=globalThis.fetch;
 globalThis.fetch=async()=>({ok:false,status:409,json:async()=>({code:'preparation_conditions_changed',error:'private detail'})});
 try {for(const action of [()=>api.storyNext(),()=>api.storyResume('current')]){const cause=await action().catch(e=>e);assert.equal(storyErrorMessage(cause),'准备条件已变化，请结束当前会话后重新准备');}}finally{globalThis.fetch=old;}
});
