import type {
  StoryPreparationState,
  StoryStartRequest,
  StoryState,
  BackendFullState,
  BackendReplaySummary,
  BackendRunnerState,
  BackendSessionState,
  ChannelCycleState,
  ChatResult,
  StoryReaderResponse,
  FullState,
  ManualResult,
  NetworkInfo,
  NovelSessionState,
  OutputChannel,
  ReaderTextSlice,
  ReplayHistoryItem,
  StoryAnalysisDetail,
  StoryChapterSummary,
  StoryFinishResult,
  StorySourceSummary,
  TimelineSessionState,
} from "./types";

const STORY_ERROR_MESSAGES = {
  adjustments_identity_changed: "本地调整对应的原文或段落映射已变化，未套用旧值；请加载当前书籍的 CSV",
  adjustments_invalid: "本地 CSV 校验失败：请保留书籍与段落编号，每段一行，A/B 填写 0–200 的整数",
  adjustments_storage_failed: "无法读写本地调整文件，请关闭 Excel 后重试并检查文件位置",
  adjustments_too_large: "本地调整文件超过 16 MB 限制",
  preparation_incomplete: "全书缓存尚不完整，请继续准备",
  preparation_cache_changed: "准备缓存已变化，请重新准备",
  preparation_conditions_changed: "准备条件已变化，请结束当前会话后重新准备",
  preparation_start_stale: "准备条件已变化，请重新点击开始阅读",
  preparation_storage_failed: "准备缓存保存失败，请检查存储后继续准备",
  preparation_budget_exhausted: "本次准备已达到请求或时间预算，可继续准备",
  preparation_retry_later: "模型服务要求稍后重试，可继续准备",
  preparation_scene_too_large: "单个阅读单元过大，无法完成准备",
  preparation_cancelled: "准备已取消，可继续准备",
  preparation_model_transient: "模型服务暂时不可用，可继续准备",
  preparation_model_authentication: "模型认证失败，请检查配置后继续准备",
  preparation_model_request_too_large: "模型请求过大，无法完成准备",
  preparation_model_output_truncated: "模型输出被截断，可继续准备",
  preparation_model_refused: "模型未能完成请求，可继续准备",
  preparation_model_invalid_response: "模型响应未通过验证，可继续准备",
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
  story_at_first_page: "已经是第一页",
  story_previous_unavailable: "仅 PPTX 阅读支持上一页",
  story_import_invalid: "小说原文无效，请确认格式和编码",
  story_import_failed: "小说导入未完成，请稍后重试",
  story_output_failed: "设备输出未确认，小说会话未继续",
  story_at_final_unit: "已经是本章最后一段，请结束并保存",
  story_at_book_end: "已到小说末尾，请结束并保存",
  story_transition_invalid: "小说会话当前无法切换",
  story_transition_failed: "小说会话当前无法切换",
} as const;

type StoryErrorCode = keyof typeof STORY_ERROR_MESSAGES;
const UNKNOWN_STORY_ERROR = "小说操作失败";

function isStoryErrorCode(code: unknown): code is StoryErrorCode {
  return typeof code === "string"
    && Object.prototype.hasOwnProperty.call(STORY_ERROR_MESSAGES, code);
}

export function mapStoryError(code: unknown): string {
  return isStoryErrorCode(code) ? STORY_ERROR_MESSAGES[code] : UNKNOWN_STORY_ERROR;
}

class StoryApiError extends Error {
  readonly code: StoryErrorCode | null;

  constructor(code: unknown) {
    const safeCode = isStoryErrorCode(code) ? code : null;
    super(mapStoryError(safeCode));
    this.name = "StoryApiError";
    this.code = safeCode;
  }
}

export function storyErrorMessage(error: unknown): string {
  return error instanceof StoryApiError ? error.message : UNKNOWN_STORY_ERROR;
}

