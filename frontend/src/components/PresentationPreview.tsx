import { useEffect, useRef, useState } from "react";
import { previewImageUrl, previewPage, previewRequest, type PreviewInfo } from "../presentationPreview";

interface Props { sourceId?: string; sessionIndex?: number; fill?: boolean; }
const lastKey = "coyote-presentation-preview";
const button = "rounded-md border border-line px-3 py-2 text-[12px] text-text disabled:opacity-40";
function saved(key: string): string | null { try { return localStorage.getItem(key); } catch { return null; } }
function save(key: string, value: string) { try { localStorage.setItem(key, value); } catch { /* Storage is optional. */ } }

/** Pure browsing never calls story play/next/previous or any device API. */
export default function PresentationPreview({ sourceId, sessionIndex, fill = false }: Props) {
  const [info, setInfo] = useState<PreviewInfo>({ status: "missing" });
  const [requested, setRequested] = useState(1);
  const [jump, setJump] = useState("1");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [imageError, setImageError] = useState(false);
  const [fullscreen, setFullscreen] = useState(false);
  const container = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const epoch = useRef(0);
  const operation = useRef(false);
  const currentPage = previewPage(requested, info.page_count ?? 1, sessionIndex);
  const hash = info.file_sha256;
  const accept = (value: PreviewInfo) => {
    setInfo(value); setImageError(false);
    if (value.file_sha256) {
      save(lastKey, value.file_sha256);
      setRequested(previewPage(Number(saved(`${lastKey}:${value.file_sha256}`) ?? 1), value.page_count ?? 1));
    }
  };
  useEffect(() => {
    const ticket = ++epoch.current;
    operation.current = false; setPending(false); setError(""); setInfo({ status: "missing" });
    const previous = saved(lastKey);
    const url = sourceId ? `/api/story/${encodeURIComponent(sourceId)}/preview` : previous && /^[a-f0-9]{64}$/.test(previous) ? `/api/presentation/preview/${previous}` : null;
    if (url) void previewRequest(url).then(value => { if (epoch.current === ticket) accept(value); }).catch(cause => { if (epoch.current === ticket) setError(String(cause.message)); });
    return () => { ++epoch.current; };
  }, [sourceId]);
  useEffect(() => { setJump(String(currentPage)); setImageError(false); if (hash) save(`${lastKey}:${hash}`, String(currentPage)); }, [currentPage, hash]);
  useEffect(() => {
    const change = () => setFullscreen(document.fullscreenElement === container.current);
    document.addEventListener("fullscreenchange", change);
    return () => document.removeEventListener("fullscreenchange", change);
  }, []);
  const run = async (action: () => Promise<PreviewInfo>) => {
    if (operation.current) return;
    const ticket = ++epoch.current;
    operation.current = true; setPending(true); setError("");
    try { const result = await action(); if (ticket === epoch.current) accept(result); }
    catch (cause) { if (ticket === epoch.current) setError(cause instanceof Error ? cause.message : "预览失败"); }
    finally { if (ticket === epoch.current) { operation.current = false; setPending(false); } }
  };
  const upload = (file: File) => void run(async () => {
    const form = new FormData(); form.append("file", file);
    if (sourceId) form.append("source_id", sourceId);
    return previewRequest("/api/presentation/preview", { method: "POST", body: form });
  });
  const toggleFullscreen = async () => {
    try { if (document.fullscreenElement) await document.exitFullscreen(); else await container.current?.requestFullscreen(); }
    catch { setError("浏览器未允许全屏，请使用窗口最大化查看。"); }
  };
  return <div ref={container} className={`flex min-h-0 flex-col gap-2 bg-ink2 p-3 ${fullscreen ? "h-screen w-screen" : fill ? "h-full" : ""}`}>
    <div className="flex flex-none flex-wrap items-center gap-2">
      <strong className="text-sm text-text">完整幻灯片预览</strong>
      <span className="text-[11px] text-muted">静态页面 · 语义分析仅使用文字</span>
      <button type="button" className={button} disabled={pending} onClick={() => input.current?.click()}>{sourceId ? "补充原 PPTX 预览" : "打开本地 PPTX 预览"}</button>
      <input ref={input} type="file" accept=".pptx" aria-label="选择预览 PPTX" className="hidden" onChange={event => { const file = event.target.files?.[0]; event.target.value = ""; if (file) upload(file); }} />
      {hash && info.status !== "ready" && <button type="button" className={button} disabled={pending} onClick={() => void run(() => previewRequest(`/api/presentation/preview/${hash}/render`, { method: "POST" }))}>生成高清预览</button>}
      {hash && <button type="button" className={button} disabled={pending} onClick={() => void run(() => previewRequest(`/api/presentation/preview/${hash}`))}>刷新预览状态</button>}
    </div>
    {pending && <p role="status" className="text-sm text-muted">正在本机处理预览，大文稿可能需要几分钟；不会请求模型。</p>}
    {error && <p role="alert" className="text-sm text-bad">{error}</p>}
    {info.status === "missing" && <p className="text-sm text-muted">选择原始 PPTX 补充完整页面。现有文字分析和 CSV 会保留。</p>}
    {info.status === "stored" && <p className="text-sm text-muted">原文件已本地保存，点击“生成高清预览”。</p>}
    {info.status === "ready" && hash && <>
      <div className={`flex min-h-0 items-center justify-center overflow-hidden rounded border border-line bg-black ${fullscreen || fill ? "flex-1" : ""}`}>
        {imageError ? <p role="alert" className="p-8 text-sm text-bad">当前图片读取失败，请刷新预览状态后重试。</p> : <img key={`${hash}:${currentPage}`} src={previewImageUrl(hash, currentPage)} alt={`第 ${currentPage} 页完整幻灯片`} onError={() => setImageError(true)} className={`block w-full object-contain ${fullscreen || fill ? "h-full max-h-full" : "h-auto max-h-[76vh]"}`} />}
      </div>
      <div className="flex flex-none flex-wrap items-center gap-2">
        {sessionIndex === undefined && <>
        <button type="button" className={button} disabled={currentPage <= 1} onClick={() => setRequested(currentPage - 1)}>上一页</button>
        <span className="text-[12px] text-text">第 {currentPage} / {info.page_count} 页</span>
        <button type="button" className={button} disabled={sessionIndex !== undefined || currentPage >= (info.page_count ?? 0)} onClick={() => setRequested(currentPage + 1)}>下一页</button>
        <form className="flex gap-1" onSubmit={event => { event.preventDefault(); const page = previewPage(Number(jump), info.page_count ?? 1); setRequested(page); setJump(String(page)); }}>
          <input type="number" aria-label="跳转页码" min={1} max={info.page_count} value={jump} disabled={sessionIndex !== undefined} onChange={event => setJump(event.target.value)} className="w-16 rounded border border-line bg-ink3 px-2 text-text" />
          <button className={button} disabled={sessionIndex !== undefined}>跳转</button>
        </form>
        </>}
        <button type="button" className={button} onClick={() => void toggleFullscreen()}>{fullscreen ? "退出全屏" : "全屏"}</button>
      </div>
      {sessionIndex === undefined && <p className="text-[11px] text-muted">纯预览 · 不输出设备指令。页码与原 PPT、逐页分析和 CSV 行序一致。</p>}
    </>}
  </div>;
}
