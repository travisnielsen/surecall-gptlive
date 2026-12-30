# GPT-Live service-call demo

This is a **demo, single-caller POC**, not a service for real callers or
emergencies. A gateway connects a Foundry GPT-Live voice assistant and a call
observer agent to a Table Storage-backed caller/work-order backend. It verifies
the service address, takes new elevator or escalator issues, reports work-order
status, transfers on reported danger and ends the call. The service cannot
prove what a caller heard or said or guarantee truthful speech.

Source is organized under `src/`: `backend` hosts the operator and call-context
APIs, the greeting-name MCP lookup, shared logic and storage; `gateway` contains
the call/media bridge and workflow; and `web` contains the operator interface.
The backend Container App serves the API, MCP endpoint and built web interface.
The gateway uses a separate image and Container App. Its Event Grid route
remains separately gated.
Terraform uses a VNet-integrated Container App and private Table Storage and
manages the [voice assistant](voice/voice-assistant.yaml) and
[call observer](voice/call-observer.yaml) agents. Foundry has a private endpoint
for inbound access from the VNet.

```sh
PYTHONPATH=src:. uv run --locked python -m unittest discover -s tests -v
```

The tests use demo data and fake storage; they do not prove Azure or
phone behavior. See [backend and operator setup](voice/backend-integration.md),
the [detailed architecture](docs/architecture.md),
[deployment and test guide](docs/deployment.md),
[evaluation scenarios](docs/evaluation.md), and
[Teams Phone setup](docs/teams-phone.md). Terraform, model availability,
capacity, image registry, Foundry connections and routing require
further validation and separate deployment approval.

For persistent local Table Storage, see the
[WSL Azurite setup](voice/backend-integration.md#local-azurite-storage).
Separate [backend](src/backend/.env.example) and
[gateway](src/gateway/.env.example) environment templates document
local configuration and its current limitations. The operator page receives
its configuration from the backend.

Customer-specific working material belongs in `.private/`, which is excluded
from Git and container build contexts.

The peer application's code and infrastructure are MIT licensed; its
copyright and license are reproduced in [LICENSE](LICENSE).
