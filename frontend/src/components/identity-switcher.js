import { h, mount } from "../dom.js";
import { abilities } from "../guidance.js";
import { allIdentities, choose, identity, onIdentityChange } from "../session.js";
import { roleName } from "../vocabulary.js";

/**
 * "Acting as" picker. Inactive reviewers stay selectable on purpose, so a person can watch the
 * server refuse them.
 * @param {HTMLElement} root
 */
export function renderIdentitySwitcher(root) {
  const draw = () => {
    const people = allIdentities();
    const me = identity();
    if (!people.length) {
      mount(root, h("p", { class: "identity-empty" }, "No identities are configured."));
      return;
    }
    const option = (/** @type {import("../session.js").Identity} */ p) =>
      h(
        "option",
        { value: p.id, selected: me?.id === p.id },
        p.kind === "operator"
          ? `${p.display_name}, operator`
          : `${p.display_name}, ${roleName(p.role ?? "")}${p.active === false ? " (inactive)" : ""}`,
      );
    const select = h(
      "select",
      {
        id: "identity-select",
        class: "identity-select",
        "aria-describedby": "identity-help",
        onChange: (/** @type {Event} */ e) =>
          choose(/** @type {HTMLSelectElement} */ (e.target).value),
      },
      h("optgroup", { label: "Reviewers" }, people.filter((p) => p.kind === "reviewer").map(option)),
      h("optgroup", { label: "Operators" }, people.filter((p) => p.kind === "operator").map(option)),
    );
    mount(
      root,
      h("label", { class: "identity-label", for: "identity-select" }, "Acting as"),
      select,
      h("p", { id: "identity-help", class: me?.active === false ? "identity-warning" : "identity-help" }, abilities(me)),
      h("p", { class: "identity-fine" }, "A demo stand-in for signing in. Switch to see the desk as someone else."),
    );
  };
  onIdentityChange(draw);
  draw();
}
