import type { Toast } from "../store/appStore";

export function Toasts({ items, onDismiss }: { items: Toast[]; onDismiss: (id: number) => void }) {
  if (items.length === 0) return null;
  return (
    <div className="toasts" role="status" aria-live="polite">
      {items.map((toast) => (
        <button
          key={toast.id}
          type="button"
          className="toast"
          data-tone={toast.tone}
          onClick={() => onDismiss(toast.id)}
          style={{ border: 0, textAlign: "left", cursor: "pointer" }}
        >
          {toast.text}
        </button>
      ))}
    </div>
  );
}
