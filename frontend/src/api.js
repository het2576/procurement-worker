/**
 * Client for the worker's HTTP API (PRD §30.5). The dashboard holds no business rules: every
 * decision, permission and status change is decided by the server, and its refusals are shown
 * to the person as they are.
 *
 * Identity is DEV-ONLY: the chosen identity is sent in a header that the server checks against
 * its development registry. It is not authentication.
 */

export const REVIEWER_HEADER = "X-Dev-Reviewer-Id";
export const ACTOR_HEADER = "X-Dev-Actor-Id";

export class ApiError extends Error {
  /**
   * @param {number} status HTTP status (0 when the server could not be reached)
   * @param {string} code machine code from the server, e.g. "NOT_ALLOWED"
   * @param {string} message the server's own message
   * @param {Record<string, unknown>} [extra]
   */
  constructor(status, code, message, extra = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

/**
 * Turn a parsed error body into an ApiError. Exported for tests.
 * @param {number} status @param {unknown} body
 */
export function errorFrom(status, body) {
  const error =
    body && typeof body === "object" && "error" in body
      ? /** @type {{error: Record<string, unknown>}} */ (body).error
      : null;
  if (error && typeof error.code === "string") {
    const { code, message, ...extra } = error;
    return new ApiError(status, code, String(message ?? code), extra);
  }
  return new ApiError(status, `HTTP_${status}`, `The server answered with HTTP ${status}.`);
}

/**
 * @param {string} path
 * @param {{ method?: string, body?: string, headers?: Record<string, string>,
 *   fetchImpl?: typeof fetch }} [options] body is a JSON string, sent exactly as given
 */
export async function request(path, options = {}) {
  const { method = "GET", body, headers = {}, fetchImpl = fetch } = options;
  /** @type {Response} */
  let response;
  try {
    response = await fetchImpl(path, {
      method,
      body,
      headers: {
        Accept: "application/json",
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        ...headers,
      },
    });
  } catch {
    throw new ApiError(0, "NETWORK", "The worker could not be reached.");
  }
  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      throw new ApiError(response.status, "BAD_RESPONSE", "The server sent something other than JSON.");
    }
  }
  if (!response.ok) throw errorFrom(response.status, data);
  return data;
}

const enc = encodeURIComponent;

export const api = {
  identities: () => request("/dev/identities"),
  samples: () => request("/dev/sample-invoices"),
  /** @param {string} name */
  sample: (name) => request(`/dev/sample-invoices/${enc(name)}`),

  /** @param {{ status?: string }} [filter] */
  listWorkflows: (filter = {}) =>
    request(filter.status ? `/workflows?status=${enc(filter.status)}` : "/workflows"),
  /** @param {string} id */
  workflow: (id) => request(`/workflows/${enc(id)}`),
  /** @param {string} id */
  timeline: (id) => request(`/workflows/${enc(id)}/timeline`),

  /**
   * Start a case. The invoice is spliced in as the raw JSON text the person gave, so its numbers
   * reach the server exactly as written (the server parses them as decimals, never floats).
   * @param {string} intakeId @param {string} invoiceJson must already be a JSON object's text
   */
  start: (intakeId, invoiceJson) =>
    request("/workflows/invoices", {
      method: "POST",
      body: `{"intake_id": ${JSON.stringify(intakeId)}, "invoice": ${invoiceJson}}`,
    }),

  /**
   * @param {string} id @param {string} reviewerId
   * @param {{ decision: string, reason: string, review_cycle: number,
   *   corrections?: Array<{ field: string, new_value: string }> }} decision
   */
  decide: (id, reviewerId, decision) =>
    request(`/workflows/${enc(id)}/decision`, {
      method: "POST",
      headers: { [REVIEWER_HEADER]: reviewerId },
      body: JSON.stringify(decision),
    }),

  /** @param {string} id @param {string} actorId @param {string} [note] */
  resume: (id, actorId, note) =>
    request(`/workflows/${enc(id)}/resume`, {
      method: "POST",
      headers: { [ACTOR_HEADER]: actorId },
      body: note === undefined ? "{}" : JSON.stringify({ note }),
    }),
};
