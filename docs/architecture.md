# Voice demo architecture

**Status:** Local implementation and infrastructure candidates only. No Azure
deployment, Foundry connection, phone binding, or live-call verification has
been performed. Components marked *candidate* require separate setup and
validation.

```mermaid
flowchart LR
  Caller["Demo caller<br/>one at a time"]
  Operator["Operator browser<br/>CRUD; arm/reset;<br/>prevent overlap"]

  subgraph Phone["Native phone path — candidate / unverified"]
    Teams["Teams Phone<br/>resource account"]
    Bot["Azure Bot / ACS<br/>calling integration"]
    Events["Event Grid<br/>call routing"]
    Teams -->|"call"| Bot
    Bot -->|"events"| Events
  end

  subgraph Foundry["Microsoft Foundry — candidate / unverified"]
    Live["GPT-Live Voice Agent<br/>self-deployed model<br/>store: false"]
    Prompt["Managed prompt agent<br/>pinned version; tagged output"]
    Conn["MCP project connection<br/>project managed identity"]
    Live -->|"managed delegation"| Prompt
    Prompt -->|"allowlisted tools"| Conn
  end

  subgraph App["One Container App — local code / candidate Azure host"]
    Ingress["HTTPS ingress<br/>Entra bearer authorization"]
    MCP["MCP frontend<br/>voice tools blocked pending<br/>trusted call identity"]
    API["REST API frontend<br/>operator endpoints"]
    Web["Operator page<br/>same-host static assets<br/>MSAL auth code + PKCE"]
    Backend["Shared backend logic<br/>caller + work-order operations"]
    Gate["Persistent safety/session logic<br/>issue + safety revisions<br/>latched hazard; expiry"]
    Ingress --> MCP
    Ingress --> API
    Web -->|"delegated token"| API
    MCP -.->|"blocked until call identity exists"| Backend
    API -->|"calls shared logic"| Backend
    Backend -->|"session, safety and<br/>work-order creation"| Gate
  end

  subgraph Data["Azure resources — Terraform candidates"]
    Table["Azure Table Storage<br/>same partition: session,<br/>callers, index, orders"]
    VNet["Demo VNet<br/>Container Apps subnet +<br/>private endpoint subnet"]
    TablePE["Table private endpoint + DNS<br/>public access disabled"]
    FoundryPE["Foundry inbound private endpoint<br/>+ private DNS"]
    NAT["NAT gateway<br/>outbound dependencies"]
    Identity["User-assigned managed identity<br/>Table Data Contributor"]
    Entra["Entra registrations<br/>MCP role; operator role + scope;<br/>public browser client"]
    Vault["Existing Key Vault<br/>diagnostic HMAC key"]
    ACR["Existing registry<br/>backend image"]
    Insights["Application Insights<br/>Foundry traces + safe spans"]
    Logs["Log Analytics workspace"]
    Identity -.->|"Table RBAC"| Table
    Identity -.->|"secret read"| Vault
    Identity -.->|"AcrPull"| ACR
    Insights --> Logs
  end

  Caller -->|"phone call"| Teams
  Events -.->|"native telephony path<br/>requires validation"| Live
  Conn -->|"public HTTPS; project identity token"| Ingress
  Conn -.->|"local mode: dev tunnel;<br/>project identity token"| LocalMCP["Local MCP backend<br/>Azurite; Entra authorization"]
  Operator -->|"load page / HTTPS"| Web
  Operator -.->|"sign-in + consent"| Entra
  Entra -.->|"role assignments + token validation"| Ingress
  Backend -->|"caller writes;<br/>caller + order reads"| TablePE
  Gate -->|"session state; conditional<br/>order creation transaction"| TablePE
  TablePE -->|"private link"| Table
  VNet --- TablePE
  VNet --- FoundryPE
  VNet --- NAT
  App -.->|"VNet-integrated"| VNet
  FoundryPE -.->|"private inbound access<br/>from VNet clients"| Foundry
  Vault -.->|"secret references"| App
  ACR -.->|"image"| App
  MCP -.->|"sanitized operation +<br/>diagnostic metadata spans"| Insights
  Live -.->|"project trace connection<br/>manual setup"| Insights
  subgraph Local["Local verification"]
    Tests["Unit and HTTP/MCP tests<br/>fake table; SDK batch serialization"]
  end
  Tests -.->|"no Azure or voice validation"| App
```

The operator-controlled session is **not** a trusted phone-call identity. The
model can speak independently of backend work and reports its own safety
answer. The blocked MCP path cannot record a hazard or transfer a call.
Concurrent callers, late requests, actual trace propagation, network
configuration and spoken behavior remain unverified. Use demo data only.
Foundry-to-MCP traffic uses public HTTPS, either to the Container App or the
selected local dev tunnel. The Foundry private
endpoint provides inbound access from the VNet; it does not make agent egress
private. Native Teams Phone is not supported with Foundry VNet injection.

Hosted MCP tools fail closed before accessing shared backend logic because
there is no trusted call identity. The operator REST endpoints remain
separately authorized; the gated REST creation path uses model-reported
safety state, while operator creation does not. The browser page and API are
candidates; live Entra sign-in remains unverified.

The editable [Excalidraw version](surecall-architecture.excalidraw) is a
component view; this Mermaid diagram shows the more detailed data and identity
relationships.
