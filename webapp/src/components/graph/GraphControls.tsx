/** Graph toolbar: follow / returns toggles + zoom cluster with a fixed readout. */

import { Icon } from "../Icons";

export interface GraphControlsProps {
  scale: number;
  canZoomIn: boolean;
  canZoomOut: boolean;
  follow: boolean;
  returns: boolean;
  onZoomIn(): void;
  onZoomOut(): void;
  onZoomReset(): void;
  onFit(): void;
  onToggleFollow(): void;
  onToggleReturns(): void;
}

/** `1×` for exact values, `0.9×` below it — always with the same width. */
export function formatScale(scale: number): string {
  const rounded = Math.round(scale * 100) / 100;
  const text = rounded >= 1 ? String(rounded) : rounded.toFixed(2);
  return `${text.replace(/0$/, "")}×`;
}

export function GraphControls({
  scale,
  canZoomIn,
  canZoomOut,
  follow,
  returns,
  onZoomIn,
  onZoomOut,
  onZoomReset,
  onFit,
  onToggleFollow,
  onToggleReturns,
}: GraphControlsProps) {
  return (
    <div className="graph-toolbar">
      <div className="graph-toolbar-group">
        <button
          type="button"
          className="graph-toggle"
          aria-pressed={follow}
          onClick={onToggleFollow}
          title="Держать текущий этап в центре"
        >
          <span
            className="graph-toggle-dot"
            aria-hidden="true"
            data-live={follow ? "true" : undefined}
          />
          Следовать
        </button>
        <button
          type="button"
          className="graph-toggle"
          aria-pressed={returns}
          onClick={onToggleReturns}
          title="Показать возвраты на предыдущий этап"
        >
          Возвраты
        </button>
      </div>

      <div className="graph-zoom" role="group" aria-label="Масштаб графа">
        <button
          type="button"
          className="graph-zoom-btn"
          aria-label="Уменьшить масштаб"
          title="Уменьшить (−)"
          disabled={!canZoomOut}
          onClick={onZoomOut}
        >
          −
        </button>
        <button
          type="button"
          className="graph-zoom-readout"
          aria-label={`Масштаб ${formatScale(scale)}, сбросить`}
          title="Сбросить масштаб (0)"
          onClick={onZoomReset}
        >
          {formatScale(scale)}
        </button>
        <button
          type="button"
          className="graph-zoom-btn"
          aria-label="Увеличить масштаб"
          title="Увеличить (+)"
          disabled={!canZoomIn}
          onClick={onZoomIn}
        >
          +
        </button>
        <button
          type="button"
          className="graph-zoom-btn graph-zoom-fit"
          aria-label="Вписать граф в экран"
          title="Вписать (F)"
          onClick={onFit}
        >
          <Icon name="graph" size={14} />
        </button>
      </div>
    </div>
  );
}
