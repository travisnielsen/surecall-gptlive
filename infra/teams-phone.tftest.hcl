mock_provider "azuread" {}
mock_provider "azurerm" {}
mock_provider "azapi" {}
mock_provider "random" {}

variables {
  enable_gateway                           = false
  enable_gateway_webhook_identity          = false
  enable_acs_eventgrid_topic               = false
  enable_gateway_event_subscription        = false
  enable_teams_phone_identity              = false
  allow_unverified_cross_tenant_experiment = false
  azure_tenant_id                          = null
  teams_phone_teams_tenant_id              = null
  subscription_id                          = "33333333-3333-3333-3333-333333333333"
  resource_group_name                      = "example-rg"
  location                                 = "eastus2"
  acs_data_location                        = "United States"
  public_network_access_enabled            = true
  gpt_live_model_version                   = "example"
  gpt_live_model_sku                       = "Standard"
  gpt_live_model_capacity                  = 1
  backend_deployment_name                  = "example"
  backend_model_name                       = "example"
  backend_model_version                    = "example"
  backend_model_sku                        = "Standard"
  backend_model_capacity                   = 1
  backend_image_digest                     = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  backend_operator_user_object_id          = "44444444-4444-4444-4444-444444444444"
}

run "disabled_by_default" {
  command = plan

  assert {
    condition     = output.teams_phone_identity == null
    error_message = "Calling identity must be disabled by default."
  }
}

