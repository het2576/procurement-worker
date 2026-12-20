/**
 * Wayfinding: where a case is in its journey, and what the person looking at it should do next.
 * Pure functions with no DOM, so they can be tested. They only describe; the server still
 * decides who may do what, and its refusals are shown as they come.
 */

/**
 * @typedef {"done" | "current" | "stopped" | "skipped" | "todo"} StageState
 * @typedef {{ id: string, label: string, state: StageState, note: string }} Stage
 */

const FINISHED = new Set(["RECONCILED", "ACCEPTED", "REJECTED", "INVALID", "FAILED"]);

/** True when nothing more will happen to the case. @param {string} status */
export const isFinished = (status) => FINISHED.has(status);

/**
 * The four stages every invoice goes through, with the state of each for this case.
 * @param {any} view GET /workflows/{id}
 * @returns {Stage[]}
 */
export function caseStages(view) {
  const status = String(view?.status ?? "");
  const checked = Boolean(view?.reconciliation_result);
  const decided = Boolean(view?.decision);
  /** @type {Record<string, [StageState, string]>} */
  const s = {
    read: ["done", "Invoice read"],
    compare: checked ? ["done", "Compared with its PO"] : ["todo", ""],
    decide: ["todo", ""],
    close: ["todo", ""],
  };
  switch (status) {
    case "RECEIVED":
    case "IN_PROGRESS":
      if (checked) s.compare = ["current", "Checking"];
      else s.read = ["current", "Reading"];
      break;
    case "INVALID":
      s.read = ["stopped", "Could not be read"];
      s.compare = ["skipped", "Not compared"];
      s.decide = ["skipped", "Not needed"];
      s.close = ["done", "Closed as invalid"];
      break;
    case "RECONCILED":
      s.decide = ["skipped", "Not needed: everything agreed"];
      s.close = ["done", "Closed automatically"];
      break;
    case "AWAITING_REVIEW":
      s.decide = ["current", "Waiting for a reviewer"];
      break;
    case "AWAITING_INFORMATION":
      s.decide = ["current", "Waiting for information"];
      break;
    case "ACCEPTED":
      s.decide = ["done", "Approved"];
      s.close = ["done", "Sent to accounts payable (simulated)"];
      break;
    case "REJECTED":
      s.decide = ["done", "Rejected"];
      s.close = ["done", "Closed; nothing sent"];
      break;
    case "STALLED":
    case "ACTION_UNKNOWN":
    case "FAILED": {
      const note = status === "ACTION_UNKNOWN" ? "Outcome unknown" : status === "STALLED" ? "Stopped part-way" : "Failed";
      if (decided) {
        s.decide = ["done", "Decided"];
        s.close = ["stopped", note];
      } else if (checked) {
        s.decide = ["stopped", note];
      } else {
        s.compare = ["stopped", note];
      }
      break;
    }
    default:
      break;
  }
  return [
    { id: "read", label: "Read the invoice", state: s.read[0], note: s.read[1] },
    { id: "compare", label: "Compare with the PO", state: s.compare[0], note: s.compare[1] },
    { id: "decide", label: "Reviewer decides", state: s.decide[0], note: s.decide[1] },
    { id: "close", label: "Close the case", state: s.close[0], note: s.close[1] },
  ];
}

/**
 * @typedef {{ id: string, display_name: string, role?: string, active?: boolean,
 *   kind: "reviewer" | "operator" }} Person
 * @typedef {{ kind: "scroll", label: string }
 *   | { kind: "switch", label: string, personId: string }
 *   | { kind: "link", label: string, href: string }} StepAction
 * @typedef {{ tone: "yours" | "someone" | "wait" | "done", title: string, body: string,
 *   action: StepAction | null, also: StepAction | null }} NextStep
 */

/**
 * What the person should do next on this case.
 * @param {{ view: any, me: Person | null, people: Person[],
 *   next: { invoiceId: string, href: string } | null }} input
 * @returns {NextStep}
 */
