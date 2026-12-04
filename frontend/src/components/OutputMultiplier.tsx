import { useEffect, useRef, useState } from "react";
import type { OutputChannel } from "../types";

interface Props {
  channel: OutputChannel;
  percent: number;
  disabled?: boolean;
  apply: (percent: number) => Promise<void>;
}

export default function OutputMultiplier({ channel, percent, disabled, apply }: Props) {
  const [draft, setDraft] = useState<number | null>(null);
  const [error, setError] = useState("");
  const queued = useRef<number | null>(null);
  const sending = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; queued.current = null; };
  }, []);

  async function change(value: number) {
    setDraft(value);
    setError("");
    queued.current = value;
    if (sending.current) return;
    sending.current = true;
    try {
      while (queued.current !== null) {
        const next = queued.current;
        queued.current = null;
        try {
          await apply(next);
        } catch (cause) {
          if (mounted.current && queued.current === null) {
            setError(cause instanceof Error ? cause.message : "输出倍数更新失败");
          }
        }
      }
    } finally {
      sending.current = false;
      if (mounted.current) setDraft(null);
    }
  }

  const value = draft ?? percent;
  const label = `${(value / 100).toFixed(2)}×`;
  return <div className="space-y-1">
    <label className="flex max-w-sm items-center gap-3 text-sm text-muted">
      <span className="shrink-0">{channel} 输出倍数</span>
      <input type="range" min={50} max={150} step={5} value={value} disabled={disabled}
        aria-label={`${channel} 通道输出倍数`} aria-valuetext={label} className="min-w-0 flex-1 accent-accent"
        onChange={event => void change(event.target.valueAsNumber)} />
      <span aria-hidden="true" className="w-12 text-right font-semibold tabular-nums text-text">{label}</span>
    </label>
    {error && <p role="alert" className="text-xs text-bad">{error}</p>}
  </div>;
}
