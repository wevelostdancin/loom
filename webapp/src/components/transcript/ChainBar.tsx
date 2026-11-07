/**
 * Plan progress strip in the mission shell (was: above the transcript).
 *
 * A chain run reports a real percent (finished steps / total steps, S6a), so
 * the strip is a determinate `role="progressbar"` whose width is that percent.
 * A run without a percent (a single pipeline, an old journal) keeps the
 * indeterminate animation: a fake 0% would claim knowledge there is none of.
 */
export interface ChainBarProps {
  label: string;
  meta: string;
  percent: number | null;
}

export function ChainBar({ label, meta, percent }: ChainBarProps) {
  if (percent === null) {
    return (
      <div className="tx-chain" role="status" aria-live="polite">
        <span className="tx-chain-label">{label}</span>
        <span className="tx-chain-bar" aria-hidden="true">
          <i />
        </span>
        {meta ? <span className="tx-chain-meta">{meta}</span> : null}
      </div>
    );
  }
  return (
    <div className="tx-chain" role="status" aria-live="polite">
      <span className="tx-chain-label">{label}</span>
      <span
        className="tx-chain-bar tx-chain-bar-determinate"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        aria-label="Прогресс плана"
      >
        <i style={{ width: `${percent}%` }} />
      </span>
      {meta ? <span className="tx-chain-meta">{meta}</span> : null}
    </div>
  );
}
