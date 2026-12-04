import type { StoryPreparationState, StoryStartRequest } from "./types";

export interface PreparationStartIntent {
  taskId: string; sourceId: string; generation: number; startRevision: number;
  chapterId: string; operationId: string;
}
export function consumePreparationStart(intent: PreparationStartIntent | null, state: StoryPreparationState, sourceId: string | null): { next: PreparationStartIntent | null; start: StoryStartRequest | null } {
  if (!intent) return { next: null, start: null };
  if (state.adjustments_error || sourceId !== intent.sourceId || state.source_id !== intent.sourceId || state.task_id !== intent.taskId || state.generation !== intent.generation || state.start_revision !== intent.startRevision || ["missing", "cancelling", "cancelled", "failed"].includes(state.status)) return { next: null, start: null };
  if (state.status !== "ready") return { next: intent, start: null };
  return { next: null, start: { start_operation_id: intent.operationId, expected_task_id: intent.taskId, expected_generation: intent.generation, expected_start_revision: intent.startRevision } };
}

interface PreparationTicket { epoch: number; sourceId: string; chapterId: string; operationId: string; cancel: boolean }
/** Owned by one mounted reader's ref. Tickets survive only to settle a pending cancellation. */
export class PreparationPage {
  intent: PreparationStartIntent | null = null;
  epoch = 0;
  private ticket: PreparationTicket | null = null;
  get awaitingResponse(): boolean { return this.ticket !== null; }
  begin(sourceId: string, chapterId: string, operationId: string): PreparationTicket {
    this.invalidate();
    return this.ticket = { epoch: this.epoch, sourceId, chapterId, operationId, cancel: false };
  }
  invalidate(cancel = false): void {
    if (cancel && this.ticket) this.ticket.cancel = true;
    this.epoch++;
    this.intent = null;
    this.ticket = null;
  }
  accept(ticket: PreparationTicket, state: StoryPreparationState, sourceId: string | null): "accept" | "cancel" | "ignore" {
    if (ticket.cancel) return "cancel";
    if (ticket.epoch !== this.epoch || ticket.sourceId !== sourceId || state.source_id !== sourceId) return "ignore";
    this.ticket = null;
    if (state.task_id) this.intent = { taskId: state.task_id, sourceId: ticket.sourceId, generation: state.generation, startRevision: state.start_revision, chapterId: ticket.chapterId, operationId: ticket.operationId };
    return "accept";
  }
  settle(ticket: PreparationTicket): void {
    if (this.ticket === ticket) this.ticket = null;
  }
  consume(state: StoryPreparationState, sourceId: string | null): { chapterId: string; start: StoryStartRequest } | null {
    const chapterId = this.intent?.chapterId;
    const result = consumePreparationStart(this.intent, state, sourceId);
    this.intent = result.next;
    return result.start && chapterId ? { chapterId, start: result.start } : null;
  }
}

export function explicitStoryStart(state: StoryPreparationState, operationId: string): StoryStartRequest {
  return state.status === "ready" && state.task_id ? {
    start_operation_id: operationId, expected_task_id: state.task_id,
    expected_generation: state.generation, expected_start_revision: state.start_revision,
  } : { start_operation_id: operationId };
}

export function canStartLocally(state: StoryPreparationState): boolean {
  return state.status === "ready" || (state.status === "missing" && state.total_units > 0 && state.saved_units === state.total_units);
}
export function preparationLabel(state: StoryPreparationState): string {
  const bound = (n: number, total: number) => Math.min(Math.max(0, n), Math.max(0, total));
  const names = { missing: "等待准备", preparing: "正在准备", validating: "正在验证", cancelling: "取消中", cancelled: "已取消，可继续准备", failed: "准备未完成，可继续准备", ready: "全书已验证" };
  const phase = state.phase === "retrying" ? ` · 正在重试（第 ${state.attempt} 次）` : state.phase === "splitting" ? " · 正在拆分批次" : "";
  const current = state.current_chapter_index === null ? "" : ` · 当前第 ${bound(state.current_chapter_index + 1, state.total_chapters)} 章`;
  const batch = state.batch_start === null || state.batch_end === null ? "" : ` · 批范围 ${state.batch_start + 1}–${state.batch_end}`;
  return `${names[state.status]} · 已保存/可复用 ${bound(state.saved_units, state.total_units)}/${Math.max(0, state.total_units)} 单元 · 已验证 ${bound(state.completed_chapters, state.total_chapters)}/${Math.max(0, state.total_chapters)} 章${current}${batch}${phase}`;
}
