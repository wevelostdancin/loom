#!/usr/bin/env node
/**
 * Verify the semantic token pairs that carry text against WCAG 2.2 AA.
 *
 * The token sheet is the source of truth: this script resolves var() chains for
 * both themes (including the alpha-composited active row) and fails the build
 * when a pair drops below its threshold. It is intentionally dependency-free.
 */
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const file = resolve(here, "../src/styles/tokens.css");
const css = readFileSync(file, "utf8").replace(/\/\*[\s\S]*?\*\//g, "");

function collect() {
  const root = {};
  const darkOnly = {};
  const lightOnly = {};
  const blocks = css.matchAll(/([^{}]+)\{([^{}]*)\}/g);
  for (const block of blocks) {
    const selectors = block[1].split(",").map((selector) => selector.trim());
    if (selectors.some((selector) => selector.includes("@media"))) continue;
    const map = {};
    for (const line of block[2].split(";")) {
      const declaration = /--([\w-]+)\s*:\s*(.+)$/.exec(line.trim());
      if (declaration) map[`--${declaration[1]}`] = declaration[2].trim();
    }
    if (selectors.includes(":root")) Object.assign(root, map);
    if (selectors.includes(':root[data-theme="dark"]')) Object.assign(darkOnly, map);
    if (selectors.includes(':root[data-theme="light"]')) Object.assign(lightOnly, map);
  }
  return { root, darkOnly, lightOnly };
}

const { root, darkOnly, lightOnly } = collect();
const dark = { ...root, ...darkOnly };
const light = { ...root, ...lightOnly };

function resolveVar(name, theme, depth = 0) {
  if (depth > 12) throw new Error(`var() cycle at ${name}`);
  const raw = theme[name];
  if (raw === undefined) throw new Error(`missing token ${name}`);
  const match = /^var\((--[\w-]+)(?:,\s*(.+))?\)$/.exec(raw.trim());
  if (!match) return raw.trim();
  try {
    return resolveVar(match[1], theme, depth + 1);
  } catch (error) {
    if (match[2]) return match[2].trim();
    throw error;
  }
}

function parseColor(value) {
  const text = value.trim();
  const match = /^#([0-9a-f]{3,8})$/i.exec(text);
  if (!match) throw new Error(`unsupported colour: ${value}`);
  let hex = match[1];
  if (hex.length === 3) hex = [...hex].map((part) => part + part).join("");
  if (hex.length === 6) hex += "ff";
  if (hex.length !== 8) throw new Error(`bad hex: ${value}`);
  return {
    r: parseInt(hex.slice(0, 2), 16),
    g: parseInt(hex.slice(2, 4), 16),
    b: parseInt(hex.slice(4, 6), 16),
    a: parseInt(hex.slice(6, 8), 16) / 255,
  };
}

function composite(foreground, background) {
  const f = parseColor(foreground);
  const b = parseColor(background);
  const mix = (key) => Math.round(f[key] * f.a + b[key] * (1 - f.a));
  return `#${[mix("r"), mix("g"), mix("b")]
    .map((channel) => channel.toString(16).padStart(2, "0"))
    .join("")}`;
}

function luminance(color) {
  const { r, g, b } = parseColor(color);
  const channel = (value) => {
    const s = value / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
}

function ratio(foreground, background) {
  const a = luminance(foreground);
  const b = luminance(background);
  const [hi, lo] = a > b ? [a, b] : [b, a];
  return (hi + 0.05) / (lo + 0.05);
}

const PAIRS = [
  { fg: "--loom-label-1", bg: "--loom-bg-base", min: 4.5 },
  { fg: "--loom-label-2", bg: "--loom-bg-base", min: 4.5 },
  { fg: "--loom-label-3", bg: "--loom-bg-base", min: 4.5 },
  { fg: "--loom-label-caption", bg: "--loom-bg-base", min: 4.5 },
  { fg: "--loom-label-caption", bg: "--loom-bg-l1", min: 4.5 },
  { fg: "--loom-label-caption", bg: "--loom-sidebar-fill", min: 4.5 },
  { fg: "--loom-placeholder", bg: "--loom-input-bg", min: 4.5 },
  { fg: "--loom-placeholder", bg: "--loom-sidebar-fill", min: 4.5 },
  { fg: "--loom-label-on-active", bg: "--loom-active", over: "--loom-bg-base", min: 4.5 },
  { fg: "--loom-success-text", bg: "--loom-bg-base", min: 4.5 },
  { fg: "--loom-success-text", bg: "--loom-bg-l1", min: 4.5 },
  { fg: "--loom-error-text", bg: "--loom-bg-base", min: 4.5 },
  { fg: "--loom-error-text", bg: "--loom-bg-l2", min: 4.5 },
  { fg: "--loom-warn-text", bg: "--loom-bg-base", min: 4.5 },
  // Solid status fills carry the badge count in ink-on-fill.
  { fg: "--loom-label-on-primary", bg: "--loom-warn", min: 4.5 },
  { fg: "--loom-label-on-primary", bg: "--loom-error", min: 4.5 },
  { fg: "--loom-accent", bg: "--loom-bg-base", min: 3.0 },
  { fg: "--loom-accent-text", bg: "--loom-accent-weak", min: 4.5 },
  { fg: "--loom-accent-text", bg: "--loom-sidebar-fill", min: 4.5 },
  // "Now / you" (tokens v2): the marker is a graphic (3:1), its words are text.
  { fg: "--loom-now", bg: "--loom-bg-base", min: 3.0 },
  { fg: "--loom-now", bg: "--loom-bg-l1", min: 3.0 },
  { fg: "--loom-now-text", bg: "--loom-bg-base", min: 4.5 },
  { fg: "--loom-now-text", bg: "--loom-bg-l1", min: 4.5 },
  // Status text (jade/vermilion) also lands on l1/l2 rows.
  { fg: "--loom-success-text", bg: "--loom-bg-l2", min: 4.5 },
  { fg: "--loom-error-text", bg: "--loom-bg-l1", min: 4.5 },
  { fg: "--loom-warn-text", bg: "--loom-bg-l1", min: 4.5 },
];

let failed = 0;
for (const [themeName, theme] of [
  ["dark", dark],
  ["light", light],
]) {
  for (const pair of PAIRS) {
    const foreground = resolveVar(pair.fg, theme);
    let background = resolveVar(pair.bg, theme);
    if (pair.over) background = composite(background, resolveVar(pair.over, theme));
    if (pair.bg === "--loom-active") {
      background = composite(background, resolveVar(pair.over ?? "--loom-bg-base", theme));
    }
    // A transparent foreground would silently "pass"; require opaque text.
    if (parseColor(foreground).a < 0.99) {
      console.error(`✗ ${themeName}: ${pair.fg} is not opaque (${foreground})`);
      failed += 1;
      continue;
    }
    const value = ratio(foreground, background);
    const ok = value >= pair.min;
    if (!ok) failed += 1;
    console.log(
      `${ok ? "✓" : "✗"} ${themeName.padEnd(5)} ${pair.fg.padEnd(26)} on ${pair.bg.padEnd(22)} ${value.toFixed(2)} (min ${pair.min})`,
    );
  }
}

if (failed > 0) {
  console.error(`\n${failed} contrast pair(s) below AA.`);
  process.exit(1);
}
console.log("\nAll token pairs meet WCAG AA.");
