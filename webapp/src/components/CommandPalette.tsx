import type { KeyboardEvent as ReactKeyboardEvent } from "react";
import { useEffect, useMemo, useRef, useState } from "react";

import { Icon, type IconName } from "./Icons";

export interface Command {
  id: string;
  label: string;
  group: string;
  icon: IconName;
  hint?: string;
  run: () => void;
}

export function CommandPalette({
  open,
  onClose,
  commands,
}: {
  open: boolean;
  onClose: () => void;
  commands: Command[];
}) {
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  const filtered = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase("ru");
    if (!needle) return commands;
    return commands.filter((command) =>
      `${command.label} ${command.group}`.toLocaleLowerCase("ru").includes(needle),
    );
  }, [commands, query]);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActive(0);
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    // The rest of the shell must be unreachable while the dialog is modal.
    // Snapshot the current flags: on overlay layouts the sidebar may already
    // own the inert state, and closing the palette must give it back.
    const background = Array.from(
      document.querySelectorAll<HTMLElement>(
        ".skip-link, .rail, .sidebar, .sidebar-resizer, .scrim, .main, .mobile-nav",
      ),
    );
    const wasInert = background.map((element) => element.hasAttribute("inert"));
    background.forEach((element) => {
      element.setAttribute("inert", "");
    });
    const timer = window.setTimeout(() => inputRef.current?.focus(), 0);
    return () => {
      window.clearTimeout(timer);
      background.forEach((element, index) => {
        if (wasInert[index]) element.setAttribute("inert", "");
        else element.removeAttribute("inert");
      });
      previous?.focus();
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if (event.key === "Escape") {
        event.preventDefault();
        // The palette owns Escape while modal. Re-enabling the app hotkeys
        // synchronously would otherwise let the same event reach window and
        // close an already-open sidebar drawer.
        event.stopPropagation();
        closeRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const dialog = dialogRef.current;
      if (!dialog) return;
      // Options carry tabIndex=-1 and are moved with arrows; only the input
      // (and any real control) may hold Tab focus.
      const items = Array.from(
        dialog.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]):not([tabindex="-1"]), input:not([disabled]):not([tabindex="-1"]), select:not([disabled]):not([tabindex="-1"]), textarea:not([disabled]):not([tabindex="-1"]), [tabindex]:not([tabindex="-1"])',
        ),
      ).filter((element) => element.offsetParent !== null);
      const first = items[0];
      const last = items[items.length - 1];
      if (!first || !last) return;
      const active = document.activeElement as HTMLElement | null;
      if (!active || !dialog.contains(active)) {
        event.preventDefault();
        first.focus();
      } else if (event.shiftKey && active === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open]);

  useEffect(() => {
    setActive((index) => Math.min(index, Math.max(0, filtered.length - 1)));
  }, [filtered.length]);

  useEffect(() => {
    if (!open) return;
    const item = listRef.current?.querySelector<HTMLElement>(`[data-index="${active}"]`);
    item?.scrollIntoView({ block: "nearest" });
  }, [active, open]);

  if (!open) return null;

  const run = (command: Command | undefined) => {
    if (!command) return;
    closeRef.current();
    command.run();
  };

  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActive((index) => (index + 1) % Math.max(1, filtered.length));
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive((index) => (index - 1 + filtered.length) % Math.max(1, filtered.length));
      return;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      run(filtered[active]);
      return;
    }
  };

  let lastGroup = "";

  return (
    <div
      className="palette-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) closeRef.current();
      }}
    >
      <div
        ref={dialogRef}
        className="palette"
        role="dialog"
        aria-modal="true"
        aria-label="Команды"
        onKeyDown={onKeyDown}
      >
        <div className="palette-input">
          <Icon name="search" size={16} />
          <input
            ref={inputRef}
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setActive(0);
            }}
            placeholder="Команда или раздел…"
            aria-label="Поиск команд"
            role="combobox"
            aria-expanded="true"
            aria-autocomplete="list"
            aria-controls="palette-list"
            aria-activedescendant={filtered[active] ? `palette-${filtered[active].id}` : undefined}
          />
          <span className="kbd">esc</span>
        </div>
        <div className="palette-list" ref={listRef} id="palette-list" role="listbox">
          {filtered.length === 0 ? (
            <div className="palette-empty">Ничего не найдено</div>
          ) : (
            filtered.map((command, index) => {
              const showGroup = command.group !== lastGroup;
              lastGroup = command.group;
              return (
                <div key={command.id} role="presentation">
                  {showGroup ? (
                    <div className="palette-group" role="presentation">
                      {command.group}
                    </div>
                  ) : null}
                  <button
                    type="button"
                    id={`palette-${command.id}`}
                    data-index={index}
                    role="option"
                    tabIndex={-1}
                    aria-selected={index === active}
                    className="palette-item"
                    data-active={index === active}
                    onMouseEnter={() => setActive(index)}
                    onClick={() => run(command)}
                  >
                    <Icon name={command.icon} size={16} />
                    <span>{command.label}</span>
                    {command.hint ? <span className="palette-hint">{command.hint}</span> : null}
                  </button>
                </div>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
