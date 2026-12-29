locals {
  foundry_project_endpoint = one(distinct([
    for endpoint in values(azurerm_cognitive_account_project.main.endpoints) :
    trimsuffix(endpoint, "/")
    if can(regex("^https://[^/]+/api/projects/[^/]+/?$", endpoint))
  ]))
  azure_mcp_endpoint      = "https://${azurerm_container_app.backend.ingress[0].fqdn}/mcp"
  gateway_voice_config    = yamldecode(file("${path.module}/../voice/voice-assistant.yaml"))
  workflow_voice_config   = yamldecode(file("${path.module}/../voice/voice-assistant-workflow.yaml"))
  gateway_semantic_config = yamldecode(file("${path.module}/../voice/semantic-observer.yaml"))
  gateway_matcher_config  = yamldecode(file("${path.module}/../voice/order-matcher.yaml"))
  semantic_model_configured = (
    try(length(trimspace(var.semantic_model_deployment_name)) > 0, false) &&
    try(length(trimspace(var.semantic_model_name)) > 0, false) &&
    try(length(trimspace(var.semantic_model_version)) > 0, false) &&
    try(length(trimspace(var.semantic_model_sku)) > 0, false) &&
    try(var.semantic_model_capacity > 0, false)
  )
  semantic_agent_enabled = var.enable_gateway && local.semantic_model_configured
  workflow_enabled = (
    var.enable_gateway_workflow && local.semantic_agent_enabled && var.gateway_transfer_number != null
  )
  voice_preview_headers = {
    "Foundry-Features" = "VoiceAgents=V1Preview"
  }
}

resource "azapi_data_plane_resource" "gateway_order_matcher" {
  count = local.semantic_agent_enabled ? 1 : 0

  type      = "Microsoft.Foundry/agents@v1"
  name      = local.gateway_matcher_config.name
  parent_id = trimprefix(local.foundry_project_endpoint, "https://")

  body = {
    name = local.gateway_matcher_config.name
    definition = {
      kind         = "prompt"
      model        = azurerm_cognitive_deployment.semantic[0].name
      instructions = local.gateway_matcher_config.instructions
      text = {
        format = {
          type   = "json_schema"
          name   = "order_match"
          strict = true
          schema = jsondecode(file("${path.module}/../voice/order-matcher-schema.json"))
        }
      }
    }
  }

  response_export_values = ["versions.latest.version"]
}

resource "terraform_data" "semantic_agent_guard" {
  count = var.enable_gateway ? 1 : 0

  lifecycle {
    precondition {
      condition     = local.semantic_model_configured
      error_message = "The gateway requires a verified semantic model deployment name, model name, version, SKU, and positive capacity."
    }
  }
}

resource "azapi_data_plane_resource" "gateway_semantic_agent" {
  count = local.semantic_agent_enabled ? 1 : 0

  type      = "Microsoft.Foundry/agents@v1"
  name      = local.gateway_semantic_config.name
  parent_id = trimprefix(local.foundry_project_endpoint, "https://")

  body = {
    name = local.gateway_semantic_config.name
    definition = {
      kind         = "prompt"
      model        = azurerm_cognitive_deployment.semantic[0].name
      instructions = local.gateway_semantic_config.instructions
      reasoning = {
        effort = var.semantic_reasoning_effort
      }
      text = {
        format = {
          type   = "json_schema"
          name   = "semantic_observation"
          strict = true
          schema = jsondecode(file("${path.module}/../voice/semantic-observer-schema.json"))
        }
      }
    }
  }

  response_export_values = ["versions.latest.version"]
  depends_on             = [terraform_data.semantic_agent_guard]
}
