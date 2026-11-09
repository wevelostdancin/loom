import { plural } from "../lib/format";
import type { UpdateState } from "../store/appStore";
import { Icon } from "./Icons";

/** `08.11.2026` from the server's `YYYY-MM-DD`; other shapes pass through. */
export function updateDate(value: string | null): string | null {
  if (!value) return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(value);
  return match ? `${match[3]}.${match[2]}.${match[1]}` : value;
}

/** The banner sentence: how far behind the deployment is, and since when. */
export function updateHeadline(update: Pick<UpdateState, "behindCount" | "remoteDate">): string {
  const count = Math.max(0, update.behindCount);
  const date = updateDate(update.remoteDate);
  const behind = count > 0 ? `: ${count} ${plural(count, "коммит", "коммита", "коммитов")}` : "";
  const since = date ? ` от ${date}` : "";
  return `Доступно обновление${behind}${since}`;
}

/**
 * Update banner above the content.
 *
 * A native deploy updates and restarts itself with one button; a docker deploy
 * cannot (the container has no git checkout to pull into), so it gets the host
 * command instead of a button that would fail.
 */
export function UpdateBanner({ update, onUpdate }: { update: UpdateState; onUpdate: () => void }) {
  if (!update.available) return null;
  return (
    <div className="update-banner">
      <Icon name="download" size={16} />
      <span className="update-banner-text">{updateHeadline(update)}</span>
      {update.uiSupported ? (
        <button type="button" className="btn btn-primary update-banner-action" onClick={onUpdate}>
          Обновить и перезапустить
        </button>
      ) : (
        <span className="update-banner-hint">
          Обновите на хосте: <code>docker compose build --pull && up -d</code>
        </span>
      )}
    </div>
  );
}