run "managed_registry_and_image" {
  command = plan

  override_resource {
    target          = azurerm_container_registry.backend
    override_during = plan
    values = {
      id           = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.ContainerRegistry/registries/example"
      login_server = "example.azurecr.io"
    }
  }

  assert {
    condition = (
      azurerm_container_registry.backend.sku == "Basic" &&
      !azurerm_container_registry.backend.admin_enabled &&
      azurerm_container_registry.backend.public_network_access_enabled &&
      azurerm_role_assignment.registry_pull.scope == azurerm_container_registry.backend.id &&
      azurerm_container_app.backend.template[0].container[0].image == "example.azurecr.io/surecall-gptlive@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    )
    error_message = "The backend must pull the immutable image from its managed registry using RBAC."
  }
}

run "reject_missing_image_digest" {
  command = plan

  variables {
    backend_image_digest = null
  }

  expect_failures = [azurerm_container_app.backend]
}

run "reject_invalid_image_digest" {
  command = plan

  variables {
    backend_image_digest = "latest"
  }

  expect_failures = [var.backend_image_digest]
}

run "container_environment_logs_to_workspace" {
  command = plan

  override_resource {
    target          = azurerm_log_analytics_workspace.backend
    override_during = plan
    values = {
      id = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.OperationalInsights/workspaces/example"
    }
  }

  assert {
    condition = (
      azurerm_container_app_environment.backend.logs_destination == "log-analytics" &&
      azurerm_container_app_environment.backend.log_analytics_workspace_id == azurerm_log_analytics_workspace.backend.id
    )
    error_message = "The Container Apps environment must send logs to the configured Log Analytics workspace."
  }
}

run "private_storage_and_foundry_inbound" {
  command = plan

  assert {
    condition = (
      azurerm_storage_account.backend.public_network_access == "Disabled" &&
      !azurerm_storage_account.backend.shared_access_key_enabled &&
      azurerm_storage_account.backend.https_traffic_only_enabled &&
      azurerm_subnet.private_endpoints.private_endpoint_network_policies == "NetworkSecurityGroupEnabled" &&
      azurerm_private_endpoint.table.private_service_connection[0].subresource_names == tolist(["table"]) &&
      azurerm_private_dns_zone.table.name == "privatelink.table.core.windows.net"
    )
    error_message = "Table Storage must disable public and shared-key access and use its private endpoint and DNS zone."
  }

  assert {
    condition = (
      azurerm_cognitive_account.foundry.public_network_access_enabled &&
      azurerm_private_endpoint.foundry.private_service_connection[0].subresource_names == tolist(["account"]) &&
      contains(keys(azurerm_private_dns_zone.foundry), "privatelink.services.ai.azure.com") &&
      contains(keys(azurerm_private_dns_zone.foundry), "privatelink.openai.azure.com") &&
      contains(keys(azurerm_private_dns_zone.foundry), "privatelink.cognitiveservices.azure.com")
    )
    error_message = "Foundry must retain public access for phone and provide the private inbound endpoint and DNS zones."
  }
}

run "table_creation_permissions" {
  command = plan

  override_resource {
    target          = azurerm_storage_account.backend
    override_during = plan
    values = {
      id = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.Storage/storageAccounts/example"
    }
  }

  override_resource {
    target          = azapi_resource.backend_table
    override_during = plan
    values = {
      id = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.Storage/storageAccounts/example/tableServices/default/tables/SurecallDemo"
    }
  }

  assert {
    condition = (
      azurerm_role_assignment.table_data.scope == azapi_resource.backend_table.id &&
      azurerm_role_assignment.table_create.scope == azurerm_storage_account.backend.id &&
      toset(azurerm_role_definition.table_create.permissions[0].actions) == toset(["Microsoft.Storage/storageAccounts/tableServices/tables/write"])
    )
    error_message = "Table creation must be allowed at the storage account without broadening entity access."
  }
}

run "identity_disabled_allows_disabled_public_access" {
  command = plan

  variables {
    public_network_access_enabled = false
  }

  assert {
    condition     = output.teams_phone_identity == null
    error_message = "The network guard must not enable or require the optional Teams identity."
  }
}

run "gpt_live_model_and_deployment_are_distinct" {
  command = plan

  variables {
    gpt_live_deployment_name = "voice-experiment"
    gpt_live_model_name      = "gpt-live-1.2"
    gpt_live_model_version   = "2026-12-18"
  }

  assert {
    condition = (
      azurerm_cognitive_deployment.gpt_live.name == "voice-experiment" &&
      azurerm_cognitive_deployment.gpt_live.model[0].name == "gpt-live-1.2" &&
      azurerm_cognitive_deployment.gpt_live.model[0].version == "2026-12-18"
    )
    error_message = "The GPT-Live model and deployment name must remain independently configurable."
  }
}

run "cross_tenant_is_blocked" {
  command = plan

  variables {
    enable_teams_phone_identity  = true
    azure_tenant_id              = "11111111-1111-1111-1111-111111111111"
    teams_phone_teams_tenant_id  = "22222222-2222-2222-2222-222222222222"
    teams_phone_application_name = "example-application"
    teams_phone_bot_name         = "example-bot"
  }

  override_data {
    target = data.azurerm_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  override_data {
    target = data.azuread_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  expect_failures = [terraform_data.teams_phone_guard]
}

run "same_tenant_plan" {
  command = plan

  variables {
    enable_teams_phone_identity  = true
    azure_tenant_id              = "11111111-1111-1111-1111-111111111111"
    teams_phone_teams_tenant_id  = "11111111-1111-1111-1111-111111111111"
    teams_phone_application_name = "example-application"
    teams_phone_bot_name         = "example-bot"
  }

  override_data {
    target = data.azurerm_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  override_data {
    target = data.azuread_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  assert {
    condition = (
      length(azuread_application.teams_phone) == 1 &&
      azuread_application.teams_phone[0].sign_in_audience == "AzureADMyOrg"
    )
    error_message = "The same-tenant calling application must remain single-tenant."
  }
}

run "same_tenant_defaults" {
  command = plan

  variables {
    enable_teams_phone_identity = true
  }

  override_data {
    target = data.azurerm_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  override_data {
    target = data.azuread_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  override_resource {
    target          = random_string.suffix
    override_during = plan
    values          = { result = "demo1" }
  }

  assert {
    condition = (
      output.teams_phone_identity.azure_tenant_id == "11111111-1111-1111-1111-111111111111" &&
      output.teams_phone_identity.teams_tenant_id == "11111111-1111-1111-1111-111111111111" &&
      output.teams_phone_identity.subscription_id == var.subscription_id &&
      azuread_application.teams_phone[0].display_name == "surecall-dev-demo1-tpe" &&
      azurerm_bot_service_azure_bot.teams_phone[0].name == "surecall-dev-demo1-tpe"
    )
    error_message = "The opt-in setup must derive the same tenant and generate isolated identity names."
  }
}

run "cross_tenant_experiment_plan" {
  command = plan

  variables {
    enable_teams_phone_identity              = true
    allow_unverified_cross_tenant_experiment = true
    azure_tenant_id                          = "11111111-1111-1111-1111-111111111111"
    teams_phone_teams_tenant_id              = "22222222-2222-2222-2222-222222222222"
    teams_phone_application_name             = "example-application"
    teams_phone_bot_name                     = "example-bot"
  }

  override_data {
    target = data.azurerm_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  override_data {
    target = data.azuread_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  assert {
    condition = (
      azuread_application.teams_phone[0].sign_in_audience == "AzureADMultipleOrgs" &&
      azurerm_bot_service_azure_bot.teams_phone[0].microsoft_app_type == "SingleTenant" &&
      azurerm_bot_service_azure_bot.teams_phone[0].microsoft_app_tenant_id == "11111111-1111-1111-1111-111111111111"
    )
    error_message = "The isolated candidate must match the peer's app and bot identity pattern."
  }
}

run "teams_phone_rejects_disabled_public_access" {
  command = plan

  variables {
    enable_teams_phone_identity   = true
    azure_tenant_id               = "11111111-1111-1111-1111-111111111111"
    teams_phone_teams_tenant_id   = "11111111-1111-1111-1111-111111111111"
    teams_phone_application_name  = "example-application"
    teams_phone_bot_name          = "example-bot"
    public_network_access_enabled = false
  }

  override_data {
    target = data.azurerm_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  override_data {
    target = data.azuread_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  expect_failures = [terraform_data.teams_phone_guard]
}

run "experimental_opt_in_does_not_override_provider_tenant" {
  command = plan

  variables {
    enable_teams_phone_identity              = true
    allow_unverified_cross_tenant_experiment = true
    azure_tenant_id                          = "11111111-1111-1111-1111-111111111111"
    teams_phone_teams_tenant_id              = "22222222-2222-2222-2222-222222222222"
    teams_phone_application_name             = "example-application"
    teams_phone_bot_name                     = "example-bot"
  }

  override_data {
    target = data.azurerm_client_config.teams_phone[0]
    values = { tenant_id = "22222222-2222-2222-2222-222222222222" }
  }

  override_data {
    target = data.azuread_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  expect_failures = [terraform_data.teams_phone_guard]
}

run "experimental_opt_in_rejects_invalid_teams_tenant" {
  command = plan

  variables {
    enable_teams_phone_identity              = true
    allow_unverified_cross_tenant_experiment = true
    azure_tenant_id                          = "11111111-1111-1111-1111-111111111111"
    teams_phone_teams_tenant_id              = "00000000-0000-0000-0000-000000000000"
    teams_phone_application_name             = "example-application"
    teams_phone_bot_name                     = "example-bot"
  }

  override_data {
    target = data.azurerm_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  override_data {
    target = data.azuread_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  expect_failures = [terraform_data.teams_phone_guard]
}

run "wrong_subscription_tenant_is_blocked" {
  command = plan

  variables {
    enable_teams_phone_identity  = true
    azure_tenant_id              = "11111111-1111-1111-1111-111111111111"
    teams_phone_teams_tenant_id  = "11111111-1111-1111-1111-111111111111"
    teams_phone_application_name = "example-application"
    teams_phone_bot_name         = "example-bot"
  }

  override_data {
    target = data.azurerm_client_config.teams_phone[0]
    values = { tenant_id = "22222222-2222-2222-2222-222222222222" }
  }

  override_data {
    target = data.azuread_client_config.teams_phone[0]
    values = { tenant_id = "11111111-1111-1111-1111-111111111111" }
  }

  expect_failures = [terraform_data.teams_phone_guard]
}

run "registry_bootstrap_exposes_subscription" {
  command = apply

  plan_options {
    target = [azurerm_container_registry.backend]
  }

  assert {
    condition     = output.backend_registry_subscription_id == var.subscription_id
    error_message = "The targeted registry bootstrap must expose its subscription ID."
  }
}
