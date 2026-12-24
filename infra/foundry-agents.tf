locals {
  foundry_project_endpoint = one(distinct([
    for endpoint in values(azurerm_cognitive_account_project.main.endpoints) :
    trimsuffix(endpoint, "/")
    if can(regex("^https://[^/]+/api/projects/[^/]+/?$", endpoint))
  ]))
  azure_mcp_endpoint   = "https://${azurerm_container_app.backend.ingress[0].fqdn}/mcp"
  gateway_voice_config = yamldecode(file("${path.module}/../voice/voice-assistant.yaml"))
  voice_preview_headers = {
    "Foundry-Features" = "VoiceAgents=V1Preview"
  }
}
