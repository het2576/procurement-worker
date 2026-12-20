import { ApiError, api } from "../api.js";
import { toast } from "../components/toast.js";
import { h, mount } from "../dom.js";
import { intakeId } from "../format.js";
import { caseHref, go } from "../router.js";
import { cases, refreshCases } from "../store.js";
import { discrepancyName, reconciliationStatus, refusal } from "../vocabulary.js";

/**
 * Start a case: pick a synthetic sample invoice or paste invoice JSON. The start button sits in a
 * bar that stays on screen and names what will be checked.
 * @param {HTMLElement} main
 * @param {string} [preselect] a sample name from the route, e.g. "invoice_1024"
 * @returns {() => void} cleanup
 */
export function renderIntake(main, preselect) {
  let alive = true;
  /** @type {any[]} */
  let samples = [];
  /** @type {string | null} */
  let chosen = null;
  let mode = /** @type {"sample" | "paste"} */ ("sample");

  const intake = /** @type {HTMLInputElement} */ (
    h("input", { id: "intake-id", type: "text", autocomplete: "off", spellcheck: "false", required: true, "aria-describedby": "intake-id-help" })
  );
  const pasted = /** @type {HTMLTextAreaElement} */ (
    h("textarea", { id: "invoice-json", rows: "14", spellcheck: "false", class: "code-input", "aria-describedby": "invoice-json-help" })
  );
  const sampleList = h("div", { class: "samples" }, h("p", { class: "loading" }, "Loading sample invoices…"));
  const status = h("div", { class: "form-status", role: "status", "aria-live": "polite" });
  const submit = h("button", { type: "submit", class: "button button-primary button-large" }, "Start the check");
  const chosenLine = h("p", { class: "intake-chosen", "aria-live": "polite" });
  const intakeSummary = h("summary", { class: "intake-id-summary" });

  /** What the bar says will be checked. */
  const drawChosen = () => {
    if (mode === "paste") {
      mount(chosenLine, h("span", { class: "intake-chosen-id" }, "Pasted invoice"), h("span", null, "Checked exactly as written."));
    } else {
      const s = samples.find((x) => x.name === chosen);
      mount(
        chosenLine,
        s
          ? [h("span", { class: "intake-chosen-id" }, s.invoice_id ?? s.name), h("span", null, builtToTest(s))]
          : h("span", null, "Choose a sample invoice above."),
      );
    }
    mount(intakeSummary, `Intake ID: ${intake.value || "set when you choose an invoice"}`);
  };

  const tabs = h("div", { class: "source-tabs", role: "radiogroup", "aria-label": "Invoice source" });
  const samplePanel = h("div", { class: "source-panel" }, sampleList);
  const pastePanel = h(
    "div",
    { class: "source-panel", hidden: true },
    h("label", { class: "field-label", for: "invoice-json" }, "Invoice JSON"),
    pasted,
    h(
      "p",
      { class: "field-help", id: "invoice-json-help" },
      "Write money and quantities as strings, such as \"500.00\". The JSON is sent exactly as written, and the worker checks it.",
    ),
  );

  const drawTabs = () => {
    mount(
      tabs,
      [
        ["sample", "Sample invoices"],
        ["paste", "Paste JSON"],
      ].map(([value, label]) =>
        h(
          "button",
          {
            type: "button",
            role: "radio",
            class: "source-tab",
            "aria-checked": String(mode === value),
            onClick: () => {
              mode = /** @type {"sample" | "paste"} */ (value);
              samplePanel.hidden = mode !== "sample";
              pastePanel.hidden = mode !== "paste";
              if (mode === "paste" && !intake.value) intake.value = intakeId("pasted");
              drawTabs();
              drawChosen();
            },
          },
          label,
        ),
      ),
    );
  };

  const drawSamples = () => {
    if (!samples.length) {
      mount(sampleList, h("p", null, "No sample invoices were found. Paste invoice JSON instead."));
      return;
    }
    const seen = new Set(
      cases()
        .filter((w) => w.status !== "INVALID" && w.invoice_id)
        .map((w) => `${w.supplier_id}|${w.invoice_id}`),
    );
    mount(
      sampleList,
      h("p", { class: "samples-intro" }, "Each sample is built to show one situation. The line under it says which."),
      h(
        "fieldset",
        { class: "sample-set" },
        h("legend", { class: "visually-hidden" }, "Sample invoice"),
        samples.map((s) =>
          h(
            "label",
            { class: "sample", dataset: { expected: s.expected_status ?? "" } },
            h("input", {
              type: "radio",
              name: "sample",
              value: s.name,
              checked: chosen === s.name,
              onChange: () => pick(s),
            }),
            h("span", { class: "sample-id" }, s.invoice_id ?? s.name),
            h("span", { class: "sample-route" }, `${s.supplier_id ?? "no supplier"} on ${s.po_id ?? "no PO"}`),
            h("span", { class: "sample-total figure" }, s.total_amount ? `${s.total_amount} ${s.currency ?? ""}` : ""),
            h("span", { class: "sample-tests" }, builtToTest(s)),
            // The duplicate check runs during the comparison, so only samples that reach it can trip it.
            seen.has(`${s.supplier_id}|${s.invoice_id}`) && !NEVER_COMPARED.has(s.expected_status)
              ? h("span", { class: "sample-seen" }, "Already on the desk, so checking it again is flagged as a duplicate invoice.")
              : null,
          ),
        ),
      ),
    );
  };

  /** @param {any} s a sample from GET /dev/sample-invoices */
  const pick = (s) => {
    chosen = s.name;
    intake.value = intakeId(s.invoice_id ?? s.name);
    mount(status);
    drawChosen();
  };

  /** @returns {Promise<string | null>} the invoice JSON text, or null after showing a problem */
  const invoiceText = async () => {
    if (mode === "sample") {
      if (!chosen) {
        mount(status, problem("Choose a sample invoice first."));
        return null;
      }
      const data = await api.sample(chosen);
      return JSON.stringify(data.invoice);
    }
    const text = pasted.value.trim();
    try {
      const parsed = JSON.parse(text);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("not an object");
    } catch {
      mount(status, problem("The invoice must be a JSON object, starting with { and ending with }."));
      pasted.focus();
      return null;
    }
    return text;
  };

  const form = h(
    "form",
    {
      class: "intake-form",
      novalidate: true,
      onSubmit: async (/** @type {Event} */ e) => {
        e.preventDefault();
        mount(status);
        const id = intake.value.trim();
        if (!id) {
          mount(status, problem("Give this intake an ID."));
          intake.closest("details")?.setAttribute("open", "");
          intake.focus();
          return;
        }
        submit.setAttribute("disabled", "");
        const label = mode === "sample" ? samples.find((s) => s.name === chosen)?.invoice_id ?? "the invoice" : "the invoice";
        submit.textContent = `Checking ${label}…`;
        try {
          const text = await invoiceText();
          if (text === null) return;
          const started = await api.start(id, text);
          await refreshCases();
          toast(started.created ? `Started the check of ${label}.` : "This intake ID was used before. Showing that case.");
          go(caseHref(started.workflow_id));
        } catch (error) {
          if (error instanceof ApiError && error.code === "WORKFLOW_STALLED" && typeof error.extra.workflow_id === "string") {
            await refreshCases();
            toast("The case stopped before it finished. An operator can resume it.", "problem");
            go(caseHref(error.extra.workflow_id));
            return;
          }
          mount(status, apiProblem(error));
        } finally {
          if (alive) {
            submit.removeAttribute("disabled");
            submit.textContent = "Start the check";
          }
        }
      },
    },
    h("div", { class: "sheet" }, tabs, samplePanel, pastePanel),
    h(
      "details",
      { class: "intake-id-fold" },
      intakeSummary,
      h(
        "div",
        { class: "field intake-id" },
        h("label", { class: "field-label", for: "intake-id" }, "Intake ID"),
        intake,
        h(
          "p",
          { class: "field-help", id: "intake-id-help" },
          "Filled in for you. It names this delivery of the invoice: sending the same intake ID again opens the same case instead of making a new one.",
        ),
      ),
    ),
    h("div", { class: "intake-bar" }, h("div", { class: "intake-bar-inner" }, chosenLine, submit), status),
  );
  intake.addEventListener("input", drawChosen);

  mount(
    main,
    h(
      "div",
      { class: "view intake" },
      h("h1", { class: "view-title" }, "Check an invoice"),
      h(
        "p",
        { class: "view-lede" },
        "Choose an invoice, then press Start the check at the bottom of the screen. The worker reads it, finds its purchase order and compares them line by line. Use synthetic invoices only: when the AI note is on, invoice text is sent to the configured model.",
      ),
      form,
    ),
  );
  document.title = "Check an invoice | Procurement Digital Worker";
  drawTabs();
  drawChosen();

  api
    .samples()
    .then((data) => {
      if (!alive) return;
      samples = Array.isArray(data?.invoices) ? data.invoices : [];
      const pre = samples.find((x) => x.name === preselect);
      if (pre) pick(pre);
      drawSamples();
      if (pre) sampleList.querySelector("input:checked")?.closest(".sample")?.scrollIntoView({ block: "center" });
    })
    .catch((error) => {
      if (!alive) return;
      mount(sampleList, apiProblem(error));
    });

  return () => {
    alive = false;
  };
}

/** Samples expected to stop before the comparison, where the duplicate check lives. */
const NEVER_COMPARED = new Set(["PO_NOT_FOUND", "INVALID_INPUT"]);

/** What a sample was built to show, from fixture_expectations.json. @param {any} s */
function builtToTest(s) {
  const codes = Array.isArray(s.expected_codes) ? s.expected_codes : [];
  if (codes.length) return codes.map(discrepancyName).join("; ");
  if (s.expected_status) return reconciliationStatus(s.expected_status);
  return "";
}

/** @param {string} text */
function problem(text) {
  return h("div", { class: "problem" }, h("p", { class: "problem-title" }, text));
}

/** @param {unknown} error */
function apiProblem(error) {
  if (error instanceof ApiError) {
    return h(
      "div",
      { class: "problem" },
      h("p", { class: "problem-title" }, refusal(error.code) || "The worker refused this invoice."),
      h("p", { class: "problem-detail" }, `${error.code}: ${error.message}`),
    );
  }
  return problem("Something went wrong.");
}
