import { h, mount } from "../dom.js";
import { JOURNEY, abilities } from "../guidance.js";
import { hrefFor } from "../router.js";
import { allIdentities, onIdentityChange } from "../session.js";
import { roleName } from "../vocabulary.js";

/** Samples that show the main paths, each a single click from this page. */
const TRY = [
  { sample: "invoice_1001", id: "INV-1001", shows: "Everything agrees", then: "The case closes on its own. No one needs to decide." },
  { sample: "invoice_1024", id: "INV-1024", shows: "More units billed than ordered", then: "The case waits for a reviewer, who can approve it, reject it or ask a question." },
  { sample: "invoice_1026", id: "INV-1026", shows: "A different supplier from the PO", then: "The case is blocked. It cannot be approved, only rejected, queried or corrected." },
  { sample: "invoice_1030", id: "INV-1030", shows: "An invoice that cannot be read", then: "The worker stops before comparing anything, and says what is wrong." },
];

const LEGEND = [
  { swatch: "invoice", name: "Canary yellow", means: "What the invoice says" },
  { swatch: "po", name: "Rose", means: "What the purchase order says" },
  { swatch: "diff", name: "Red", means: "A difference, or a check that failed" },
  { swatch: "agree", name: "Green", means: "A check that agrees, or a case that matched" },
  { swatch: "ai", name: "See-through panel", means: "The AI note: a suggestion, never a decision" },
];

/**
 * How the worker and this desk work: the journey, how to read a case, who can do what, and
 * samples to try.
 * @param {HTMLElement} main
 * @returns {() => void} cleanup
 */
export function renderGuide(main) {
  const people = h("div", { class: "guide-people" });
  const drawPeople = () => {
    const list = allIdentities();
    mount(
      people,
      list.length
        ? h(
            "table",
            { class: "people" },
            h("thead", null, h("tr", null, h("th", { scope: "col" }, "Person"), h("th", { scope: "col" }, "Role"), h("th", { scope: "col" }, "Can do"))),
            h(
              "tbody",
              null,
              list.map((p) =>
                h(
                  "tr",
                  { dataset: { active: String(p.active !== false) } },
                  h("th", { scope: "row" }, p.display_name),
                  h("td", null, p.kind === "operator" ? "Operator" : roleName(p.role ?? "")),
                  h("td", null, abilities(p)),
                ),
              ),
            ),
          )
        : h("p", null, "No identities are configured."),
    );
  };

  mount(
    main,
    h(
      "article",
      { class: "view guide", "aria-labelledby": "guide-title" },
      h("h1", { id: "guide-title", class: "view-title" }, "How it works"),
      h(
        "p",
        { class: "view-lede" },
        "The worker checks supplier invoices against purchase orders. It does the comparing; people make the decisions. Nothing here is real: the data is synthetic and accounts payable is simulated.",
      ),

      h(
        "section",
        { class: "sheet guide-sheet", "aria-labelledby": "journey-h" },
        h("div", { class: "sheet-head" }, h("h2", { id: "journey-h" }, "What happens to an invoice")),
        h(
          "ol",
          { class: "guide-journey" },
          JOURNEY.map((step, i) =>
            h(
              "li",
              { class: "guide-step" },
              h("span", { class: "guide-number", "aria-hidden": "true" }, String(i + 1)),
              h(
                "div",
                null,
                h("h3", { class: "guide-step-title" }, step.title),
                h("p", null, step.body),
                h("p", { class: "guide-where" }, `Where you see it: ${step.where}.`),
              ),
            ),
          ),
        ),
      ),

      h(
        "section",
        { class: "guide-section", "aria-labelledby": "try-h" },
        h("h2", { id: "try-h", class: "home-section-title" }, "Try it with a sample"),
        h("p", { class: "guide-intro" }, "Each sample is built to show one situation. Choosing one opens the check form with it selected; nothing starts until you press the button there."),
        h(
          "ul",
          { class: "try-list" },
          TRY.map((t) =>
            h(
              "li",
              null,
              h(
                "a",
                { class: "try-card", href: hrefFor({ name: "new", sample: t.sample }) },
                h("span", { class: "try-id" }, t.id),
                h("span", { class: "try-shows" }, t.shows),
                h("span", { class: "try-then" }, t.then),
              ),
            ),
          ),
        ),
      ),

      h(
        "div",
        { class: "guide-pair" },
        h(
          "section",
          { class: "sheet guide-sheet", "aria-labelledby": "read-h" },
          h("div", { class: "sheet-head" }, h("h2", { id: "read-h" }, "Reading a case")),
          h(
            "p",
            null,
            "The top of a case shows the most important difference as one line: the invoice figure against the PO figure, and what is left over. The table below it shows every check.",
          ),
          h(
            "dl",
            { class: "legend" },
            LEGEND.map((l) => [
              h("dt", null, h("span", { class: "legend-swatch", dataset: { swatch: l.swatch }, "aria-hidden": "true" }), l.name),
              h("dd", null, l.means),
            ]),
          ),
        ),
        h(
          "section",
          { class: "sheet guide-sheet", "aria-labelledby": "who-h" },
          h("div", { class: "sheet-head" }, h("h2", { id: "who-h" }, "Who can do what")),
          h(
            "p",
            null,
            "Choose a person under Acting as. This is a demo stand-in for signing in; the worker checks every request against these rules, whatever the page shows.",
          ),
          people,
        ),
      ),

      h(
        "section",
        { class: "guide-section", "aria-labelledby": "safe-h" },
        h("h2", { id: "safe-h", class: "home-section-title" }, "What keeps it safe"),
        h(
          "ul",
          { class: "guide-safe" },
          h("li", null, h("strong", null, "People decide. "), "The worker never approves a difference on its own. Matching invoices close automatically; everything else waits for a reviewer."),
          h("li", null, h("strong", null, "The AI only suggests. "), "Its note is labelled, kept apart from the record and never used to decide."),
          h("li", null, h("strong", null, "Nothing happens twice. "), "Sending to accounts payable uses a key, so a repeat cannot create a second entry."),
          h("li", null, h("strong", null, "Everything is recorded. "), "Each step and decision is kept with who took it, and cannot be edited."),
        ),
      ),
    ),
  );
  document.title = "How it works | Procurement Digital Worker";
  const stop = onIdentityChange(drawPeople);
  drawPeople();
  return () => {
    stop();
  };
}
