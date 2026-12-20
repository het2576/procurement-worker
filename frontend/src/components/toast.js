import { byId, h } from "../dom.js";

/**
 * A short confirmation after an action, announced to screen readers. It uses the same verb as
 * the button that caused it ("Approve invoice" → "Approved INV-1025.").
 * @param {string} message
 * @param {"ok" | "problem"} [tone]
 */
export function toast(message, tone = "ok") {
  const region = byId("toasts");
  const note = h("p", { class: "toast", dataset: { tone } }, message);
  region.appendChild(note);
  setTimeout(() => note.remove(), tone === "problem" ? 9000 : 5000);
}
