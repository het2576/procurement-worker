import { api } from "./api.js";
import { renderIdentitySwitcher } from "./components/identity-switcher.js";
import { renderTray, selectInTray } from "./components/tray.js";
import { byId, h, mount } from "./dom.js";
import { startRouter } from "./router.js";
import { setRegistry } from "./session.js";
import { keepFresh, refreshCases } from "./store.js";
import { renderCase } from "./views/case.js";
import { renderGuide } from "./views/guide.js";
import { renderHome } from "./views/home.js";
import { renderIntake } from "./views/intake.js";
import { refusal } from "./vocabulary.js";

const main = byId("main");
/** @type {(() => void) | null} */
let cleanup = null;
let firstRoute = true;
const narrow = window.matchMedia("(max-width: 960px)");
narrow.addEventListener("change", () => {
  if (!narrow.matches) /** @type {HTMLDetailsElement} */ (byId("tray-fold")).open = true;
});

async function boot() {
  renderTray(byId("tray"));
  try {
    setRegistry(await api.identities());
  } catch (error) {
    mount(byId("identity"), h("p", { class: "identity-warning" }, refusal(/** @type {any} */ (error).code) || "Identities could not be loaded."));
  }
  renderIdentitySwitcher(byId("identity"));
  await refreshCases();
  keepFresh(5000);

  startRouter((route) => {
    cleanup?.();
    cleanup = null;
    selectInTray(route.name === "case" ? route.id : null);
    for (const link of document.querySelectorAll("[data-route]")) {
      if (link.getAttribute("data-route") === route.name) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    // On narrow screens the tray starts folded: the overview already lists the waiting cases.
    const fold = /** @type {HTMLDetailsElement} */ (byId("tray-fold"));
    fold.open = !narrow.matches;
    document.title = "Procurement Digital Worker";
    if (route.name === "home") cleanup = renderHome(main);
    else if (route.name === "new") cleanup = renderIntake(main, route.sample);
    else if (route.name === "guide") cleanup = renderGuide(main);
    else if (route.name === "case") cleanup = renderCase(main, route.id);
    else {
      mount(
        main,
        h(
          "div",
          { class: "view" },
          h("h1", { class: "view-title" }, "This page does not exist"),
          h("a", { class: "button button-quiet", href: "#/" }, "Back to the desk"),
        ),
      );
    }
    // Move focus to the new content for keyboard and screen-reader users, but not on first load.
    if (!firstRoute) main.focus({ preventScroll: false });
    firstRoute = false;
    window.scrollTo({ top: 0 });
  });
}

boot();
