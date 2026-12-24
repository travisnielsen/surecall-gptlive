locals {
  foundry_project_endpoint = one(distinct([
    for endpoint in values(azurerm_cognitive_account_project.main.endpoints) :
    trimsuffix(endpoint, "/")
    if can(regex("^https://[^/]+/api/projects/[^/]+/?$", endpoint))
  ]))
  azure_mcp_endpoint   = "https://${azurerm_container_app.backend.ingress[0].fqdn}/mcp"
  local_mcp_endpoint   = var.devtunnel_url == null ? null : "${trimsuffix(trimsuffix(var.devtunnel_url, "/"), "/mcp")}/mcp"
  foundry_mcp_endpoint = var.mcp_mode == "local" ? local.local_mcp_endpoint : local.azure_mcp_endpoint
  voice_config         = yamldecode(file("${path.module}/../voice/azure.yaml")).services["surecall-voice"]
  voice_preview_headers = {
    "Foundry-Features" = "VoiceAgents=V1Preview"
  }
}

resource "azapi_resource" "foundry_mcp" {
  type                      = "Microsoft.CognitiveServices/accounts/projects/connections@2025-06-01"
  name                      = "surecall-mcp"
  parent_id                 = azurerm_cognitive_account_project.main.id
  schema_validation_enabled = false

  body = {
    properties = {
      category = "RemoteTool"
      target   = local.foundry_mcp_endpoint
      authType = "ProjectManagedIdentity"
      audience = azuread_application_identifier_uri.backend.identifier_uri
    }
  }

  lifecycle {
    precondition {
      condition     = var.mcp_mode != "local" || var.devtunnel_url != null
      error_message = "devtunnel_url is required when mcp_mode is local."
    }
  }

  depends_on = [azuread_app_role_assignment.foundry_mcp]
}

resource "azapi_data_plane_resource" "policy_agent" {
  type      = "Microsoft.Foundry/agents@v1"
  name      = "surecall-policy"
  parent_id = trimprefix(local.foundry_project_endpoint, "https://")

  body = {
    name = "surecall-policy"
    definition = {
      kind = "prompt"
      model = var.backend_active_model == "gpt-5.4" ? (
        azurerm_cognitive_deployment.backend_gpt54.name
      ) : azurerm_cognitive_deployment.backend.name
      instructions = file("${path.module}/../voice/backend-instructions.md")
      text         = { format = { type = "text" } }
      tools = [{
        type                  = "mcp"
        server_label          = "surecall"
        server_url            = local.foundry_mcp_endpoint
        project_connection_id = azapi_resource.foundry_mcp.id
        allowed_tools         = jsondecode(file("${path.module}/../voice/backend-tools.json"))
        require_approval      = "never"
      }]
    }
  }

  response_export_values = ["versions.latest.version"]

  lifecycle {
    prevent_destroy = true
  }
}

resource "azapi_data_plane_resource" "voice_agent" {
  type      = "Microsoft.Foundry/agents@v1"
  name      = "surecall-voice"
  parent_id = trimprefix(local.foundry_project_endpoint, "https://")

  create_headers = local.voice_preview_headers
  read_headers   = local.voice_preview_headers
  update_headers = local.voice_preview_headers
  delete_headers = local.voice_preview_headers

  body = {
    name = "surecall-voice"
    definition = {
      kind         = "voice"
      sub_protocol = "live"
      model_type   = "self_deployed"
      model        = azurerm_cognitive_deployment.gpt_live.name
      instructions = local.voice_config.instructions
      greeting     = local.voice_config.greeting
      store        = false
      delegation = {
        type          = "foundry_managed_agent"
        agent_name    = azapi_data_plane_resource.policy_agent.name
        agent_version = tostring(azapi_data_plane_resource.policy_agent.output.versions.latest.version)
      }
    }
  }

  response_export_values = ["versions.latest.version"]

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = can(regex("^[1-9][0-9]*$", tostring(azapi_data_plane_resource.policy_agent.output.versions.latest.version)))
      error_message = "Foundry must return a positive policy-agent version before creating the voice agent."
    }
  }
}
