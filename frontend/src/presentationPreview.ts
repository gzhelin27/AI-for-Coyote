export interface PreviewInfo {
  status: "missing" | "stored" | "ready";
  file_sha256?: string;
  page_count?: number;
}
export function previewPage(requested: number, total: number, sessionIndex?: number): number {
  const value = sessionIndex === undefined ? requested : sessionIndex + 1;
  return Math.max(1, Math.min(Math.max(1, total), Number.isFinite(value) ? Math.trunc(value) : 1));
}
export function previewImageUrl(hash: string, page: number): string {
  if (!/^[a-f0-9]{64}$/.test(hash) || !Number.isInteger(page) || page < 1) throw new Error("预览页码无效");
  return `/api/presentation/preview/${hash}/pages/${page}.png`;
}
const messages: Record<string, string> = {
  preview_powerpoint_busy: "PowerPoint 正在使用中。请自行关闭后重试生成；已有预览仍可查看。",
  preview_powerpoint_unavailable: "此电脑无法启动 PowerPoint。已有预览仍可查看。",
  preview_external_resources: "文稿含外部链接资源，未打开 PowerPoint。请使用已嵌入全部资源的本地副本。",
  preview_unsafe_content: "此文稿含宏、活动控件或不支持的关系，无法生成预览。",
  preview_source_mismatch: "此文件的文字或页序与当前阅读来源不一致，请选择原 PPTX。",
  preview_source_missing: "当前来源已失效，请重新导入。",
  preview_busy: "该文稿正在生成预览，请稍后刷新状态。",
  preview_timeout: "PowerPoint 导出超时，预览未完成。请检查 PowerPoint 后重试。",
  preview_missing: "预览不存在，请选择原 PPTX 补充预览。",
};
export async function previewRequest(url: string, init?: RequestInit): Promise<PreviewInfo> {
  const response = await fetch(url, init);
  const result = await response.json();
  if (!response.ok) throw new Error(messages[result.code] ?? "预览生成失败，请检查 PowerPoint 后重试。文字分析仍保留。");
  return result as PreviewInfo;
}
