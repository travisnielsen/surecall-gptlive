# SureCall GPT-Live

This is a reference implementation that showcases using [GPT-Live](https://developers.openai.com/api/docs/guides/live) to provide natural, full-duplex conversational AI for typical customer service use cases. The conversation is shaped
and constrained by explicit business policy and workflow rules.

This design includes the following components:

```mermaid
flowchart LR
    Caller["Caller"]
    Gateway["Gateway"]
    Backend["Backend"]

    subgraph Foundry["Microsoft Foundry"]
        Live["GPT-Live voice agent<br/>gpt-live-1.2"]
        Observer["Call-observer agent<br/>gpt-5.4-mini"]
    end

    Caller <-->|"Natural voice"| Live
    Live <-->|"Live audio + delegation events"| Gateway
    Gateway -->|"Approved facts + instructions"| Live
    Gateway <-->|"Authorized application actions"| Backend
    Gateway -->|"Checkpoints"| Observer
    Observer -->|"Interpreted observations"| Gateway
```

During a call, the voice agent speaks with the caller and collects the service
request. At important checkpoints, it sends delegation events for the gateway
to handle. The gateway and backend validate information and perform allowed
application actions. The call-observer agent reviews the conversation at each
checkpoint and extracts structured facts, such as an address, issue description
or safety concern. The gateway sends approved facts and instructions back into
the GPT-Live session to steer the call.

## GPT-Live in Microsoft Foundry

GPT-Live is OpenAI's full-duplex voice model. Microsoft Foundry makes it
available in a Voice Agent, where it handles natural, real-time speech instead
of a sequence of separate text requests.

The Foundry Voice Agent provides the managed agent experience around GPT-Live:
versioned agent definitions, structured session inputs, greetings, native
delegation events and agent tracing. This gives the application a repeatable
voice configuration while retaining control of business actions and call state.

This project uses GPT-Live for two design concepts:

- **Full-duplex conversation:** The caller and agent can speak with each other
  in both directions, while the agent can respond to interruptions naturally.
- **Natural-language checkpoints:** GPT-Live delegates meaningful steps, such
  as address verification or saving an issue, instead of requiring the caller
  to navigate fixed menu choices.

A delegation is a signal from the voice agent that the application should
interpret the conversation and decide what happens next. The gateway owns that
decision and keeps access to business data and actions separate from the model.

The application retains control. GPT-Live can lead the conversation, but the
gateway decides what caller facts are shared and which actions are allowed.
This demo can verify a service address, collect an issue, report a work-order
status, transfer on reported danger, and end the call.
It cannot prove what a caller heard or said, and it does not guarantee truthful
speech.

## Main components

- **GPT-Live voice agent:** Holds the spoken conversation and sends
  delegation events at validation, retrieval, save and closing checkpoints.
- **Gateway:** Connects phone media to GPT-Live, carries the call workflow,
  and decides how delegation events are handled.
- **Backend:** Provides the operator interface and APIs, looks up demo caller
  names, and reads or writes work-order data.
- **Call-observer agent:** Converts retained conversation and checkpoint data
  into structured observations for the gateway.

The source is organized under `src/`: `backend` contains the application API,
greeting-name lookup and data logic; `gateway` contains the call and media bridge; and
`web` contains the operator interface. The backend app serves the API, MCP
endpoint and web interface. The gateway runs as a separate app.

## Project boundaries

This is a proof-of-concept demo that uses synthetic data and fake storage in
tests.

For a full view of the runtime and safety boundaries, see the
[detailed architecture](docs/architecture.md).

## Links

### Learn and run

- [GPT-Live overview](https://learn.microsoft.com/azure/foundry/openai/concepts/gpt-live)
- [GPT-Live Voice Agent integration](https://learn.microsoft.com/azure/foundry/agents/how-to/gpt-live-integration)
- [Backend and operator setup](voice/backend-integration.md)
- [Local Azurite setup](voice/backend-integration.md#local-azurite-storage)
- [Deployment and test guide](docs/deployment.md)
- [Evaluation scenarios](docs/evaluation.md)
- [Teams Phone setup](docs/teams-phone.md)
- [Backend environment template](src/backend/.env.example)
- [Gateway environment template](src/gateway/.env.example)

### Configuration and component definitions

- [Voice agent](voice/voice-assistant.yaml)
- [Call-observer agent](voice/call-observer.yaml)
- [Architecture diagram and design details](docs/architecture.md)
- [MIT license](LICENSE)

Customer-specific working material belongs in `.private/`, which is excluded
from Git and container build contexts.
