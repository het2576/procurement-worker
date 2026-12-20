/**
 * Hash routes, so the static server never needs to know about client paths:
 *   #/               the desk overview
 *   #/new            check a new invoice
 *   #/new/<sample>   the same, with a sample invoice already chosen
 *   #/guide          how the worker and this desk work
 *   #/cases/<id>     one case
 */

/**
 * @typedef {{ name: "home" } | { name: "new", sample?: string } | { name: "guide" }
 *   | { name: "case", id: string } | { name: "missing", path: string }} Route
 */

/** @param {string} hash e.g. "#/cases/wf-123" @returns {Route} */
export function parseRoute(hash) {
  const path = (hash || "").replace(/^#/, "").replace(/\/+$/, "") || "/";
  if (path === "/" || path === "") return { name: "home" };
  if (path === "/new") return { name: "new" };
  if (path === "/guide") return { name: "guide" };
  const sample = /^\/new\/([A-Za-z0-9_-]{1,64})$/.exec(path);
  if (sample) return { name: "new", sample: sample[1] };
  const match = /^\/cases\/([A-Za-z0-9._-]{1,128})$/.exec(path);
  if (match) return { name: "case", id: match[1] };
  return { name: "missing", path };
}

/** @param {Route} route */
export function hrefFor(route) {
  if (route.name === "new") return route.sample ? `#/new/${encodeURIComponent(route.sample)}` : "#/new";
  if (route.name === "guide") return "#/guide";
  if (route.name === "case") return `#/cases/${encodeURIComponent(route.id)}`;
  return "#/";
}

/** @param {string} id */
export const caseHref = (id) => hrefFor({ name: "case", id });

/** @param {(route: Route) => void} onChange */
export function startRouter(onChange) {
  const fire = () => onChange(parseRoute(window.location.hash));
  window.addEventListener("hashchange", fire);
  fire();
}

/** @param {string} href */
export function go(href) {
  if (window.location.hash === href) window.dispatchEvent(new HashChangeEvent("hashchange"));
  else window.location.hash = href;
}
