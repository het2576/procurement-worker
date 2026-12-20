import { h } from "../dom.js";
import { when } from "../format.js";

/**
 * The rubber stamp that closes a case. It is the dashboard's single orchestrated motion: it
 * lands once, when a decision has just been made (`fresh`), and is still otherwise.
 * @param {{ word: string, tone: "carbon" | "stamp" | "moss", by?: string, at?: string,
 *   fresh?: boolean }} props
 */
export function stamp({ word, tone, by, at, fresh = false }) {
  return h(
    "div",
    { class: "stamp", dataset: { tone, fresh: fresh ? "true" : "false" }, role: "img", "aria-label": [word, by, when(at)].filter(Boolean).join(", ") },
    h("span", { class: "stamp-word" }, word),
    by || at ? h("span", { class: "stamp-line" }, [by, when(at)].filter(Boolean).join(", ")) : null,
  );
}
