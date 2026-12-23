mock_provider "azuread" {}
mock_provider "azurerm" {}
mock_provider "azapi" {}
mock_provider "random" {}

variables {
  subscription_id                 = "33333333-3333-3333-3333-333333333333"
  resource_group_name             = "example-rg"
  location                        = "eastus2"
  acs_data_location               = "United States"
  public_network_access_enabled   = true
  gpt_live_deployment_name        = "live-deployment"
  gpt_live_model_version          = "example"
  gpt_live_model_sku              = "Standard"
  gpt_live_model_capacity         = 1
  backend_deployment_name         = "policy-deployment"
  backend_model_name              = "example"
  backend_model_version           = "example"
  backend_model_sku               = "Standard"
  backend_model_capacity          = 1
  backend_registry_id             = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.ContainerRegistry/registries/example"
  backend_registry_server         = "example.azurecr.io"
  backend_container_image         = "example.azurecr.io/backend:example"
  backend_key_vault_id            = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.KeyVault/vaults/example"
  backend_operator_user_object_id = "44444444-4444-4444-4444-444444444444"
  backend_diagnostic_secret_id    = "https://example.vault.azure.net/secrets/diagnostic"
  backend_diagnostic_run_label    = "demo-test"
}

override_resource {
  target          = azurerm_cognitive_account_project.main
  override_during = plan
  values = {
    id = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.CognitiveServices/accounts/example/projects/surecall-voice"
    endpoints = {
      "AI Foundry API" = "https://example.services.ai.azure.com/api/projects/surecall-voice"
    }
    identity = { principal_id = "66666666-6666-6666-6666-666666666666" }
  }
}

override_resource {
  target          = azurerm_container_app.backend
  override_during = plan
  values = {
    ingress = { fqdn = "backend.example.azurecontainerapps.io" }
  }
}

override_resource {
  target          = azuread_application.backend
  override_during = plan
  values = {
    id        = "/applications/55555555-5555-5555-5555-555555555555"
    client_id = "55555555-5555-5555-5555-555555555555"
  }
}

override_resource {
  target          = azuread_service_principal.backend
  override_during = plan
  values          = { object_id = "77777777-7777-7777-7777-777777777777" }
}

override_resource {
  target          = azapi_resource.foundry_mcp
  override_during = plan
  values = {
    id = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.CognitiveServices/accounts/example/projects/surecall-voice/connections/surecall-mcp"
  }
}

override_resource {
  target          = azapi_data_plane_resource.policy_agent
  override_during = plan
  values          = { output = { versions = { latest = { version = "7" } } } }
}

run "azure_mode" {
  command = plan

  assert {
    condition = (
      output.backend_mcp_endpoint == "https://backend.example.azurecontainerapps.io/mcp" &&
      output.foundry_mcp_endpoint == output.backend_mcp_endpoint &&
      azapi_resource.foundry_mcp.body.properties.target == output.backend_mcp_endpoint &&
      azapi_data_plane_resource.policy_agent.body.definition.tools[0].server_url == output.backend_mcp_endpoint
    )
    error_message = "Azure mode must configure the Container App endpoint in both the connection and agent."
  }

  assert {
    condition = (
      azapi_resource.foundry_mcp.body.properties.category == "RemoteTool" &&
      azapi_resource.foundry_mcp.body.properties.authType == "ProjectManagedIdentity" &&
      azapi_resource.foundry_mcp.body.properties.audience == "api://55555555-5555-5555-5555-555555555555" &&
      azapi_data_plane_resource.policy_agent.body.definition.tools[0].project_connection_id == azapi_resource.foundry_mcp.id &&
      azapi_data_plane_resource.policy_agent.body.definition.tools[0].require_approval == "never" &&
      toset(azapi_data_plane_resource.policy_agent.body.definition.tools[0].allowed_tools) == toset([
        "get_open_work_order", "get_caller_history", "set_issue",
        "record_safety", "report_hazard", "create_work_order"
      ])
    )
    error_message = "The policy agent must use the authenticated connection and the intended tool allowlist."
  }

  assert {
    condition = (
      azapi_data_plane_resource.policy_agent.parent_id == "example.services.ai.azure.com/api/projects/surecall-voice" &&
      azapi_data_plane_resource.policy_agent.body.definition.model == "policy-deployment" &&
      azapi_data_plane_resource.voice_agent.body.definition.model == "live-deployment" &&
      azapi_data_plane_resource.voice_agent.body.definition.delegation.agent_name == "surecall-policy" &&
      azapi_data_plane_resource.voice_agent.body.definition.delegation.agent_version == "7" &&
      azapi_data_plane_resource.voice_agent.body.definition.store == false &&
      azapi_data_plane_resource.voice_agent.create_headers["Foundry-Features"] == "VoiceAgents=V1Preview" &&
      azapi_data_plane_resource.voice_agent.read_headers["Foundry-Features"] == "VoiceAgents=V1Preview" &&
      azapi_data_plane_resource.voice_agent.update_headers["Foundry-Features"] == "VoiceAgents=V1Preview" &&
      azapi_data_plane_resource.voice_agent.delete_headers["Foundry-Features"] == "VoiceAgents=V1Preview"
    )
    error_message = "The voice agent must use the deployed models, policy version, and preview headers."
  }
}

