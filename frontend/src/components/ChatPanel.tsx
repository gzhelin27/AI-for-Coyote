import PresentationPreview from "./PresentationPreview";
import PresentationControls from "./PresentationControls";
import OutputMultiplier from "./OutputMultiplier";
import { useEffect, useMemo, useRef, useState } from "react";
import { api, mapStoryError, storyErrorMessage } from "../api";
import { refreshAppState } from "../stateRefresh";
import { buildNovelMessages, finishNovelMessages, novelBubbleId, novelNextControl } from "../storyChat";
import { useApp, useChat, type ChatMsg, type NovelChannelDisplay } from "../store";
import { LEVEL_BADGE_CLS, LEVEL_LABELS } from "../roleTheme";
import type { DisplayedUnitRange } from "../types";

const MAX_READER_SLICE = 8192;

function isNovelActive(status: string | undefined): boolean {
  return status === "planning" || status === "running" || status === "paused" || status === "finishing";
}

function isReaderTranscriptActive(status: string | undefined): boolean {
  return status === "running" || status === "paused" || status === "finishing";
}

function currentChannelOutput(
  patterns: Record<"A" | "B", string | null> | undefined,
  current: Record<"A" | "B", number> | undefined,
): NovelChannelDisplay {
  return {
    A: { pattern: patterns?.A ?? "无波形", strength: current?.A ?? 0 },
    B: { pattern: patterns?.B ?? "无波形", strength: current?.B ?? 0 },
  };
}

async function readDisplayedUnit(start: number, end: number): Promise<string> {
  let cursor = start;
  let text = "";
  while (cursor < end) {
    const slice = await api.storyReaderText(cursor, Math.min(end, cursor + MAX_READER_SLICE));
    if (slice.end <= cursor) throw new Error("无法读取当前正文片段");
    text += slice.text;
    cursor = slice.end;
  }
  return text;
}

