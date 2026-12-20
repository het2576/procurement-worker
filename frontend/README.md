# Reviewer dashboard

A web interface for the Procurement Digital Worker. A reviewer sees which invoices wait for a
decision, compares each invoice with its purchase order line by line, reads the AI note and
records a decision. Operators resume stalled cases from the same page.

It is a separate client of the worker's HTTP API. It holds no business rules: matching,
permissions, routing and execution are all decided by the server, which re-checks every request.
The page only shows what the server says and passes on what the person decides.

## Run it

```bash
uv run procurement-worker serve          # from the project root
# open http://127.0.0.1:8000/
```

`serve` hosts this folder at `/` and the API beside it. Nothing needs installing or building.

## Layout

```
frontend/
  index.html              page shell: dev-only strip, tray, main area
  styles/
    tokens.css            colours, type scale, spacing, fonts
    base.css              reset, type, buttons and form controls
    layout.css            shell, tray, case grid, breakpoints
    components.css        ledger, margin note, decision form, stamp, record, intake
  src/
    main.js               start-up and routing
    api.js                the only module that talks to the server
    session.js            who the person is acting as (dev-only)
    store.js              the shared case list
    router.js             hash routes: #/, #/new[/<sample>], #/guide, #/cases/<id>
    guidance.js           where a case is and what to do next (pure, tested)
    dom.js                element builder; text only, never HTML parsing
    format.js             display formatting; money stays a string
    vocabulary.js         plain-language names for the server's codes
    components/           tray, identity switcher, stages, next step, variance, ledger,
                          margin note, decision form, stamp, record
    views/                overview, case, new invoice, how it works
  assets/                 favicon; Archivo and Newsreader fonts (SIL OFL, see fonts/OFL-*.txt)
  tests/                  Node's built-in test runner; no packages
```

## Rules the code follows

- **Untrusted text stays text.** Invoice and PO fields can contain anything, including
  instructions. Every value reaches the page through `dom.js`, which appends text nodes only.
  `tests/safety.test.js` fails if any source uses `innerHTML`, `eval` or similar.
- **Money is never a float.** The API sends decimals as strings, and the page shows them as
  received. A pasted invoice is sent as the exact text that was pasted.
- **The server decides.** Decision options mirror `allowed_decisions` from the server, so people
  see only what their role may do. The server still enforces every rule, and its refusals are
  shown with their code.
- **The AI note is labelled and set apart.** It sits in the margin, outside the record, under the
  label "AI-generated suggestion — not verified".
- **Strict Content-Security-Policy.** There is no inline script or style, and nothing is loaded
  from other origins. The fonts are served locally, so the page works offline.
- **Accessible.** Keyboard focus is visible, a skip link is provided, colour is never the only
  signal, and reduced-motion settings are respected.

## Finding your way

Every screen answers "what do I do now?":

- **Overview.** The headline says what is waiting, and one button opens the case that has
  waited longest. Below it: the waiting cases, the recently finished ones, and the four steps an
  invoice goes through.
- **Case.** A four-stage track shows where the case is (read, compared, decided, closed). Under
  the headline difference, a panel says what to do next, with one button. If someone else must
  act, for example an operator, the button switches "Acting as" to that person. When the case is
  finished, it links to the next waiting case.
- **Check a new invoice.** Pick a sample; a bar fixed to the bottom of the screen names it and
  holds the start button. Samples already on the desk say that a new check will be flagged as a
  duplicate invoice. The intake ID is filled in and folded away.
- **How it works** (`#/guide`) explains the journey, the colours, who can do what (from the live
  identity list), and links to four samples that each show one path.

## Design

The theme is a reviewer's desk. The page is carbon blue, the colour of the copy paper in an
invoice set, and the work is laid on it as white sheets. Colours carry meaning and are never the
only signal:

- **Canary** is what the invoice says: its ledger column, its figure, the cases that need a decision.
- **Rose** is what the purchase order says.
- **Carbon ink** is the system's own voice and the reviewer's actions.
- **Stamp red** is what fails or blocks. **Ledger green** is what agrees.

The case opens with the variance equation: the invoice figure against the PO figure, and the
difference, each underlined in its copy's colour. It is the one thing a reviewer needs before
reading anything else. Below it, the ledger lists every check, and the decision is a printed form
with tick boxes and a ruled line for the reason.

The AI note lies beside the sheets as tracing paper: translucent and outside the record, always
under its label. A decision ends with a rubber stamp. That is the page's only animation, and it
plays once. On the overview, waiting invoices are shipping tags, edged in the colour of the issue.

Two typefaces, each with one job:

- **Archivo** (variable width and weight) is the system's voice. It is set wide and heavy for
  invoice numbers and headlines, and narrow for data. Its figures are tabular, so amounts line up.
- **Newsreader** is reserved for words people and the AI wrote: reasons, requests, the AI note.

Both are served from `assets/fonts`, so the strict CSP holds and the page works offline.

## Test

```bash
cd frontend && npm test        # or: node --test tests/*.test.js
```

`uv run pytest -q` runs these tests too when Node 22+ is installed.

## Limits

This is a development tool, like the API. Identities come from a picker, not a login, and the
picker can claim any registered person. See `docs/limitations.md` §5 before using it anywhere
real data or real people are involved.
