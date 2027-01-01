---
search:
  exclude: true
---

# Gemini and OpenAI decisions on /jev

`labllm.server.jev` serves closed-question probability calls across TypeSafe, Gemini, and OpenAI. Three choices cost something if reversed.

**One `/jev` route and one request form serve all three providers.** `Jev` dispatches by `provider` across `TypeSafeJev`, `GeminiJev`, and `OpenAIJev`, while `Meter.jev`, `Unit.jev`, `Role`, `JevReply`, and `jev_form` stay unchanged. A calling repository switches models by passing a `Model` for `"typesafe"`, `"gemini"`, or `"openai"`, and existing TypeSafe cache keys stay valid. Adding a separate route would make callers rewrite roles and answer readers. The cost is that `/jev` keeps Jev's route name and question shape for every provider, and `OpenAIJev` translates `noul`, `choice`, and `score` questions and answers at the gateway while omitting `"refusal"` items.

**Gemini and OpenAI `/jev` calls go over `httpx` directly, not through LiteLLM.** `litellm==1.106.6` stays unchanged. LiteLLM's decisions path skips the per-call response hook that [0006](0006-the-gateway-server.md) uses to record the provider's own body, and its typed models fill missing probabilities with `0.0` and synthesize score confidence, breaking [0009](0009-jev-through-typesafes-sdk.md). `GeminiJev` and `OpenAIJev` post once over `httpx` with client retries off, decode raw response bytes with `json.loads`, and record the verbatim body and raw usage. The cost is maintaining two direct HTTP senders and upfront checks for `noul`, `choice`, and `score` questions in `labllm.server.jev`.

**Settings prices accept `<route>:<model>` keys.** A model such as `gpt-6-luna` serves both `/chat` and `/jev`, and charges nothing for output tokens on `/jev`. `Prices` checks `<route>:<model>` in the gateway settings before bare `<model>` and before LiteLLM's pinned table, so `jev:gpt-6-luna` reserves and bills zero output cost on `/jev` while `/chat` keeps its output price. The cost is a second lookup rule in `Prices`.

## Consequences

- Each `/jev` provider reads its API key at its first call, so a gateway missing `TYPESAFE_API_KEY`, `GEMINI_API_KEY`, or `OPENAI_API_KEY` still serves the other routes and providers.
- When Gemini blocks a prompt through `prompt_feedback.block_reason`, the gateway attaches any billed input cost to `Rejected.cost_usd` and does not retry.
- When OpenAI refuses every question in a call, the empty answer mapping follows the server's empty-reply retry as `ProviderUnavailable`.
- `OpenAIJev` exposes its translated questions through `as_sent`, so the ceiling reservation covers the expanded request.
- Tests play Gemini's and OpenAI's HTTP endpoints with `httpx.MockTransport` under a real `Server` and `Record`.