export default function ChatPanel() {
  const appState = useApp((st) => st.state);
  const messages = useChat((st) => st.messages);
  const pushMsg = useChat((st) => st.push);
  const replaceMessages = useChat((st) => st.replace);
  const clearChat = useChat((st) => st.clear);
  const busy = useChat((st) => st.busy);
  const setBusy = useChat((st) => st.setBusy);
  const timeline = appState?.timeline;
  const storySession = appState?.story.session;
  const presentation = appState?.story.selected_source?.content_type === "presentation";
  const currentChapterIndex = storySession?.chapter_id == null
    ? -1
    : (appState?.story.chapters.findIndex((chapter) => chapter.chapter_id === storySession.chapter_id) ?? -1);
  const hasFollowingChapter = currentChapterIndex >= 0
    && currentChapterIndex < (appState?.story.chapters.length ?? 0) - 1;
  const paired = appState?.relay.status === "paired";
  const enabled = appState?.enabled_channels;
  const role = appState?.role ?? "触手";
  const profile = appState?.profile ?? "纯爱";
  const level = appState?.profile_level ?? "中";
  const novelActive = isNovelActive(storySession?.status);
  const transcriptActive = isReaderTranscriptActive(storySession?.status);
  const showConversation = paired || (novelActive && appState?.dry_run === true);
  const [pairUrl, setPairUrl] = useState("");
  const [input, setInput] = useState("");
  const [sendError, setSendError] = useState("");
  const [novelError, setNovelError] = useState("");
  const [novelPending, setNovelPending] = useState(false);
  const [displayedRanges, setDisplayedRanges] = useState<DisplayedUnitRange[]>([]);
  const [displayedTexts, setDisplayedTexts] = useState<Record<string, string>>({});
  const readerScopeRef = useRef<string | null>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const lastNovelBubbleRef = useRef<string | null>(null);
  const lastOrdinaryMessageRef = useRef<string | null>(null);

  const roleKeyRef = useRef(`${role}·${profile}`);
  useEffect(() => {
    const key = `${role}·${profile}`;
    if (roleKeyRef.current !== key) {
      roleKeyRef.current = key;
      pushMsg({ role: "sys", text: `—— 已切换至 ${role} · ${LEVEL_LABELS[level] ?? level} ——` });
    }
  }, [role, profile, level, pushMsg]);

  useEffect(() => {
    const last = messages[messages.length - 1];
    if (!last) return;
    if (last.kind === "novel") {
      if (lastNovelBubbleRef.current === last.id) return;
      lastNovelBubbleRef.current = last.id ?? null;
      boxRef.current?.scrollTo({ top: boxRef.current.scrollHeight });
      return;
    }
    if (last.kind === "novel-divider" || last.kind === "novel-history-divider") return;
    const key = last.id ?? `${messages.length}:${last.role}:${last.text}`;
    if (lastOrdinaryMessageRef.current === key) return;
    lastOrdinaryMessageRef.current = key;
    boxRef.current?.scrollTo({ top: boxRef.current.scrollHeight });
  }, [messages]);

  useEffect(() => {
    if (paired) return;
    api.network().then((network) => setPairUrl(network.pair_url ?? "")).catch(() => {});
  }, [paired]);

  const readerScope = transcriptActive && storySession?.hash_prefix && storySession.chapter_id
    ? `${storySession.hash_prefix}:${storySession.chapter_id}`
    : null;
  useEffect(() => {
    if (transcriptActive) return;
    readerScopeRef.current = null;
    setDisplayedRanges([]);
    setDisplayedTexts({});
  }, [transcriptActive]);
  useEffect(() => {
    const sourceHash = storySession?.hash_prefix;
    const chapterId = storySession?.chapter_id;
    if (!readerScope || !sourceHash || !chapterId) return;
    let cancelled = false;
    if (readerScopeRef.current !== readerScope) {
      readerScopeRef.current = readerScope;
      setDisplayedRanges([]);
      setDisplayedTexts({});
    }
    const loadDisplayedUnits = async () => {
      try {
        const reader = await api.storyReader();
        if (cancelled || reader.session.hash_prefix !== sourceHash || reader.session.chapter_id !== chapterId) return;
        setDisplayedRanges(reader.displayed_unit_ranges);
        for (const range of reader.displayed_unit_ranges) {
          const id = novelBubbleId(sourceHash, chapterId, range.scene_id);
          if (Object.prototype.hasOwnProperty.call(displayedTexts, id)) continue;
          const text = await readDisplayedUnit(range.start_offset, range.end_offset);
          if (cancelled) return;
          setDisplayedTexts((previous) => ({ ...previous, [id]: text }));
        }
      } catch (cause) {
        if (!cancelled) setNovelError(storyErrorMessage(cause));
      }
    };
    void loadDisplayedUnits();
    return () => { cancelled = true; };
  }, [readerScope, storySession?.hash_prefix, storySession?.chapter_id, storySession?.displayed_unit_count]);

  const output = useMemo(
    () => currentChannelOutput(appState?.patterns, appState?.current),
    [appState?.patterns, appState?.current],
  );
  const reconstructedMessages = useMemo(
    () => transcriptActive && storySession
      ? buildNovelMessages(messages, storySession, displayedRanges, displayedTexts, output)
      : messages,
    [displayedRanges, displayedTexts, messages, output, storySession, transcriptActive],
  );
  useEffect(() => {
    if (transcriptActive) replaceMessages(reconstructedMessages);
  }, [reconstructedMessages, replaceMessages, transcriptActive]);

  const sessionLabel = storySession?.status === "planning" ? "小说章节规划中"
    : storySession?.status === "running" ? "小说忠实阅读中"
      : storySession?.status === "paused" ? "小说阅读已暂停"
        : storySession?.status === "finishing" ? "小说章节保存中"
          : timeline?.mode === "replay" ? (timeline.status === "paused" ? "重放已暂停" : "重放中")
            : timeline?.status === "running" ? "自动运行中"
              : timeline?.status === "paused" ? "自动运行已暂停" : "手动对话";

  const send = async () => {
    const message = input.trim();
    if (!message || busy || novelActive) return;
    setInput("");
    setSendError("");
    pushMsg({ role: "user", text: message });
    setBusy(true);
    try {
      const result = await api.chat(message);
      const actions = (result.executed ?? []).map((item) => item.label).filter(Boolean);
      pushMsg({ role: "ai", text: result.line || "（AI 没有返回文字）", actions: actions.join("\n") });
    } catch (error) {
      const text = error instanceof Error ? error.message : "发送失败";
      setSendError(text);
      pushMsg({ role: "sys", text: `发送失败：${text}` });
    } finally {
      setBusy(false);
    }
  };

  const runNovelAction = async (action: () => Promise<unknown>) => {
    if (novelPending || busy) return;
    setNovelPending(true);
    setNovelError("");
    try {
      await action();
      await refreshAppState();
    } catch (cause) {
      setNovelError(storyErrorMessage(cause));
      await refreshAppState().catch(() => {});
    } finally {
      setNovelPending(false);
    }
  };

  const finishNovel = async () => {
    if (novelPending || busy || !storySession?.hash_prefix || !storySession.chapter_id) return;
    setNovelPending(true);
    setNovelError("");
    try {
      await api.storyFinish();
      replaceMessages(finishNovelMessages(reconstructedMessages, storySession.hash_prefix, storySession.chapter_id));
      await refreshAppState();
    } catch (cause) {
      setNovelError(storyErrorMessage(cause));
      await refreshAppState().catch(() => {});
    } finally {
      setNovelPending(false);
    }
  };

  const nextNovelUnit = async () => {
    if (novelPending || busy || !storySession?.hash_prefix || !storySession.chapter_id) return;
    setNovelPending(true);
    setNovelError("");
    try {
      await api.storyNext();
      await refreshAppState();
    } catch (cause) {
      setNovelError(storyErrorMessage(cause));
      await refreshAppState().catch(() => {});
    } finally {
      setNovelPending(false);
    }
  };

  const preparationError = novelActive && appState?.story.preparation.error_code === "preparation_conditions_changed"
    ? mapStoryError("preparation_conditions_changed") : "";
  const controlsDisabled = novelPending || busy;
  return <aside className="flex min-h-[340px] flex-col border-l border-line bg-ink2">
    <div className="chat-header flex flex-none items-center border-b border-line px-4 py-2">
      <div className="min-w-0 flex items-center gap-2 rounded-lg border border-line bg-panel2 px-2.5 py-1"><span className="text-[11px] text-faint">当前主题</span><span className="text-[12px] font-semibold text-text">{role}</span><span className={`rounded-md border px-1.5 py-px text-[10px] ${LEVEL_BADGE_CLS[level] ?? LEVEL_BADGE_CLS["中"]}`}>{LEVEL_LABELS[level] ?? level}</span></div>
      <div className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-2">
        <span className="min-w-0 break-words rounded-md border border-line bg-ink3 px-2 py-1 text-[11px] text-muted">{sessionLabel}</span>
        <span className="min-w-0 break-words rounded-md border border-line bg-ink3 px-2 py-1 text-[11px] text-warn">不改变原文剧情</span>
        <button onClick={() => { if (!window.confirm("清空对话历史？将清空聊天记录与 AI 的记忆上下文，设备强度不受影响。")) return; api.clearHistory().then(() => { clearChat(); pushMsg({ role: "sys", text: "—— 对话历史已清空 ——" }); }).catch(() => {}); }} className="rounded-md border border-line bg-panel2 px-2 py-1 text-[11px] text-muted transition-colors hover:border-line2 hover:text-text">清空</button>
      </div>
    </div>
    {presentation && <div className="min-h-0 flex-1 overflow-hidden"><PresentationPreview fill key={appState?.story.selected_source?.source_id} sourceId={appState?.story.selected_source?.source_id} sessionIndex={novelActive ? storySession?.current_unit_index ?? 0 : undefined} /></div>}
    {!presentation && (!showConversation ? <PairPrompt pairUrl={pairUrl} /> : <div ref={boxRef} className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto p-3.5">
      {enabled !== undefined && !enabled.A && !enabled.B && <div className="self-center rounded-xl border border-bad/50 bg-bad/10 px-3 py-2 text-center text-[11px] text-bad">⚠️ 所有通道都已关闭，AI 不会输出任何刺激——请在左侧通道卡打开至少一个通道</div>}
      {reconstructedMessages.filter((message) => !presentation || !novelActive || message.kind !== "novel" || message.id === novelBubbleId(storySession?.hash_prefix ?? "", storySession?.chapter_id ?? "", storySession?.current_scene_id ?? "")).map((message, index) => <ChatBubble key={message.id ?? `${message.role}:${index}`} message={message} />)}
    </div>)}
    {showConversation && (!presentation || novelActive) && <div className="flex-none border-t border-line p-3">
      {timeline?.sessionId && storySession && typeof storySession.output_percent === "object" && ["running", "paused"].includes(storySession.status) && <div className="mb-2 grid gap-2 sm:grid-cols-2">
        {(["A", "B"] as const).map(channel => <OutputMultiplier key={`${timeline.sessionId}-${channel}`}
          channel={channel} percent={storySession.output_percent?.[channel] ?? 100} disabled={novelPending}
          apply={async percent => {
            await api.storyOutputMultiplier(timeline.sessionId!, channel, percent);
            await refreshAppState();
          }} />)}
      </div>}
      {novelActive && presentation && <div aria-label="双通道输出状态" className="mb-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted">{(["A", "B"] as const).map((channel) => <span key={channel}>{channel} · {output[channel].pattern} · 强度 {output[channel].strength}</span>)}</div>}
      {novelActive && presentation ? <PresentationControls status={storySession?.status} page={(storySession?.current_unit_index ?? 0) + 1} total={storySession?.total_unit_count ?? 0} disabled={controlsDisabled} onPrevious={() => void runNovelAction(() => api.storyPrevious())} onNext={() => void nextNovelUnit()} onPause={() => void runNovelAction(() => api.storyPause())} onResume={() => void runNovelAction(() => api.storyResume("current"))} onFinish={() => void finishNovel()} /> : novelActive ? <NovelControls status={storySession?.status} hasNextUnit={storySession?.has_next === true} hasFollowingChapter={hasFollowingChapter} preparingNextChapter={novelPending && storySession?.has_next === false && hasFollowingChapter} disabled={controlsDisabled} onNext={() => void nextNovelUnit()} onPause={() => void runNovelAction(() => api.storyPause())} onResume={() => void runNovelAction(() => api.storyResume("current"))} onFinish={() => void finishNovel()} /> : <div className="flex items-end gap-2"><textarea value={input} onChange={(event) => setInput(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); void send(); } }} placeholder="输入你想对 AI 说的话…（Enter 发送，Shift+Enter 换行）" rows={2} disabled={busy} className="min-h-[58px] flex-1 resize-none rounded-lg border border-line bg-ink3 px-3 py-2 text-[13px] text-text outline-none placeholder:text-faint focus:border-accent disabled:opacity-60" /><button onClick={() => void send()} disabled={busy || !input.trim()} className="h-[58px] rounded-lg bg-accent px-4 text-[13px] font-semibold text-ink transition-opacity disabled:cursor-not-allowed disabled:opacity-40">{busy ? "生成中…" : "发送"}</button></div>}
      {(sendError || novelError || preparationError) && <div className="mt-1.5 text-[11px] text-bad">{sendError || novelError || preparationError}</div>}
    </div>}
  </aside>;
}

