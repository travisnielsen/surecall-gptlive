# Project context

This repository is a demo/POC and MVP using only demo data. Favor practical,
proportionate solutions over production-grade infrastructure and processes.

- Distinguish actual deployment blockers from optional production hardening.
- Consider cost and complexity before recommending additional Azure services.
- Preserve the intended demo behavior and verify changes; be explicit about
  functionality or safety guarantees that are not implemented.

## Keeping the prompts and gateway aligned

A behaviour usually spans the voice prompt, the observer prompt and the gateway.
Change them together and give each rule one home:

| Concern | Home |
| --- | --- |
| State, gates, what may happen next | Gateway code |
| Conversation style, what to collect, when to delegate | `voice/voice-assistant.yaml` |
| What the caller's words mean | `voice/call-observer.yaml` |
| Whether an issue matches an open order | Duplicate verifier in `src/gateway/call_observer.py` |
| Fixed phrases, moment-specific instructions | `src/gateway/messages.json` |
| Observer output fields | Pydantic models; regenerate `voice/call-observer-schema.json` |

- Before adding a prompt rule, check whether the gateway can enforce it or an
  existing rule can be reworded or removed. Keep prompts short and sectioned.
- Describe the wanted behaviour. Do not quote unwanted phrases, which primes them.
- A rule needed only at one moment travels with that gateway message, kept short
  enough not to split the directive (500 bytes).
- Do not script questions the model can ask naturally. The observer reads a short
  answer against the question actually asked.
- Gateway gates must not match the voice agent's wording. The observer judges what
  was asked; the gateway only labels which question it last sent. The exception is
  audio timing for the transfer announcement and gateway-requested goodbyes, which
  still match `messages.json`.
- `session.commentary.append` is for words to be spoken; `session.thinking.append`
  is for quiet context.
- The closing words in the voice prompt and the `messages.json` goodbyes must
  agree, or the gateway cannot time the audio before hanging up.
- Keep schema field descriptions to one line; judgement rules go in the prompt.

For observer prompt, schema or model changes, add or adjust a case in
`voice/evals/observer_cases.json` and compare runs before and after:

```bash
PYTHONPATH=src uv run python scripts/eval_observer.py --repeat 3 --publish RUN_NAME
```

It records a run in the Foundry evaluation `call-observer`. There is no offline
eval for the voice prompt; check voice changes with live test calls. Prompt
changes take effect after `bash scripts/deploy.sh --build-gateway`.
