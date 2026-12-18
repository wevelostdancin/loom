import { useCallback, useEffect, useRef, useState, type RefObject } from "react";

/** Distance from the bottom that still counts as "pinned to the end". */
export const STICK_THRESHOLD = 48;

/**
 * Nearest scrolling ancestor of `from` (inclusive).
 *
 * The transcript column scrolls inside `.main-body` today; if the shell later
 * hands the transcript its own scroll area, the same hook follows it without
 * changes — it only cares about "which element actually scrolls".
 */
export function findScroller(from: HTMLElement | null): HTMLElement | null {
  let node: HTMLElement | null = from;
  while (node) {
    const overflowY = window.getComputedStyle(node).overflowY;
    if (overflowY === "auto" || overflowY === "scroll" || overflowY === "overlay") return node;
    node = node.parentElement;
  }
  const root = document.scrollingElement;
  return root instanceof HTMLElement ? root : null;
}

export interface StickToBottom {
  /** `true` while the viewport sits at the end of the log. */
  pinned: boolean;
  /** Events appended while unpinned (drives the "К последним" pill). */
  newCount: number;
  scrollToBottom: () => void;
  scrollTo: (target: HTMLElement | null) => void;
}

function prefersReducedMotion(): boolean {
  return typeof window.matchMedia === "function"
    ? window.matchMedia("(prefers-reduced-motion: reduce)").matches
    : false;
}

/**
 * Auto-follow for an append-only log.
 *
 * - pinned = within `threshold` px of the bottom (48 by default);
 * - appended items scroll into view only while pinned;
 * - while unpinned, appends are counted and surfaced as a pill;
 * - content that grows while pinned (expand, payload) keeps the bottom;
 * - a programmatic scroll never fights the user: it settles for 700 ms and
 *   then lands exactly at the end.
 */
export function useStickToBottom(
  rootRef: RefObject<HTMLElement | null>,
  itemCount = 0,
  options: { threshold?: number } = {},
): StickToBottom {
  const threshold = options.threshold ?? STICK_THRESHOLD;
  const [pinned, setPinned] = useState(true);
  const [newCount, setNewCount] = useState(0);
  const pinnedRef = useRef(true);
  const scrollerRef = useRef<HTMLElement | null>(null);
  const lastCountRef = useRef(itemCount);
  const settleUntilRef = useRef(0);
  const initialisedRef = useRef(false);

  const applyPin = useCallback((next: boolean) => {
    const changed = pinnedRef.current !== next;
    pinnedRef.current = next;
    if (changed) setPinned(next);
    if (next) setNewCount(0);
  }, []);

  const resolve = useCallback((): HTMLElement | null => {
    scrollerRef.current = findScroller(rootRef.current);
    return scrollerRef.current;
  }, [rootRef]);

  useEffect(() => {
    const el = resolve();
    if (!el) return;
    if (!initialisedRef.current) {
      initialisedRef.current = true;
      if (el.scrollTop === 0 && itemCount > 0) {
        // First paint of a loaded log: start at the end like a chat, not at
        // the oldest event.
        el.scrollTop = el.scrollHeight;
        applyPin(true);
      } else {
        applyPin(el.scrollHeight - el.scrollTop - el.clientHeight <= threshold);
      }
    } else {
      applyPin(el.scrollHeight - el.scrollTop - el.clientHeight <= threshold);
    }
    const onScroll = () => {
      const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
      if (gap <= threshold) {
        settleUntilRef.current = 0;
        applyPin(true);
        return;
      }
      if (Date.now() < settleUntilRef.current) return;
      applyPin(false);
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => el.removeEventListener("scroll", onScroll);
  }, [applyPin, resolve, threshold]);

  useEffect(() => {
    const previous = lastCountRef.current;
    lastCountRef.current = itemCount;
    if (itemCount < previous) {
      // New session: a fresh log starts pinned.
      settleUntilRef.current = 0;
      applyPin(true);
      return;
    }
    const added = itemCount - previous;
    if (added <= 0) return;
    if (!pinnedRef.current) {
      setNewCount((count) => count + added);
      return;
    }
    const el = scrollerRef.current ?? resolve();
    if (!el) return;
    const pin = () => {
      if (pinnedRef.current) el.scrollTop = el.scrollHeight;
    };
    pin();
    window.requestAnimationFrame(pin);
    window.setTimeout(pin, 60);
  }, [applyPin, itemCount, resolve]);

  // Content that grows while pinned (row expansion, payload) must not strand
  // the user mid-log.
  useEffect(() => {
    const content = rootRef.current;
    const el = scrollerRef.current ?? resolve();
    if (!content || !el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (pinnedRef.current) el.scrollTop = el.scrollHeight;
    });
    observer.observe(content);
    return () => observer.disconnect();
  }, [resolve, rootRef]);

  const scrollToBottom = useCallback(() => {
    const el = scrollerRef.current ?? resolve();
    applyPin(true);
    setNewCount(0);
    if (!el) return;
    const reduce = prefersReducedMotion();
    settleUntilRef.current = Date.now() + 700;
    el.scrollTo({ top: el.scrollHeight, behavior: reduce ? "auto" : "smooth" });
    window.setTimeout(
      () => {
        settleUntilRef.current = 0;
        el.scrollTop = el.scrollHeight;
      },
      reduce ? 0 : 650,
    );
  }, [applyPin, resolve]);

  const scrollTo = useCallback(
    (target: HTMLElement | null) => {
      if (!target) return;
      settleUntilRef.current = Date.now() + 700;
      const el = scrollerRef.current ?? resolve();
      if (el) {
        const top =
          target.getBoundingClientRect().top - el.getBoundingClientRect().top + el.scrollTop;
        el.scrollTo({
          top: Math.max(0, top),
          behavior: prefersReducedMotion() ? "auto" : "smooth",
        });
      } else {
        target.scrollIntoView({ block: "start" });
      }
      const gap = el ? el.scrollHeight - el.scrollTop - el.clientHeight : 0;
      if (gap > threshold) applyPin(false);
      window.setTimeout(() => {
        settleUntilRef.current = 0;
        const atEnd = el ? el.scrollHeight - el.scrollTop - el.clientHeight : 0;
        applyPin(atEnd <= threshold);
      }, 700);
    },
    [applyPin, resolve, threshold],
  );

  return { pinned, newCount, scrollToBottom, scrollTo };
}
