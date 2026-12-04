import PresentationPreview from "./PresentationPreview";
import { useEffect, useRef, useState } from "react";
import { api, mapStoryError, storyErrorMessage } from "../api";
import { refreshAppState } from "../stateRefresh";
import { useApp } from "../store";
import { isStoryReady } from "../storyUi";
import { canStartLocally, explicitStoryStart, PreparationPage, preparationLabel } from "../storyPreparation";
import type { StoryStartRequest } from "../types";

/** Management only. Each manual next unit remains in ChatPanel. */
export default function NovelReader() {
  const story = useApp((item) => item.state?.story);
  const [chapterId, setChapterId] = useState("");
  const [pending, setPending] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const csvInput = useRef<HTMLInputElement>(null);
  const page = useRef(new PreparationPage());
  const busy = useRef(false);
  const sourceId = story?.selected_source?.source_id ?? null;
  const currentSource = useRef(sourceId);
  currentSource.current = sourceId;
  const preparation = story?.preparation;
  const session = story?.session;
  const analysis = story?.analysis;

  useEffect(() => {
    page.current.invalidate();
    busy.current = false;
    setPending(false); setCancelling(false); setError(""); setNotice("");
    return () => { page.current.invalidate(); busy.current = false; };
  }, [sourceId]);

  useEffect(() => {
    if (story?.chapters.length && !story.chapters.some((chapter) => chapter.chapter_id === chapterId)) setChapterId(story.chapters[0].chapter_id);
  }, [story?.chapters, chapterId]);

  const play = async (source: string, chapter: string, start: StoryStartRequest, epoch: number) => {
    busy.current = true; setPending(true);
    try { await api.storyPlay(source, chapter, "standard", start); await refreshAppState(); }
    catch (cause) { if (epoch === page.current.epoch && currentSource.current === source) setError(storyErrorMessage(cause)); }
    finally { if (epoch === page.current.epoch && currentSource.current === source) { busy.current = false; setPending(false); } }
  };

  useEffect(() => {
    if (!preparation || pending) return;
    // Consume synchronously before invoking the async API: duplicate effects cannot start again.
    const action = page.current.consume(preparation, sourceId);
    if (action && sourceId) void play(sourceId, action.chapterId, action.start, page.current.epoch);
  }, [preparation, sourceId, pending]);

  const start = async () => {
    if (!sourceId || !preparation || !chapterId || busy.current || cancelling) return;
    const source = sourceId;
    const startOperationId = crypto.randomUUID();
    const ticket = page.current.begin(source, chapterId, startOperationId);
    const operationId = crypto.randomUUID();
    busy.current = true; setPending(true); setError("");
    if (canStartLocally(preparation)) {
      page.current.invalidate();
      await play(source, chapterId, explicitStoryStart(preparation, startOperationId), page.current.epoch);
      return;
    }
    try {
      const response = await api.storyPrepare(source, operationId);
      const result = page.current.accept(ticket, response, currentSource.current);
      if (result === "cancel" && response.task_id) {
        await api.storyCancelPreparation(source, response.task_id);
        await refreshAppState();
      } else if (result === "accept") {
        await refreshAppState();
      }
    } catch (cause) {
      const ownsCurrentPage = currentSource.current === source
        && (ticket.epoch === page.current.epoch || (ticket.cancel && page.current.epoch === ticket.epoch + 1));
      if (ownsCurrentPage) { page.current.intent = null; setError(storyErrorMessage(cause)); }
    } finally {
      // HTTP has settled even when the server accepted work but its response was lost.
      page.current.settle(ticket);
      if (ticket.epoch === page.current.epoch && currentSource.current === source) { busy.current = false; setPending(false); }
      if (ticket.cancel && page.current.epoch === ticket.epoch + 1 && currentSource.current === source) setCancelling(false);
    }
  };

  const loadAdjustments = async (file: File) => {
    if (!sourceId || busy.current || cancelling || session?.status !== "idle" || preparation?.status !== "ready") return;
    const source = sourceId;
    page.current.invalidate();
    const epoch = page.current.epoch;
    busy.current = true; setPending(true); setError(""); setNotice("");
    try {
      const result = await api.storyLoadAdjustments(source, file);
      await refreshAppState();
      if (epoch === page.current.epoch && currentSource.current === source) setNotice(`已加载 ${result.loaded_units} 段本地调整；实际输出仍受安全限制。`);
    } catch (cause) {
      if (epoch === page.current.epoch && currentSource.current === source) setError(storyErrorMessage(cause));
    } finally {
      if (epoch === page.current.epoch && currentSource.current === source) { busy.current = false; setPending(false); }
    }
  };

  const cancel = async () => {
    // Mark an unresolved prepare ticket first. Its late response may only cancel the returned task.
    const wasSubmitting = page.current.awaitingResponse;
    const taskId = wasSubmitting ? null : page.current.intent?.taskId ?? preparation?.task_id;
    page.current.invalidate(true);
    busy.current = false; setPending(false); setCancelling(true); setError("");
    const epoch = page.current.epoch;
    if (!sourceId || (!taskId && wasSubmitting)) return;
    try { if (taskId) await api.storyCancelPreparation(sourceId!, taskId); await refreshAppState(); }
    catch (cause) { if (page.current.epoch === epoch) setError(storyErrorMessage(cause)); }
    finally { if (page.current.epoch === epoch) setCancelling(false); }
  };

  if (!story?.selected_source) return <ReaderShell><PresentationPreview /><p className="text-sm text-muted">执行阅读计划请先在左侧导入本地原文。</p></ReaderShell>;
  if (!analysis || !isStoryReady(analysis.status)) return <ReaderShell><p className="text-sm text-muted">离线分析就绪后才可选择章节并启动忠实阅读。</p></ReaderShell>;
  const activePreparation = preparation && ["preparing", "validating", "cancelling"].includes(preparation.status);
  const local = preparation && canStartLocally(preparation);
  const retry = preparation && ["cancelled", "failed"].includes(preparation.status);
  return <ReaderShell>
    <header className="flex flex-wrap items-baseline justify-between gap-2 border-b border-line pb-3">
      <div><h1 className="text-base font-semibold text-text">{story.selected_source.filename}</h1><p className="mt-1 text-[11px] text-muted">分析版本 {analysis.analysis_version} · 原文标识 {analysis.hash_prefix}</p></div>
      <span className="rounded-md border border-line bg-ink3 px-2 py-1 text-[11px] text-ok">离线分析已验证</span>
    </header>
    {story.selected_source.content_type === "presentation" && <p className="text-sm text-muted">PPTX 完整预览位于中间区域 · {story.selected_source.page_count} 页；每页对应 CSV 的一行，原页序保持不变。</p>}
    {preparation && <p role="status" className="text-sm text-muted">{cancelling ? "取消中 · " : ""}{pending ? "正在提交… · " : ""}{preparationLabel(preparation)}</p>}
    {preparation?.adjustments_error && <p role="alert" className="text-[12px] text-bad">{mapStoryError(preparation.adjustments_error)}。请加载当前 CSV 后再开始阅读。</p>}
    {preparation?.error_code && <p className="text-[12px] text-bad">{mapStoryError(preparation.error_code)}</p>}
    {session?.status === "idle" && <>
      <div className="mt-2 grid gap-3 sm:grid-cols-2"><label className="text-[12px] text-muted">起始章节<select value={chapterId} disabled={pending || !!activePreparation || cancelling} onChange={(event) => setChapterId(event.target.value)} className="mt-1 w-full rounded-md border border-line bg-ink3 px-2 py-2 text-text">{story.chapters.map((chapter) => <option key={chapter.chapter_id} value={chapter.chapter_id}>第 {chapter.index + 1} 章 {chapter.title || chapter.summary}</option>)}</select></label>
      <div className="flex items-end gap-2"><button type="button" disabled={pending || !!activePreparation || cancelling || !chapterId || !!preparation?.adjustments_error} onClick={() => void start()} className="rounded-md bg-accent px-3 py-2 text-[12px] font-semibold text-ink disabled:opacity-45">{local ? "开始阅读" : retry ? "继续准备" : "准备全书并开始阅读"}</button>
      {(activePreparation || (pending && page.current.awaitingResponse)) && <button type="button" disabled={cancelling || preparation?.status === "cancelling"} onClick={() => void cancel()} className="text-sm text-muted">取消准备</button>}</div></div>
      {!local && <p className="text-[12px] text-muted">首次会提前调用模型准备整本书，可能耗时并产生费用；成功部分可续做</p>}
      {local && preparation?.status === "missing" && <p className="text-[12px] text-muted">缓存已完整保存；点击开始阅读会在本地验证，不调用模型。</p>}
    </>}
    {session?.status !== "idle" && <div className="rounded-lg border border-line bg-ink2 p-3 text-sm text-muted">小说会话位于左侧聊天窗。请在那里使用下一段、暂停/继续与结束并保存。</div>}
    {preparation?.adjustments_path && <div className="rounded-lg border border-line bg-ink2 p-3 text-[12px] text-muted">
      <p className="break-all">本地 CSV：{preparation.adjustments_path}</p>
      <p className="mt-1">用 Excel 修改 A_target / B_target，0 表示停止；保存为 CSV UTF-8。结束阅读会话后选择文件加载；整份通过才生效，以后打开同一本书会自动恢复已加载值。</p>
      <button type="button" disabled={pending || cancelling || session?.status !== "idle" || preparation.status !== "ready"} onClick={() => csvInput.current?.click()} className="mt-2 rounded-md border border-line px-3 py-2 text-text disabled:opacity-45">加载 CSV</button>
      <input ref={csvInput} type="file" accept=".csv,text/csv" className="hidden" aria-label="选择本地调整 CSV" onChange={(event) => { const file = event.target.files?.[0]; event.target.value = ""; if (file) void loadAdjustments(file); }} />
      <p className="mt-1">{preparation.adjusted_units ? `已加载本地调整：${preparation.adjusted_units} 段` : "未加载本地调整"}</p>
    </div>}
    {notice && <p role="status" className="text-[12px] text-ok">{notice}</p>}
    {error && <p role="alert" className="text-[12px] text-bad">{error}</p>}
  </ReaderShell>;
}
function ReaderShell({ children }: { children: React.ReactNode }) {
  return <section className="mx-auto flex max-w-3xl flex-col gap-3 rounded-[14px] border border-line bg-panel p-4">{children}</section>;
}
