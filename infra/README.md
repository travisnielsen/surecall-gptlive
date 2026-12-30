# Terraform reference

This directory manages the Azure resources, identities, model deployments and
Foundry agents for the voice demo. To deploy, follow the
[deployment guide](../docs/deployment.md).

## Files

| Area | Configuration |
| --- | --- |
| Providers and shared resources | [providers.tf](providers.tf), [main.tf](main.tf), [variables.tf](variables.tf), [outputs.tf](outputs.tf) |
| Registry, network, storage and telemetry | [registry.tf](registry.tf), [networking.tf](networking.tf), [data.tf](data.tf), [observability.tf](observability.tf) |
| Backend compute and identities | [compute.tf](compute.tf), [security.tf](security.tf) |
| Foundry models and agents | [aiservices.tf](aiservices.tf), [foundry-agents.tf](foundry-agents.tf) |
| Gateway, voice agent, Event Grid topic and route | [gateway.tf](gateway.tf) |
| Teams calling identity (optional) | [teams-phone.tf](teams-phone.tf) |

## Identities

| Identity | Purpose and access |
| --- | --- |
| Terraform deployer | Creates resources and role assignments; needs Foundry data-plane access and ACR build and read permissions. The subscription writer also needs Event Grid and webhook application permissions. |
| Backend managed identity | Pulls its image and accesses Table Storage. |
| Gateway managed identity | Pulls its image, accesses the Foundry project and ACS, and holds the backend `Mcp.Invoke` role. |
| Foundry project managed identity | Publishes telemetry. |
| Backend API and operator applications | Expose the MCP and operator permissions. Operator sign-in is authorized separately from the gateway. |
| Gateway webhook application | Defines the role that Event Grid and the subscription writer use for authenticated delivery. |
| Teams calling application and Azure Bot | Connect the Teams resource account to ACS. The account, number and consent come from [Teams Phone setup](../docs/deployment.md#4-set-up-teams-phone). |

The gateway's ACS role is broad: it also permits deleting the ACS resource and
managing its keys. Review that scope before deploying.

## Check changes

These run locally; the tests use mock providers and don't prove that Azure
accepts the configuration.

```sh
terraform -chdir=infra init -input=false
terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra validate
terraform -chdir=infra test
```
