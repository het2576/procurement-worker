/**
 * Plain-language names for the backend's codes. The codes themselves (PRD §23–§33) stay the
 * source of truth; these strings only label them. Unknown codes fall back to a readable form,
 * so a new backend code never breaks the page.
 */

/** @param {string} code e.g. "PRICE_HIGHER" → "Price higher" */
export function humanize(code) {
  if (!code) return "";
  const text = String(code).toLowerCase().replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** @param {Record<string, string>} table @param {string | null | undefined} code */
function lookup(table, code) {
  if (!code) return "";
  return table[code] ?? humanize(code);
}

export const WORKFLOW_STATUS = {
  RECEIVED: "Received",
  IN_PROGRESS: "Checking",
  AWAITING_REVIEW: "Needs a decision",
  AWAITING_INFORMATION: "Waiting for information",
  ACTION_UNKNOWN: "Outcome unknown",
  STALLED: "Stalled",
  RECONCILED: "Matched",
  ACCEPTED: "Accepted",
  REJECTED: "Rejected",
  INVALID: "Invalid input",
  FAILED: "Failed",
};

/** How each status should look: a copy colour family, used by CSS as data-tone. */
export const STATUS_TONE = {
  RECEIVED: "carbon",
  IN_PROGRESS: "carbon",
  AWAITING_REVIEW: "canary",
  AWAITING_INFORMATION: "canary",
  ACTION_UNKNOWN: "stamp",
  STALLED: "stamp",
  RECONCILED: "moss",
  ACCEPTED: "moss",
  REJECTED: "stamp",
  INVALID: "stamp",
  FAILED: "stamp",
};

export const RECONCILIATION_STATUS = {
  MATCHED: "Everything agrees",
  DISCREPANCY: "Differences found",
  INCOMPLETE_DATA: "Data missing",
  PO_NOT_FOUND: "Purchase order not found",
  INVALID_INPUT: "Invoice could not be read",
  BLOCKED: "Blocked",
};

export const CHECK = {
  SUPPLIER_ID: "Supplier",
  PO_EXISTS: "Purchase order exists",
  PO_VALID: "Purchase order is valid",
  PO_REFERENCE: "PO reference",
  CURRENCY: "Currency",
  PO_STATUS: "PO is open",
  DUPLICATE_INVOICE: "Not already received",
  REQUIRED_FIELDS: "Required fields",
  LINE_MATCH: "Line found on the PO",
  QUANTITY: "Quantity",
  UNIT_PRICE: "Unit price",
  LINE_TOTAL: "Line total",
  DESCRIPTION: "Description",
  SUBTOTAL: "Subtotal",
  TAX: "Tax",
  TOTAL: "Total",
};

export const DISCREPANCY = {
  SUPPLIER_MISMATCH: "A different supplier from the PO",
  CURRENCY_MISMATCH: "A different currency from the PO",
  PO_NOT_OPEN: "The PO is closed or cancelled",
  DUPLICATE_INVOICE: "This invoice was already received",
  UNMATCHED_LINE: "This line is not on the PO",
  AMBIGUOUS_LINE: "This line matches more than one PO line",
  MISSING_ITEM_ID: "The line has no item ID",
  MISSING_FIELD: "A required field is missing",
  QUANTITY_OVER: "More units billed than ordered",
  QUANTITY_UNDER: "Fewer units billed than ordered",
  PRICE_HIGHER: "Billed above the PO price",
  PRICE_LOWER: "Billed below the PO price",
  LINE_TOTAL_MISMATCH: "The line total does not add up",
  SUBTOTAL_MISMATCH: "The subtotal does not add up",
  TAX_MISMATCH: "Tax differs from the expected amount",
  TAX_UNVERIFIABLE: "Tax cannot be verified against the PO",
  TOTAL_MISMATCH: "The total does not add up",
  PO_NOT_FOUND: "No purchase order with this reference",
  PO_INVALID: "The purchase order record is invalid",
};

export const SEVERITY = {
  INFO: "Info",
  LOW: "Low",
  MEDIUM: "Medium",
  HIGH: "High",
  CRITICAL: "Critical",
};

export const ROLE = {
  ap_reviewer: "AP reviewer",
  ap_supervisor: "AP supervisor",
};

/** Decision choices: the button names one action, and the same verb is used after it happens. */
export const DECISION = {
  APPROVE: {
    label: "Approve for processing",
    hint: "Accepts the invoice into accounts payable (simulated). This is not a payment.",
    action: "Approve invoice",
    done: "Approved",
  },
  REJECT: {
    label: "Reject",
    hint: "Closes the case. Nothing is sent to accounts payable.",
    action: "Reject invoice",
    done: "Rejected",
  },
  REQUEST_INFORMATION: {
    label: "Ask for information",
    hint: "Pauses the case until someone answers your question.",
    action: "Ask for information",
    done: "Information requested",
  },
  CORRECT_DATA: {
    label: "Correct the data",
    hint: "Fixes a reference on the invoice and checks it again.",
    action: "Save corrections",
    done: "Corrected",
  },
};

export const CORRECTABLE_FIELDS = [
  { value: "supplier_id", label: "Supplier ID" },
  { value: "po_id", label: "PO reference" },
];

export const INVESTIGATION_STATUS = {
  COMPLETED: "Written",
  SKIPPED: "Not needed for this case",
  DISABLED: "Turned off",
  UNAVAILABLE: "The AI service was unavailable",
  TIMEOUT: "The AI service took too long",
  INVALID_OUTPUT: "The AI answer failed validation and was discarded",
};

/** Audit event names (PRD §33) as they read in the record. */
export const EVENT = {
  workflow_started: "Case started",
  duplicate_intake_ignored: "Same intake received again",
  intake_conflict_rejected: "Intake ID reused for a different invoice",
  state_transition: "Status changed",
  node_started: "Step started",
  node_completed: "Step finished",
  node_failed: "Step failed",
  invoice_validated: "Invoice read and validated",
  invoice_validation_failed: "Invoice could not be read",
  po_fetched: "Purchase order fetched",
  po_not_found: "Purchase order not found",
  po_validation_failed: "Purchase order record is invalid",
  reconciliation_completed: "Invoice compared with the PO",
  investigation_requested: "AI note requested",
  investigation_completed: "AI note written",
  investigation_failed: "AI note failed",
  investigation_preview: "AI note previewed",
  review_requested: "Sent for a decision",
  decision_submitted: "Decision submitted",
  decision_refused: "Decision refused",
  decision_applied: "Decision applied",
  information_requested: "Information requested",
  information_provided: "Information provided",
  invoice_corrected: "Invoice data corrected",
  approval_voided: "Approval voided",
  action_requested: "Accounts payable asked to accept",
  action_succeeded: "Accounts payable accepted",
  action_failed: "Accounts payable refused",
  action_outcome_unknown: "Accounts payable did not answer",
  action_reconciled: "Accounts-payable outcome settled",
  duplicate_execution_prevented: "Repeat request blocked",
  review_overdue_escalated: "Review deadline passed",
  workflow_stalled: "Case stalled",
  workflow_recovered: "Case resumed",
  case_outcome: "Outcome recorded",
  workflow_completed: "Case finished",
  workflow_failed: "Case failed",
};

/** Refusal codes from the API (PRD §30.5) → what to do about them. */
export const REFUSAL = {
  IDENTITY_REQUIRED: "Choose who you are acting as first.",
  NOT_AWAITING: "This case has already moved on. The page now shows its latest state.",
  STALE_CYCLE: "This review round is over. The page now shows the current round.",
  IMPERSONATION: "Operators cannot decide cases. Switch to a reviewer.",
  UNKNOWN_REVIEWER: "This person is not an active reviewer. Switch to an active reviewer.",
  NOT_ALLOWED: "This decision is not available for this case.",
  NO_PERMISSION: "Your role cannot make this decision. Ask an AP supervisor.",
  REASON_REQUIRED: "Write a longer reason.",
  BAD_CORRECTION: "One of the corrections is not valid.",
  NOT_OPERATOR: "Only an operator can do this. Switch to an operator.",
  NOT_RESUMABLE: "This case cannot be resumed in its current state.",
  SCHEMA: "Something in the request is not in the expected shape.",
  MALFORMED_PAYLOAD: "The invoice is not valid JSON.",
  INTAKE_CONFLICT: "This intake ID was already used for a different invoice. Use a new intake ID.",
  PAYLOAD_TOO_LARGE: "The invoice is too large.",
  WORKFLOW_NOT_FOUND: "There is no case with this ID.",
  WORKFLOW_STALLED: "The case stopped before it finished. An operator can resume it.",
  NETWORK: "The worker is not reachable. Check that `procurement-worker serve` is running.",
};

export const workflowStatus = (/** @type {string} */ c) => lookup(WORKFLOW_STATUS, c);
export const reconciliationStatus = (/** @type {string} */ c) => lookup(RECONCILIATION_STATUS, c);
export const checkName = (/** @type {string} */ c) => lookup(CHECK, c);
export const discrepancyName = (/** @type {string} */ c) => lookup(DISCREPANCY, c);
export const roleName = (/** @type {string} */ c) => lookup(ROLE, c);
export const eventName = (/** @type {string} */ c) => lookup(EVENT, c);
export const statusTone = (/** @type {string} */ c) =>
  /** @type {Record<string, string>} */ (STATUS_TONE)[c] ?? "carbon";
export const refusal = (/** @type {string} */ c) =>
  /** @type {Record<string, string>} */ (REFUSAL)[c] ?? "";

/** Statuses grouped the way a reviewer's tray is organised. */
export const TRAY_GROUPS = [
  { id: "decide", title: "Needs a decision", statuses: ["AWAITING_REVIEW"] },
  { id: "info", title: "Waiting for information", statuses: ["AWAITING_INFORMATION"] },
  { id: "operator", title: "Needs an operator", statuses: ["STALLED", "ACTION_UNKNOWN"] },
  { id: "checking", title: "Being checked", statuses: ["RECEIVED", "IN_PROGRESS"] },
  {
    id: "done",
    title: "Finished",
    statuses: ["RECONCILED", "ACCEPTED", "REJECTED", "INVALID", "FAILED"],
  },
];
