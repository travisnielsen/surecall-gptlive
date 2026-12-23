# SureCall GPT-Live demo

This is a **demo, single-caller POC**, not a service for real callers or
emergencies. A Foundry GPT-Live voice agent is intended to delegate to a hosted
MCP server and a Table Storage-backed caller/work-order API. Hosted MCP tools
are blocked because requests cannot yet be reliably associated with a phone
call. The service cannot prove what a caller heard or said, guarantee truthful
speech, or transfer the caller. It is not a working voice-order workflow.

Local source includes a FastAPI/streamable-MCP host, persistent Azure Tables
adapter, single-caller policy, sanitized Azure Monitor spans, candidate
Terraform and Foundry definitions. These are **not deployed or validated in
Azure**. The original creation-disabled stdio experiment remains available
separately for its existing tests.

Source is organized under `src/`: `surecall/api` hosts the HTTP API,
`surecall/mcp` contains the MCP adapters, `surecall/backend`
holds shared logic and storage, and `web` contains the operator interface.
The same Container App serves the API, MCP endpoint, and built web interface.
The Terraform candidate uses a VNet-integrated Container App and private Table
Storage. Terraform manages the Foundry MCP connection and agent definitions;
it can select the Azure MCP endpoint or an authenticated local backend through
a dev tunnel without omitting the Azure backend. Foundry has public ingress for the native
phone path and a private
endpoint for inbound access from the VNet; Foundry-to-MCP calls remain public
HTTPS with Entra authorization.

```sh
PYTHONPATH=src:. uv run --locked python -m unittest discover -s tests -v
```

The tests use demo data and fake storage; they do not prove Azure or
phone behavior. See [managed delegation and operator setup](voice/backend-integration.md),
the [detailed architecture](docs/architecture.md),
[deployment and test guide](docs/deployment.md),
[evaluation scenarios](docs/evaluation.md), and
[Teams Phone setup](docs/teams-phone.md). Terraform, model availability,
capacity, image registry, Key Vault, Foundry connections and routing require
further validation and separate deployment approval.

For persistent local Table Storage, see the
[WSL Azurite setup](voice/backend-integration.md#local-azurite-storage).
The [backend environment template](.env.example) is used for local setup; the
operator page receives its configuration from the backend.

Customer-specific working material belongs in `.private/`, which is excluded
from Git and container build contexts.

The peer `surecall-agent` code and infrastructure are MIT licensed; its
copyright and license are reproduced in [LICENSE](LICENSE).
