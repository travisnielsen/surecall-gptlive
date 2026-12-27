# SureCall GPT-Live demo

This is a **demo, single-caller POC**, not a service for real callers or
emergencies. A gateway connects a Foundry GPT-Live voice assistant to a hosted
MCP server and a Table Storage-backed caller/work-order API. The service cannot
prove what a caller heard or said or guarantee truthful speech. The default
deployment does not provide voice work orders or transfers. An experimental,
default-off workflow is implemented locally but is not validated for live use.

Local source includes a FastAPI/streamable-MCP host, persistent Azure Tables
adapter, single-caller policy, sanitized Azure Monitor spans, candidate
Terraform and Foundry definitions. Their live integrations require separate
validation. The original creation-disabled stdio experiment remains available
separately for its existing tests.

Source is organized under `src/`: `surecall_backend` hosts the HTTP API, MCP
adapters, shared logic and storage; `surecall_gateway` contains the candidate
call/media bridge; and `web` contains the operator interface. The backend
Container App serves the API, MCP endpoint, and built web interface. The
gateway uses a separate image and Container App and is part of the standard
deployment. Its Event Grid route remains separately gated.
The Terraform candidate uses a VNet-integrated Container App and private Table
Storage. Terraform manages the standalone [voice assistant](voice/voice-assistant.yaml);
the gateway calls the Azure MCP endpoint directly using Entra authorization.
Foundry has a private endpoint for inbound access from the VNet.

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
Separate [backend](src/surecall_backend/.env.example) and
[gateway](src/surecall_gateway/.env.example) environment templates document
local configuration and its current limitations. The operator page receives
its configuration from the backend.

Customer-specific working material belongs in `.private/`, which is excluded
from Git and container build contexts.

The peer `surecall-agent` code and infrastructure are MIT licensed; its
copyright and license are reproduced in [LICENSE](LICENSE).
