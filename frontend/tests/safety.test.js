/**
 * Static rules for the dashboard's source. Invoice and PO text is untrusted (CLAUDE.md rule 10),
 * money must never become a float (rule 1), and the page must work under the server's strict
 * Content-Security-Policy (no inline script or style, no outside origins).
 */
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");

function files(dir, ext) {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return files(path, ext);
    return path.endsWith(ext) ? [path] : [];
  });
}

const sources = files(join(ROOT, "src"), ".js").map((path) => ({
  path: relative(ROOT, path),
  text: readFileSync(path, "utf8"),
}));

test("no source parses strings as HTML or code", () => {
  const banned = [/\.innerHTML\b/, /\.outerHTML\b/, /insertAdjacentHTML/, /document\.write/, /\beval\s*\(/, /new Function\b/];
  for (const { path, text } of sources) {
    for (const pattern of banned) assert.doesNotMatch(text, pattern, `${path} uses ${pattern}`);
  }
});

test("no source turns values into floating-point numbers", () => {
  const banned = [/parseFloat\s*\(/, /Number\.parseFloat/, /\bNumber\s*\(/, /toFixed\s*\(\s*\d+\s*\)\s*;?\s*\/\/\s*money/];
  for (const { path, text } of sources) {
    for (const pattern of banned) assert.doesNotMatch(text, pattern, `${path} uses ${pattern}`);
  }
});

test("the page loads nothing from other origins and has no inline code", () => {
  const html = readFileSync(join(ROOT, "index.html"), "utf8");
  assert.doesNotMatch(html, /<script(?![^>]*\bsrc=)[^>]*>/, "inline <script>");
  assert.doesNotMatch(html, /<style\b/, "inline <style>");
  assert.doesNotMatch(html, /\sstyle=/, "inline style attribute");
  assert.doesNotMatch(html, /\son[a-z]+=/, "inline event handler");
  const css = files(join(ROOT, "styles"), ".css").map((p) => readFileSync(p, "utf8")).join("\n");
  for (const text of [html, css, ...sources.map((s) => s.text)]) {
    assert.doesNotMatch(text, /https?:\/\/(?!localhost|www\.w3\.org\/2000\/svg)[a-z0-9.-]+\.[a-z]{2,}\//i, "an outside URL");
  }
});

test("every file the page references exists", () => {
  const html = readFileSync(join(ROOT, "index.html"), "utf8");
  const refs = [...html.matchAll(/(?:href|src)="([^"#][^"]*)"/g)].map((m) => m[1]);
  const css = files(join(ROOT, "styles"), ".css").flatMap((p) =>
    [...readFileSync(p, "utf8").matchAll(/url\("(?!data:)([^"]+)"\)/g)].map((m) => join(relative(ROOT, dirname(p)), m[1])),
  );
  const imports = sources.flatMap(({ path, text }) =>
    [...text.matchAll(/from\s+"(\.[^"]+)"/g)].map((m) => join(dirname(path), m[1])),
  );
  for (const ref of [...refs, ...css, ...imports]) {
    assert.ok(existsSync(join(ROOT, ref)), `missing ${ref}`);
  }
});

test("the AI note always carries the label the PRD requires", () => {
  const note = readFileSync(join(ROOT, "src/components/margin-note.js"), "utf8");
  assert.match(note, /AI-generated suggestion — not verified/);
});
