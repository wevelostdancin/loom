#!/usr/bin/env node
// Keep the SPA's token sheet byte-identical to the design source.
//
// `web/design/tokens.css` is the reviewed artifact (it ships next to the
// static preview); the SPA imports a copy so Vite can resolve it without
// reaching outside the app root. `--check` makes CI fail on drift.
import { readFileSync, writeFileSync, existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const source = resolve(here, "../../web/design/tokens.css");
const target = resolve(here, "../src/styles/tokens.css");
const check = process.argv.includes("--check");
const banner =
  "/* GENERATED — do not edit. Source: web/design/tokens.css (npm run sync-tokens). */\n\n";

if (!existsSync(source)) {
  console.error(`missing token source: ${source}`);
  process.exit(1);
}
const sourceText = readFileSync(source, "utf8");
const expected = banner + (sourceText.endsWith("\n") ? sourceText : `${sourceText}\n`);

if (check) {
  const actual = existsSync(target) ? readFileSync(target, "utf8") : "";
  if (actual !== expected) {
    console.error(
      "tokens.css is out of sync with web/design/tokens.css — run `npm run sync-tokens`",
    );
    process.exit(1);
  }
  console.log("tokens.css is in sync");
} else {
  writeFileSync(target, expected);
  console.log(`wrote ${target}`);
}
