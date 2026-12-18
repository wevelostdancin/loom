import { Button } from "../ui/Button";
import "./ConnectionBanner.css";

/**
 * Visible SSE recovery (#plan-10). A dropped stream used to collapse to a
 * silent "нет связи" chip: this banner says the connection is being retried,
 * how many attempts have failed, and that the view may be stale.
 */
export function ConnectionBanner({
  attempt,
  stale,
  onRetry,
}: {
  attempt: number;
  stale: boolean;
  onRetry: () => void;
}) {
  return (
    <div className="conn-banner" role="alert" aria-live="assertive">
      <span className="conn-banner-dot" data-tone="wait" aria-hidden="true" />
      <span className="conn-banner-text">
        <strong>Связь потеряна · повтор {attempt}</strong>
        {stale ? <span className="conn-banner-stale">Данные могут быть неактуальны</span> : null}
      </span>
      <Button size="sm" variant="ghost" onClick={onRetry}>
        Повторить сейчас
      </Button>
    </div>
  );
}