function PairPrompt({ pairUrl }: { pairUrl: string }) {
  return <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 px-6 py-6 text-center"><img src="/api/qrcode.png" alt="配对二维码" className="w-64 rounded-lg border border-line bg-white p-2" onError={(event) => ((event.target as HTMLImageElement).style.display = "none")} /><div className="mt-2 text-[13px] font-semibold text-muted">手机打开 DG-LAB 4.0 App 扫码配对</div><div className="mt-1 text-[11px] text-warn">⚠️ 配对后请在 App 里打开「输出」开关（解除屏蔽），否则设备不会有感觉</div>{pairUrl && <a href={pairUrl} target="_blank" rel="noreferrer" className="mt-0.5 block max-w-full break-all text-[10px] text-accent/80 hover:text-accent">{pairUrl}</a>}<div className="mt-1.5 text-[10px] text-faint">连接成功后 3 秒，AI 会主动开场</div></div>;
}

function ChatBubble({ message }: { message: ChatMsg }) {
  return <div className="flex flex-col"><div className={`max-w-[90%] whitespace-pre-wrap break-words rounded-xl px-3 py-2 text-[13px] leading-relaxed ${message.role === "user" ? "self-end border border-line2 bg-accent/15 rounded-br" : message.role === "ai" ? "self-start mr-auto border border-line bg-ink3 rounded-bl" : message.role === "novel" ? "self-start mr-auto border border-accent/40 bg-ink3 rounded-bl" : "self-center text-[11px] text-muted"}`}>{message.text}</div>{message.novelOutput && <div className="mt-1 grid max-w-[90%] grid-cols-2 gap-1 self-start text-[10px] text-muted"><span className="rounded border border-line bg-panel2 px-1.5 py-0.5">A · {message.novelOutput.A.pattern} · 强度 {message.novelOutput.A.strength}</span><span className="rounded border border-line bg-panel2 px-1.5 py-0.5">B · {message.novelOutput.B.pattern} · 强度 {message.novelOutput.B.strength}</span></div>}{message.actions && <div className={`mt-1 flex max-w-[90%] flex-wrap gap-1 border-t border-dashed border-line pt-1 ${message.role === "user" ? "self-end" : "self-start"}`}>{message.actions.split("\n").filter(Boolean).map((action, index) => <span key={index} className="rounded-md border border-line bg-panel2 px-1.5 py-0.5 text-[10px] text-accent2">{action}</span>)}</div>}</div>;
}

