locals {
  foundry_project_endpoint = one(distinct([
    for endpoint in values(azurerm_cognitive_account_project.main.endpoints) :
    trimsuffix(endpoint, "/")
    if can(regex("^https://[^/]+/api/projects/[^/]+/?$", endpoint))
  ]))
  azure_mcp_endpoint   = "https://${azurerm_container_app.backend.ingress[0].fqdn}/mcp"
  gateway_voice_config = yamldecode(file("${path.module}/../voice/voice-assistant.yaml"))
  call_observer_config = yamldecode(file("${path.module}/../voice/call-observer.yaml"))
  call_observer_model_configured = (
    try(length(trimspace(var.call_observer_model_deployment_name)) > 0, false) &&
    try(length(trimspace(var.call_observer_model_name)) > 0, false) &&
    try(length(trimspace(var.call_observer_model_version)) > 0, false) &&
    try(length(trimspace(var.call_observer_model_sku)) > 0, false) &&
    try(var.call_observer_model_capacity > 0, false)
  )
  call_observer_enabled = var.enable_gateway && local.call_observer_model_configured
  voice_preview_headers = {
    "Foundry-Features" = "VoiceAgents=V1Preview"
  }
}

resource "terraform_data" "call_observer_guard" {
  count = var.enable_gateway ? 1 : 0

  lifecycle {
    precondition {
      condition     = local.call_observer_model_configured
      error_message = "The gateway requires a verified call observer model deployment name, model name, version, SKU, and positive capacity."
    }
  }
}

resource "azapi_data_plane_resource" "gateway_call_observer_agent" {
  count = local.call_observer_enabled ? 1 : 0

  type      = "Microsoft.Foundry/agents@v1"
  name      = local.call_observer_config.name
  parent_id = trimprefix(local.foundry_project_endpoint, "https://")

  body = {
    name = local.call_observer_config.name
    definition = {
      kind         = "prompt"
      model        = azurerm_cognitive_deployment.call_observer[0].name
      instructions = local.call_observer_config.instructions
      reasoning = {
        effort = var.call_observer_reasoning_effort
      }
      text = {
        format = {
          type   = "json_schema"
          name   = "call_observation"
          strict = true
          schema = jsondecode(file("${path.module}/../voice/call-observer-schema.json"))
        }
      }
    }
  }

  response_export_values = ["versions.latest.version"]
  depends_on             = [terraform_data.call_observer_guard]
}