run "local_mode" {
  command = plan

  variables {
    mcp_mode      = "local"
    devtunnel_url = "https://example.devtunnels.ms/"
  }

  assert {
    condition = (
      output.backend_mcp_endpoint == "https://backend.example.azurecontainerapps.io/mcp" &&
      output.foundry_mcp_endpoint == "https://example.devtunnels.ms/mcp" &&
      azapi_resource.foundry_mcp.body.properties.target == output.foundry_mcp_endpoint &&
      azapi_data_plane_resource.policy_agent.body.definition.tools[0].server_url == output.foundry_mcp_endpoint &&
      azurerm_container_app.backend.template[0].container[0].image == "example.azurecr.io/backend:example"
    )
    error_message = "Local mode must select the tunnel without omitting the Azure Container App."
  }
}

run "local_endpoint_with_path" {
  command = plan

  variables {
    mcp_mode      = "local"
    devtunnel_url = "https://example.devtunnels.ms/mcp"
  }

  assert {
    condition     = output.foundry_mcp_endpoint == "https://example.devtunnels.ms/mcp"
    error_message = "An explicit /mcp path must not be duplicated."
  }
}

run "reject_unknown_mode" {
  command = plan
  variables {
    mcp_mode = "other"
  }
  expect_failures = [var.mcp_mode]
}

run "require_local_url" {
  command = plan
  variables {
    mcp_mode = "local"
  }
  expect_failures = [azapi_resource.foundry_mcp]
}

run "reject_insecure_url" {
  command = plan
  variables {
    mcp_mode      = "local"
    devtunnel_url = "http://example.devtunnels.ms"
  }
  expect_failures = [var.devtunnel_url]
}

run "reject_url_credentials" {
  command = plan
  variables {
    mcp_mode      = "local"
    devtunnel_url = "https://user:password@example.devtunnels.ms/mcp"
  }
  expect_failures = [var.devtunnel_url]
}

run "reject_url_query" {
  command = plan
  variables {
    mcp_mode      = "local"
    devtunnel_url = "https://example.devtunnels.ms/mcp?token=example"
  }
  expect_failures = [var.devtunnel_url]
}

run "reject_url_fragment" {
  command = plan
  variables {
    mcp_mode      = "local"
    devtunnel_url = "https://example.devtunnels.ms/mcp#fragment"
  }
  expect_failures = [var.devtunnel_url]
}

run "reject_unexpected_url_path" {
  command = plan
  variables {
    mcp_mode      = "local"
    devtunnel_url = "https://example.devtunnels.ms/other"
  }
  expect_failures = [var.devtunnel_url]
}

run "reject_invalid_policy_version" {
  command = plan

  override_resource {
    target          = azapi_data_plane_resource.policy_agent
    override_during = plan
    values          = { output = { versions = { latest = { version = "0" } } } }
  }

  expect_failures = [azapi_data_plane_resource.voice_agent]
}
