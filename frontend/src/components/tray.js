import { h, mount } from "../dom.js";
import { ago } from "../format.js";
import { caseHref } from "../router.js";
import { cases, casesError, casesLoaded, onCasesChange, sortForTray } from "../store.js";
import { TRAY_GROUPS, reconciliationStatus, refusal } from "../vocabulary.js";

/** @type {string | null} */
let selectedId = null;

/**
 * The in-tray: cases grouped by what they need next. Each case is a slip whose edge carries
 * the colour of its copy: canary when it waits on a person, stamp red when it is blocked or
 * stuck, moss when it is done.
 * @param {HTMLElement} root
 */
export function renderTray(root) {
  const draw = () => {
    if (!casesLoaded()) {
      mount(root, h("p", { class: "tray-note" }, "Loading cases…"));
      return;
    }
    const error = /** @type {any} */ (casesError());
    if (error) {
      mount(root, h("p", { class: "tray-note tray-problem" }, refusal(error.code) || "The case list could not be loaded."));
      return;
    }
    const all = cases();
    if (!all.length) {
      mount(root, h("p", { class: "tray-note" }, "No cases yet. Check a sample invoice to start one."));
      return;
    }
    mount(
      root,
      TRAY_GROUPS.map((group) => {
        const members = all.filter((w) => group.statuses.includes(w.status));
        if (!members.length) return null;
        const ordered = group.id === "done" ? sortForTray(members).reverse() : sortForTray(members);
        const list = h("ul", { class: "tray-list" }, ordered.map(slip));
        const heading = h("span", { class: "tray-group-title" }, group.title, h("span", { class: "tray-count" }, String(members.length)));
        if (group.id === "done") {
          return h(
            "details",
            { class: "tray-group", open: members.some((m) => m.workflow_id === selectedId) },
            h("summary", null, heading),
            list,
          );
        }
        return h("section", { class: "tray-group" }, h("h2", null, heading), list);
      }),
    );
  };
  onCasesChange(draw);
  draw();
}

/** Mark which case is open. @param {string | null} id */
export function selectInTray(id) {
  selectedId = id;
  for (const link of document.querySelectorAll(".slip")) {
    const current = link.getAttribute("data-id") === id;
    if (current) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

/** @param {any} w a workflow record from GET /workflows */
function slip(w) {
  const waiting = w.awaiting_since ? `waiting ${ago(w.awaiting_since).replace(" ago", "")}` : ago(w.updated_at);
  return h(
    "li",
    null,
    h(
      "a",
      {
        class: "slip",
        href: caseHref(w.workflow_id),
        dataset: { id: w.workflow_id, status: w.status, reconciliation: w.reconciliation_status ?? "" },
        "aria-current": w.workflow_id === selectedId ? "page" : false,
      },
      h("span", { class: "slip-id" }, w.invoice_id ?? w.intake_id),
      h("span", { class: "slip-when" }, waiting),
      h(
        "span",
        { class: "slip-line" },
        w.supplier_id && w.po_id ? `${w.supplier_id} on ${w.po_id}` : w.supplier_id ?? w.po_id ?? "Not yet read",
      ),
      h(
        "span",
        { class: "slip-line slip-state" },
        w.reconciliation_status ? reconciliationStatus(w.reconciliation_status) : "",
        w.escalated ? h("span", { class: "slip-flag" }, "Overdue") : null,
      ),
    ),
  );
}
