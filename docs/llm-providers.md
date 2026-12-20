# LLM providers

The AI investigation is **optional and advisory**. It writes a labelled "AI-generated suggestion — not verified" section into the review packet. Matching, totals, classification, routing, permissions and execution never depend on it (PRD §32.1, AC-08).

The default provider is `fake`. It runs offline, needs no API key, and returns a deterministic summary built only from the case data. The demo and every automated test use it.

## Data handling: read this first

- **Send only the synthetic fixtures in `data/` to a hosted provider.**
- Do not send real invoices, purchase orders or supplier data to any provider unless your organisation has authorised it explicitly and completed a data-handling review (PRD §14).
- Even with synthetic data, the prompt contains the case data (IDs, values, deterministic messages) and the invoice line descriptions. Those descriptions are marked as untrusted text.
- Keep the key in `.env`, which is gitignored. Never put it in `.env.example`, code, tickets or chat. The worker never logs the key or the prompt; audit events store only a SHA-256 hash of the prompt.

## Settings

Put these in `.env`; `.env.example` lists every setting.

| Setting | Meaning |
|---|---|
| `PW_INVESTIGATION_ENABLED` | `true` runs the AI step for `DISCREPANCY` and `BLOCKED` cases |
| `PW_LLM_PROVIDER` | `fake` (default), `anthropic` or `openai_compatible` |
| `PW_LLM_MODEL` | model name; required for real providers |
| `PW_LLM_API_KEY` | required for `anthropic`; optional for `openai_compatible` (local servers need none) |
| `PW_LLM_BASE_URL` | required for `openai_compatible` |
| `PW_LLM_TIMEOUT_SECONDS` | per-call timeout (default 20); a timeout is not retried |
| `PW_LLM_MAX_RETRIES` | retries for rate limits, 5xx and connection errors (default 2) |
| `PW_LLM_MAX_OUTPUT_TOKENS` | output budget (default 1024) |
| `PW_LLM_REASONING_EFFORT` | `openai_compatible` only: `minimal`, `low`, `medium`, `high` or `xhigh`. Unset sends nothing. Refused with `anthropic`. |

A real provider with a missing model, key or base URL fails at startup with a `ConfigError`, not on the first case.

The provider SDKs are an optional extra: `uv sync --all-extras --all-groups` installs them.

## Anthropic

```dotenv
PW_INVESTIGATION_ENABLED=true
PW_LLM_PROVIDER=anthropic
PW_LLM_MODEL=claude-haiku-5-5
PW_LLM_API_KEY=<your key>
```

The adapter builds the SDK client with `max_retries=0`, because the worker does its own retries. JSON output is requested by the prompt and enforced by the validation pipeline.

## Any OpenAI-compatible server

### Local server (for example Ollama)

```dotenv
PW_INVESTIGATION_ENABLED=true
PW_LLM_PROVIDER=openai_compatible
PW_LLM_BASE_URL=http://localhost:11434/v1
PW_LLM_MODEL=<a model you have pulled>
```

No key is needed. A local model keeps all prompt data on your machine.

### OpenAI

```dotenv
PW_LLM_PROVIDER=openai_compatible
PW_LLM_BASE_URL=https://api.openai.com/v1
PW_LLM_MODEL=<model name>
PW_LLM_API_KEY=<your key>
```

### Google Gemini (OpenAI-compatible endpoint)

```dotenv
PW_LLM_PROVIDER=openai_compatible
PW_LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
PW_LLM_MODEL=gemini-helium
PW_LLM_API_KEY=<your Gemini API key>
PW_LLM_REASONING_EFFORT=low
PW_LLM_MAX_OUTPUT_TOKENS=1024
PW_LLM_TIMEOUT_SECONDS=20
```

Use a fixed model name, not an alias such as `gemini-flash-latest`. An alias can change the model behind it, and the audit trail records the model name.

**Set `PW_LLM_REASONING_EFFORT` for Gemini.** Gemini models "think" before answering, and the hidden reasoning tokens count against `PW_LLM_MAX_OUTPUT_TOKENS`. They are also billed as output. Measured on `gemini-helium` with invoice 1024 (3 calls each):

| Setting | Time per call | Hidden tokens | Valid answers |
|---|---|---|---|
| default thinking, 4096 tokens | 12.6–14.8 s | ~2,500–3,800 | 2 of 3 (one was cut off) |
| `low`, 1024 tokens | 3.4–5.7 s | ~0 | 3 of 3 |

Without it, the default budget of 1024 tokens is used up by reasoning. The reply is then cut off and rejected as `output is not valid JSON`, or the call hits the 20-second timeout.

Google's free tier may use prompts to improve its products. That is acceptable only for the synthetic fixtures; see the data-handling section above.

The OpenAI-compatible adapter requests `response_format={"type": "json_object"}` at temperature 0. If a server rejects those parameters, the case's investigation ends as `UNAVAILABLE`, with an HTTP 400 in its error. That doesn't change the workflow.

## Checking a provider

1. **Live smoke test.** It sends invoice 1024 only and is never part of `uv run pytest -q`.

   ```bash
   PW_RUN_LIVE_TESTS=1 uv run pytest -m live -q
   ```

   It passes when the outcome is `COMPLETED` or `INVALID_OUTPUT`. An `INVALID_OUTPUT` result means the provider works but the model's answer was rejected.

2. **Preview on a paused case.** This re-runs only the investigation and leaves the workflow unchanged. The result is recorded as an `investigation_preview` audit event.

   ```bash
   uv run procurement-worker run --invoice data/invoices/invoice_1024.json --intake-id try-1
   uv run procurement-worker investigate <workflow_id>
   ```

## Reading `INVALID_OUTPUT` reasons

When the model's answer fails validation (PRD §32.6), the text is discarded and the reason is kept. You can find the reason in three places:

- the `Reason:` line of `procurement-worker investigate <id>`;
- the `error` field of the `investigation_failed` or `investigation_preview` audit event (`procurement-worker events <id> --json`);
- `investigation.error` in `procurement-worker status <id>` or in the API.

| Reason starts with | Meaning | What to try |
|---|---|---|
| `output is not valid JSON` / `not a JSON object` | prose around the JSON, more than one code fence, or a reply cut off at the token limit (thinking models) | `PW_LLM_REASONING_EFFORT=low` for a thinking model; otherwise a model that follows JSON instructions better |
| `schema: …` | missing or extra keys, or text too long (the location is named) | a larger `PW_LLM_MAX_OUTPUT_TOKENS` if the reply was cut off; otherwise a stronger model |
| `unknown discrepancy id …` | a fact cites an ID that is not in the case data | usually a weak model; the IDs must be copied exactly |
| `ungrounded number …` | the model invented or computed a number not in the case data | expected to happen sometimes; this check is a heuristic by design |
| `decision language …` | the model said to approve, reject or pay, or used the word "fraud" | the prompt forbids this; it is rejected on purpose |

Do not edit the prompt to make a model pass. Any change to the prompt text needs a new prompt version (`investigation.v2`), a new hash in `prompts.py`, and a rerun of the evaluation.