async function j<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, init);
  if (!resp.ok) {
    let msg = `${resp.status} ${resp.statusText}`;
    const storyPath = path.startsWith("/api/story/") || path === "/api/story/import";
    let storyCode: unknown;
    try {
      const data = (await resp.json()) as { code?: unknown; error?: string };
      if (storyPath) storyCode = data.code;
      else if (data?.error) msg = data.error;
    } catch {
      /* 无 JSON 错误体时用状态码提示 */
    }
    if (storyPath) throw new StoryApiError(storyCode);
    throw new Error(msg);
  }
  return (await resp.json()) as T;
}

const json = (body: unknown): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

const emptyChannel = () => ({
  phase: "idle" as const,
  pattern: null,
  strength: 0,
  cycleIndex: 0,
  nextCycleAtMs: null,
});

function mapPhase(
  phase: unknown,
  status: TimelineSessionState["status"],
): ChannelCycleState["phase"] {
  if (phase === "cycle" || phase === "gap" || phase === "idle") return phase;
  if (phase === "stopped") return status === "paused" ? "paused" : "stopped";
  return status === "paused" ? "paused" : "idle";
}

function mapChannel(
  runner: BackendRunnerState | undefined,
  status: TimelineSessionState["status"],
): ChannelCycleState {
  if (!runner) return { ...emptyChannel(), phase: status === "paused" ? "paused" : "idle" };
  return {
    phase: mapPhase(runner.phase, status),
    pattern: typeof runner.pattern === "string" ? runner.pattern : null,
    strength: typeof runner.strength === "number" ? runner.strength : 0,
    cycleIndex: typeof runner.cycle_index === "number" ? runner.cycle_index : 0,
    nextCycleAtMs:
      typeof runner.next_cycle_start_ms === "number" ? runner.next_cycle_start_ms : null,
  };
}

function mapStatus(status: unknown): TimelineSessionState["status"] {
  if (status === "running" || status === "paused" || status === "finishing" || status === "replaying") {
    return status;
  }
  return "idle";
}

/** Translate the backend's domain-native session/runners once, at the frontend boundary. */
export function mapTimelineState(
  session: BackendSessionState | undefined,
  runners?: Partial<Record<"A" | "B", BackendRunnerState>>,
): TimelineSessionState {
  const status = mapStatus(session?.status);
  const mode = session?.mode === "autopilot" || session?.mode === "replay" ? session.mode : null;
  const last = session?.last_replay;
  const outcome = last?.outcome;
  const lastReplay: TimelineSessionState["lastReplay"] = typeof last?.replay_id === "string" && typeof last.adjusted === "boolean"
    && (outcome === "completed" || outcome === "failed" || outcome === "stopped")
    ? { replayId: last.replay_id, outcome, adjusted: last.adjusted } : undefined;
  return {
    sessionId: typeof session?.session_id === "string" ? session.session_id : null,
    status,
    mode,
    cursor: typeof session?.cursor === "number" ? session.cursor : 0,
    adjusted: session?.adjusted === true,
    ...(lastReplay ? { lastReplay } : {}),
    channels: {
      A: mapChannel(session?.channels?.A ?? runners?.A, status),
      B: mapChannel(session?.channels?.B ?? runners?.B, status),
    },
  };
}

export function normalizeStoryState(story: StoryState): StoryState {
  if (story.preparation) return story;
  return { ...story, preparation: {
    task_id: null, source_id: story.selected_source?.source_id ?? null,
    generation: 0, start_revision: 0, status: "missing",
    total_chapters: story.chapters.length, completed_chapters: 0,
    total_units: story.chapters.reduce((sum, chapter) => sum + chapter.scene_count, 0), saved_units: 0,
    current_chapter_index: null, batch_start: null, batch_end: null, phase: "idle", attempt: 0, error_code: null,
  } };
}

export function mapFullState(raw: BackendFullState): FullState {
  const { session, runners, ...state } = raw;
  return { ...state, story: normalizeStoryState(state.story), timeline: mapTimelineState(session, runners) };
}