export function nextStep({ view, me, people, next }) {
  const status = String(view?.status ?? "");
  const reviewer = people.find((p) => p.kind === "reviewer" && p.active !== false && p.role === "ap_reviewer")
    ?? people.find((p) => p.kind === "reviewer" && p.active !== false);
  const operator = people.find((p) => p.kind === "operator");
  const actAs = (/** @type {Person | undefined} */ p) =>
    p ? /** @type {StepAction} */ ({ kind: "switch", label: `Act as ${p.display_name}`, personId: p.id }) : null;
  const onward = next
    ? /** @type {StepAction} */ ({ kind: "link", label: `Next: ${next.invoiceId}`, href: next.href })
    : /** @type {StepAction} */ ({ kind: "link", label: "Check another invoice", href: "#/new" });

  if (status === "AWAITING_REVIEW") {
    if (me?.kind === "reviewer" && me.active === false) {
      return {
        tone: "someone",
        title: "This reviewer is inactive",
        body: "The worker refuses decisions from inactive reviewers. You can try it to see the refusal, or act as an active reviewer to decide.",
        action: actAs(reviewer),
        also: { kind: "scroll", label: "Try anyway" },
      };
    }
    if (me?.kind === "reviewer") {
      return {
        tone: "yours",
        title: "Your turn to decide",
        body: "Look at the difference above and the checks below, then choose a decision and give a reason. The AI note is a suggestion; it has not been verified.",
        action: { kind: "scroll", label: "Go to the decision" },
        also: null,
      };
    }
    return {
      tone: "someone",
      title: "A reviewer must decide this case",
      body: "You are acting as an operator, and operators cannot decide. Switch to a reviewer to approve, reject or ask for information.",
      action: actAs(reviewer),
      also: null,
    };
  }

  if (status === "AWAITING_INFORMATION") {
    if (me?.kind === "reviewer") {
      return {
        tone: "yours",
        title: "Add the information that was asked for",
        body: "Write what you found out. The case is then checked again and comes back for a decision.",
        action: { kind: "scroll", label: "Go to the request" },
        also: null,
      };
    }
    return {
      tone: "someone",
      title: "A reviewer must answer this request",
      body: "Switch to a reviewer to add the information.",
      action: actAs(reviewer),
      also: null,
    };
  }

  if (status === "STALLED" || status === "ACTION_UNKNOWN") {
    const what = status === "STALLED" ? "resume it" : "settle it";
    if (me?.kind === "operator") {
      return {
        tone: "yours",
        title: status === "STALLED" ? "Resume this case" : "Settle this case",
        body: `The case stopped before it finished. As an operator you can ${what}; nothing that already happened runs twice.`,
        action: { kind: "scroll", label: "Go to the action" },
        also: null,
      };
    }
    return {
      tone: "someone",
      title: "An operator must take over",
      body: `The case stopped before it finished. Only an operator can ${what}.`,
      action: actAs(operator),
      also: null,
    };
  }

  if (status === "RECEIVED" || status === "IN_PROGRESS") {
    return {
      tone: "wait",
      title: "The worker is checking this invoice",
      body: "This page updates by itself. It takes a few seconds.",
      action: null,
      also: null,
    };
  }

  return {
    tone: "done",
    title: "Nothing left to do on this case",
    body: next
      ? `${next.invoiceId} is waiting for a decision.`
      : "Every case is handled. Check another invoice to see the worker again.",
    action: onward,
    also: next ? null : { kind: "link", label: "Back to the overview", href: "#/" },
  };
}

/**
 * What a person can do on this desk, in one sentence, for the "Acting as" picker.
 * @param {Person | null} me
 */
export function abilities(me) {
  if (!me) return "";
  if (me.kind === "operator") return "Can resume stopped cases. Cannot decide.";
  if (me.active === false) return "Inactive: the worker refuses this person. Use it to see a refusal.";
  if (me.role === "ap_supervisor") return "Can approve, reject, ask for information and correct data.";
  return "Can approve, reject and ask for information.";
}

/**
 * The case a person should open next: the longest-waiting case that needs a decision, other
 * than the one given. @param {any[]} list GET /workflows records @param {string} [except]
 */
export function nextWaiting(list, except) {
  return (
    [...list]
      .filter((w) => w.status === "AWAITING_REVIEW" && w.workflow_id !== except)
      .sort((a, b) => String(a.awaiting_since ?? "").localeCompare(String(b.awaiting_since ?? "")))[0] ?? null
  );
}

/** The journey of an invoice through the worker, in the words used on the overview and guide. */
export const JOURNEY = [
  {
    title: "You bring an invoice",
    body: "Pick one of the sample invoices, or paste your own as JSON.",
    where: "Check a new invoice",
  },
  {
    title: "The worker checks it",
    body: "It reads the invoice, finds its purchase order and compares supplier, currency, every line, the tax and the totals.",
    where: "The table of checks on each case",
  },
  {
    title: "You decide what disagrees",
    body: "If everything agrees, the case closes on its own. If not, it waits here until a reviewer approves, rejects or asks for information.",
    where: "Your decision, on each waiting case",
  },
  {
    title: "Everything is recorded",
    body: "An approved invoice goes to a simulated accounts-payable system. Every step, and who took it, is kept in a record that cannot be edited.",
    where: "The record, at the end of each case",
  },
];
