import type { FoldResult } from "../lib/events";
import { Icon } from "./Icons";
import { ProgressList } from "./inspector/ProgressList";

/**
 * Right-hand progress dock for the transcript.
 *
 * The row rendering lives in `ProgressList` (shared with the graph tab); this
 * component only owns the dock chrome and the close action.
 */
export function InspectorDock({
  fold,
  onClose,
  onOpenGraph,
}: {
  fold: FoldResult;
  onClose: () => void;
  onOpenGraph: (nodeId: string) => void;
}) {
  return (
    <aside className="inspector" aria-label="Ход выполнения">
      <button
        type="button"
        className="icon-btn inspector-close"
        aria-label="Закрыть панель хода"
        onClick={onClose}
      >
        <Icon name="close" size={16} />
      </button>
      <div className="inspector-body">
        <ProgressList fold={fold} onOpenGraph={onOpenGraph} />
      </div>
    </aside>
  );
}