function mapReplaySummary(raw: BackendReplaySummary): ReplayHistoryItem {
  if (raw.status !== "completed") throw new Error("回放记录状态无效");
  const role = typeof raw.dlc_role === "string" ? raw.dlc_role : "未标注 DLC";
  const profile = typeof raw.dlc_profile === "string" ? raw.dlc_profile : "";
  return {
    replayId: raw.replay_id,
    title: typeof raw.title === "string" && raw.title.trim() ? raw.title : `回放 ${raw.replay_id.slice(0, 8)}`,
    completedAt: typeof raw.completed_at === "string" ? raw.completed_at : null,
    dlc: profile ? `${role} · ${profile}` : role,
    cycleCount: typeof raw.cycle_count === "number" && raw.cycle_count >= 0 ? raw.cycle_count : 0,
    status: "completed",
  };
}

export const api = {
  state: () => j<BackendFullState>("/api/state").then(mapFullState),
  chat: (message: string) => j<ChatResult>("/api/chat", json({ message })),
  manual: (action: Record<string, unknown>) =>
    j<ManualResult>("/api/manual", json(action)),
  estop: () => j<ManualResult>("/api/estop", json({})),
  resume: () => j<ManualResult>("/api/resume", json({})),
  clearHistory: () => j<{ ok: boolean }>("/api/history/clear", json({})),
  network: () => j<NetworkInfo>("/api/network"),
  deviceChannels: (
    channels: Record<string, { name?: string; location?: string; baseline?: number }>,
  ) => j<{ ok: boolean }>("/api/device/channels", json(channels)),
  setChannelEnabled: (channel: "A" | "B", enabled: boolean) =>
    j<{ ok: boolean }>("/api/device/channels/enabled", json({ channel, enabled })),
  setChannelCap: (channel: "A" | "B", value: number) =>
    j<{ ok: boolean; user_caps?: Record<string, number> }>(
      "/api/device/channels/cap",
      json({ channel, value }),
    ),
  reportLayout: (body: { sidebar_w: number; control_w: number; inner_width: number; zoom: number }) =>
    j<{ ok: boolean; layout?: Record<string, number> }>("/api/layout", json(body)),
  setSensor: (key: "camera" | "audio", enabled: boolean) =>
    j<{ ok: boolean; sensors?: { camera: boolean; audio: boolean } }>(
      "/api/sensors",
      json({ [key]: enabled }),
    ),
  setProfile: (role: string, profile: string) =>
    j<{ ok: boolean; role?: string; profile?: string }>(
      "/api/character/profile",
      json({ role, profile }),
    ),
  setNick: (nick: string) =>
    j<{ ok: boolean }>("/api/character/nick", json({ nick })),
  importDlc: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return j<{
      ok: boolean;
      dir?: string;
      files?: string[];
      role?: string | null;
      profile?: string | null;
    }>("/api/dlc/import", { method: "POST", body: fd });
  },
  storyImport: (file: File, encoding: StorySourceSummary["encoding"]) => {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("encoding", encoding);
    return j<{ source: StorySourceSummary; analysis: StoryAnalysisDetail }>("/api/story/import", {
      method: "POST",
      body: fd,
    });
  },
  storyAnalysis: (sourceId: string) =>
    j<StoryAnalysisDetail>(`/api/story/${encodeURIComponent(sourceId)}/analysis`),
  storyChapters: (sourceId: string) =>
    j<{ source: StorySourceSummary; analysis: StoryAnalysisDetail; chapters: StoryChapterSummary[] }>(
      `/api/story/${encodeURIComponent(sourceId)}/chapters`,
    ),
  storyPreparation: (sourceId: string) =>
    j<StoryPreparationState>(`/api/story/${encodeURIComponent(sourceId)}/preparation`),
  storyLoadAdjustments: (sourceId: string, file: File) => {
    const body = new FormData(); body.append("file", file);
    return j<{ loaded_units: number }>(`/api/story/${encodeURIComponent(sourceId)}/adjustments/load`, { method: "POST", body });
  },
  storyPrepare: (sourceId: string, operationId: string) =>
    j<StoryPreparationState>(`/api/story/${encodeURIComponent(sourceId)}/preparation`, json({ operation_id: operationId })),
  storyCancelPreparation: (sourceId: string, taskId: string) =>
    j<StoryPreparationState>(`/api/story/${encodeURIComponent(sourceId)}/preparation/cancel`, json({ task_id: taskId })),
  storyPlay: (sourceId: string, chapterId: string, speed: "standard", start: StoryStartRequest) =>
    j<NovelSessionState>(
      `/api/story/${encodeURIComponent(sourceId)}/chapters/${encodeURIComponent(chapterId)}/play`,
      json({ speed, ...start }),
    ),
  storyReader: () =>
    j<StoryReaderResponse>("/api/story/reader"),
  storyReaderText: (start: number, end: number) =>
    j<ReaderTextSlice>(`/api/story/reader/text?start=${start}&end=${end}`),
  storyPrevious: () => j<NovelSessionState>("/api/story/previous", { method: "POST" }),
  storyNext: () => j<NovelSessionState>("/api/story/next", json({})),
  storyPause: () => j<NovelSessionState>("/api/story/pause", json({})),
  storyOutputMultiplier: (sessionId: string, channel: OutputChannel, percent: number) => j<NovelSessionState>(
    `/api/story/sessions/${encodeURIComponent(sessionId)}/output-multiplier`, json({ channel, output_percent: percent })),
  storyResume: (from: "current" | "chapter_start" | "beginning") =>
    j<NovelSessionState>("/api/story/resume", json({ from })),
  storyFinish: () => j<StoryFinishResult>("/api/story/finish", json({})),
  setAutopilot: (enabled: boolean) =>
    j<{ ok: boolean }>("/api/autopilot", json({ enabled })),
  timelineStart: () =>
    j<BackendSessionState>("/api/session/start", json({})).then((session) => mapTimelineState(session)),
  timelinePause: () =>
    j<BackendSessionState>("/api/session/pause", json({})).then((session) => mapTimelineState(session)),
  timelineResume: () =>
    j<BackendSessionState>("/api/session/resume", json({})).then((session) => mapTimelineState(session)),
  timelineFinish: () =>
    j<BackendReplaySummary>("/api/session/finish", json({})).then(mapReplaySummary),
  replays: () => j<BackendReplaySummary[]>("/api/replays").then((items) => items.map(mapReplaySummary)),
  replayPlay: (replayId: string) =>
    j<BackendSessionState>(`/api/replays/${encodeURIComponent(replayId)}/play`, json({})).then((session) => mapTimelineState(session)),
  replayPause: () =>
    j<BackendSessionState>("/api/replays/playback/pause", json({})).then((session) => mapTimelineState(session)),
  replayResume: () =>
    j<BackendSessionState>("/api/replays/playback/resume", json({})).then((session) => mapTimelineState(session)),
  replayStop: () =>
    j<BackendSessionState>("/api/replays/playback/stop", json({})).then((session) => mapTimelineState(session)),
  replayDownloadUrl: (replayId: string) => `/api/replays/${encodeURIComponent(replayId)}/download`,
  getLlm: () =>
    j<{
      base_url: string;
      model: string;
      api_key_masked: string;
      has_key: boolean;
      saved: boolean;
    }>("/api/settings/llm"),
  setLlm: (body: { api_key: string; base_url: string; model: string }) =>
    j<{ ok: boolean; model?: string }>("/api/settings/llm", json(body)),
  testLlm: (body: { api_key: string; base_url: string; model: string }) =>
    j<{ ok: boolean; error?: string; detail?: string }>(
      "/api/settings/llm/test",
      json(body),
    ),
};
