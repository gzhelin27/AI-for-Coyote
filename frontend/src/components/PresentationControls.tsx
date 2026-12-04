interface Props {
  status: string | undefined; page: number; total: number; disabled: boolean;
  onPrevious: () => void; onNext: () => void; onPause: () => void;
  onResume: () => void; onFinish: () => void;
}
export default function PresentationControls({status, page, total, disabled, onPrevious, onNext, onPause, onResume, onFinish}: Props) {
  const button = "rounded-md border border-line px-3 py-2 text-[12px] font-semibold text-text disabled:opacity-45";
  return <div className="flex flex-wrap items-center gap-2">
    <span className="text-[12px] text-muted">第 {page} / {total} 页</span>
    <button type="button" className={button} disabled={disabled || status !== "running" || page <= 1} onClick={onPrevious}>上一页</button>
    <button type="button" className={button} disabled={disabled || status !== "running" || page >= total} onClick={onNext}>下一页</button>
    {status === "running" && <button type="button" className={button} disabled={disabled} onClick={onPause}>暂停</button>}
    {status === "paused" && <button type="button" className={button} disabled={disabled} onClick={onResume}>从当前页继续</button>}
    <button type="button" className={button} disabled={disabled || status === "finishing"} onClick={onFinish}>结束并保存</button>
  </div>;
}
