import type { ChatMsg, NovelChannelDisplay } from "./store";
import type { DisplayedUnitRange } from "./types";

export interface NovelChatSession {
  status: string;
  hash_prefix: string | null;
  chapter_id: string | null;
  current_scene_id: string | null;
}

/** Stable across repeated state snapshots, but distinct for every source/chapter/scene. */
export function novelBubbleId(sourceHash: string, chapterId: string, sceneId: string): string {
  return `novel:${sourceHash}:${chapterId}:${sceneId}`;
}

/** Derive the reader action without predicting or caching future chapter content. */
export function novelNextControl(
  hasNextUnit: boolean,
  hasFollowingChapter: boolean,
  preparingNextChapter: boolean,
): { label: string; requestsNext: boolean } {
  if (preparingNextChapter) return { label: "正在准备下一章…", requestsNext: true };
  if (hasNextUnit || hasFollowingChapter) return { label: "下一段", requestsNext: true };
  return { label: "结束小说并保存", requestsNext: false };
}

function novelStartDividerId(sourceHash: string, chapterId: string): string {
  return `novel-divider:${sourceHash}:${chapterId}:start`;
}

/**
 * Build the visible reader transcript from public state only.  Novel bubbles are
 * rebuilt rather than appended imperatively, so WebSocket and HTTP refreshes are
 * idempotent and ordinary chat remains untouched.
 */
export function buildNovelMessages(
  existing: ChatMsg[],
  session: NovelChatSession,
  ranges: DisplayedUnitRange[],
  texts: Record<string, string>,
  currentOutput: NovelChannelDisplay | null,
): ChatMsg[] {
  const sourceHash = session.hash_prefix;
  const chapterId = session.chapter_id;
  // State broadcasts can complete a chapter transition before (or without) the
  // caller receiving its HTTP result. Freeze the previous displayed chapter here.
  const previousStart = existing.find((message) => message.kind === "novel-divider");
  const previousScope = previousStart?.id?.match(/^novel-divider:([^:]+):(.+):start$/);
  const retained = sourceHash && chapterId && previousScope
    && previousStart?.id !== novelStartDividerId(sourceHash, chapterId)
    ? finishNovelMessages(existing, previousScope[1], previousScope[2])
    : existing;
  const ordinary = retained.filter((message) => message.kind !== "novel" && message.kind !== "novel-divider");
  if (!sourceHash || !chapterId) return ordinary;

  const rebuilt: ChatMsg[] = [
    ...ordinary,
    {
      id: novelStartDividerId(sourceHash, chapterId),
      role: "sys",
      kind: "novel-divider",
      text: "—— 开始阅读 ——",
    },
  ];
  const seen = new Set<string>();
  for (const range of ranges) {
    const id = novelBubbleId(sourceHash, chapterId, range.scene_id);
    if (seen.has(id)) continue;
    seen.add(id);
    const text = texts[id];
    // Keep source order while a refreshed reader is still fetching earlier ranges.
    if (typeof text !== "string") break;
    rebuilt.push({
      id,
      role: "novel",
      kind: "novel",
      text,
      novelOutput: range.scene_id === session.current_scene_id ? currentOutput ?? undefined : undefined,
    });
  }
  return rebuilt;
}

/** Freeze the active transcript before the backend's finish response becomes idle. */
export function finishNovelMessages(
  messages: ChatMsg[],
  sourceHash: string,
  chapterId: string,
): ChatMsg[] {
  const occupiedIds = new Set(messages.map((message) => message.id).filter((id): id is string => typeof id === "string"));
  const historyId = (id: string | undefined): string | undefined => {
    if (!id) return id;
    const base = `novel-history:${id}`;
    let candidate = base;
    let retry = 2;
    while (occupiedIds.has(candidate)) candidate = `${base}:${retry++}`;
    occupiedIds.add(candidate);
    return candidate;
  };
  return [
    ...messages.map((message) => {
      if (message.kind === "novel") return { ...message, id: historyId(message.id), kind: "novel-history" as const };
      if (message.kind === "novel-divider") return { ...message, id: historyId(message.id), kind: "novel-history-divider" as const };
      return message;
    }),
    {
      id: historyId(`novel-divider:${sourceHash}:${chapterId}:end`),
      role: "sys" as const,
      kind: "novel-history-divider" as const,
      text: "—— 本章阅读结束并已保存 ——",
    },
  ];
}