function NovelControls({ status, hasNextUnit, hasFollowingChapter, preparingNextChapter, disabled, onNext, onPause, onResume, onFinish }: { status: string | undefined; hasNextUnit: boolean; hasFollowingChapter: boolean; preparingNextChapter: boolean; disabled: boolean; onNext: () => void; onPause: () => void; onResume: () => void; onFinish: () => void }) {
  const next = novelNextControl(hasNextUnit, hasFollowingChapter, preparingNextChapter);
  if (status === "planning") return <div className="text-[12px] text-warn">正在生成并验证本章计划…</div>;
  if (status === "finishing") return <div className="text-[12px] text-muted">正在保存本章记录…</div>;
  return <div className="flex flex-wrap gap-2">{status === "running" && <button type="button" disabled={disabled} onClick={next.requestsNext ? onNext : onFinish} className="rounded-md bg-accent px-3 py-2 text-[12px] font-semibold text-ink disabled:opacity-45">{next.label}</button>}{status === "running" && <button type="button" disabled={disabled} onClick={onPause} className="rounded-md border border-line px-3 py-2 text-[12px] font-semibold text-text disabled:opacity-45">暂停</button>}{status === "paused" && <button type="button" disabled={disabled} onClick={onResume} className="rounded-md bg-accent px-3 py-2 text-[12px] font-semibold text-ink disabled:opacity-45">从当前位置继续</button>}<button type="button" disabled={disabled} onClick={onFinish} className="rounded-md bg-bad px-3 py-2 text-[12px] font-semibold text-white disabled:opacity-45">结束并保存</button></div>;
}
