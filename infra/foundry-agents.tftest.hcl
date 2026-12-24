mock_provider "azuread" {}
mock_provider "azurerm" {}
mock_provider "azapi" {}
mock_provider "random" {}

variables {
  enable_acs_eventgrid_topic        = false
  enable_gateway_event_subscription = false
  gateway_webhook_origin            = null
  azure_tenant_id                   = null
  teams_phone_teams_tenant_id       = null
  enable_teams_phone_identity       = false
  mcp_mode                          = "azure"
  devtunnel_url                     = null
  subscription_id                   = "33333333-3333-3333-3333-333333333333"
  resource_group_name               = "example-rg"
  location                          = "eastus2"
  acs_data_location                 = "United States"
  public_network_access_enabled     = true
  gpt_live_deployment_name          = "live-deployment"
  gpt_live_model_version            = "example"
  gpt_live_model_sku                = "Standard"
  backend_deployment_name           = "policy-deployment"
  backend_model_name                = "example"
  backend_model_version             = "example"
  backend_model_sku                 = "Standard"
  backend_model_capacity            = 1
  backend_image_digest              = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  backend_operator_user_object_id   = "44444444-4444-4444-4444-444444444444"
  gateway_image_digest              = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
  gateway_target_raw_id             = "28:orgid:example"
  gateway_eventgrid_client_id       = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
}

run "acs_system_topic_disabled_by_default" {
  command = plan

  assert {
    condition = (
      length(azurerm_eventgrid_system_topic.acs) == 0 &&
      length(azurerm_eventgrid_system_topic_event_subscription.gateway) == 0 &&
      output.acs_eventgrid_system_topic_id == null
    )
    error_message = "The ACS system topic and gateway subscription must not be created by default."
  }
}

run "acs_system_topic_can_be_prepared_independently" {
  command = plan

  variables {
    enable_acs_eventgrid_topic      = true
    enable_gateway                  = false
    enable_gateway_webhook_identity = false
  }

  assert {
    condition = (
      length(azurerm_eventgrid_system_topic.acs) == 1 &&
      azurerm_eventgrid_system_topic.acs[0].location == "global" &&
      azurerm_eventgrid_system_topic.acs[0].source_resource_id == azurerm_communication_service.main.id &&
      azurerm_eventgrid_system_topic.acs[0].topic_type == "Microsoft.Communication.CommunicationServices" &&
      length(azurerm_eventgrid_system_topic_event_subscription.gateway) == 0 &&
      length(azurerm_container_app.gateway) == 0 &&
      length(azuread_application.gateway_webhook) == 0
    )
    error_message = "The system topic must target ACS and be independently preparable without the gateway or webhook identity."
  }
}

run "gateway_subscription_requires_topic" {
  command = plan

  variables {
    enable_acs_eventgrid_topic         = false
    enable_gateway                     = true
    enable_gateway_webhook_identity    = true
    enable_gateway_event_subscription  = true
    gateway_image_digest               = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    gateway_target_raw_id              = "28:orgid:example"
    gateway_eventgrid_client_id        = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    gateway_eventgrid_writer_object_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
  }

  expect_failures = [terraform_data.gateway_subscription_guard]
}

run "gateway_subscription_requires_gateway" {
  command = plan

  variables {
    enable_acs_eventgrid_topic         = true
    enable_gateway                     = false
    enable_gateway_webhook_identity    = true
    enable_gateway_event_subscription  = true
    gateway_eventgrid_client_id        = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    gateway_eventgrid_writer_object_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
  }

  expect_failures = [terraform_data.gateway_subscription_guard]
}

run "gateway_subscription_requires_writer" {
  command = plan

  variables {
    enable_acs_eventgrid_topic         = true
    enable_gateway                     = true
    enable_gateway_webhook_identity    = true
    enable_gateway_event_subscription  = true
    gateway_image_digest               = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    gateway_target_raw_id              = "28:orgid:example"
    gateway_eventgrid_client_id        = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    gateway_eventgrid_writer_object_id = null
  }

  expect_failures = [terraform_data.gateway_subscription_guard]
}

run "gateway_subscription_routes_only_the_configured_target" {
  command = plan

  variables {
    enable_acs_eventgrid_topic         = true
    enable_gateway                     = true
    enable_gateway_webhook_identity    = true
    enable_gateway_event_subscription  = true
    gateway_image_digest               = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    gateway_target_raw_id              = "28:orgid:example"
    gateway_eventgrid_client_id        = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    gateway_eventgrid_writer_object_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
  }

  override_resource {
    target          = azurerm_container_app.gateway[0]
    override_during = plan
    values          = { ingress = { fqdn = "gateway.example.azurecontainerapps.io" } }
  }

  override_resource {
    target          = random_string.suffix
    override_during = plan
    values          = { result = "abcde" }
  }

  assert {
    condition = (
      length(azurerm_eventgrid_system_topic_event_subscription.gateway) == 1 &&
      azurerm_eventgrid_system_topic_event_subscription.gateway[0].system_topic == azurerm_eventgrid_system_topic.acs[0].name &&
      azurerm_eventgrid_system_topic_event_subscription.gateway[0].event_delivery_schema == "EventGridSchema" &&
      toset(azurerm_eventgrid_system_topic_event_subscription.gateway[0].included_event_types) == toset(["Microsoft.Communication.IncomingCall"]) &&
      azurerm_eventgrid_system_topic_event_subscription.gateway[0].webhook_endpoint[0].url == "https://gateway.example.azurecontainerapps.io/events" &&
      azurerm_eventgrid_system_topic_event_subscription.gateway[0].webhook_endpoint[0].active_directory_tenant_id == data.azuread_client_config.backend.tenant_id &&
      azurerm_eventgrid_system_topic_event_subscription.gateway[0].webhook_endpoint[0].active_directory_app_id_or_uri == azuread_application.gateway_webhook[0].client_id &&
      azurerm_eventgrid_system_topic_event_subscription.gateway[0].webhook_endpoint[0].preferred_batch_size_in_kilobytes == 64 &&
      azurerm_eventgrid_system_topic_event_subscription.gateway[0].advanced_filter[0].string_in[0].key == "data.to.rawId" &&
      toset(azurerm_eventgrid_system_topic_event_subscription.gateway[0].advanced_filter[0].string_in[0].values) == toset(["28:orgid:example"]) &&
      azurerm_eventgrid_system_topic_event_subscription.gateway[0].retry_policy[0].max_delivery_attempts == 2 &&
      azurerm_eventgrid_system_topic_event_subscription.gateway[0].retry_policy[0].event_time_to_live == 1
    )
    error_message = "The subscription must deliver only the configured ACS target to the authenticated gateway webhook."
  }
}

run "gateway_subscription_can_route_to_local_tunnel" {
  command = plan

  variables {
    enable_acs_eventgrid_topic         = true
    enable_gateway                     = true
    enable_gateway_webhook_identity    = true
    enable_gateway_event_subscription  = true
    gateway_eventgrid_writer_object_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    gateway_webhook_origin             = "https://example.use.devtunnels.ms/"
  }

  assert {
    condition     = azurerm_eventgrid_system_topic_event_subscription.gateway[0].webhook_endpoint[0].url == "https://example.use.devtunnels.ms/events"
    error_message = "The local tunnel override must route Event Grid to the gateway events endpoint."
  }
}

override_resource {
  target          = azurerm_container_registry.backend
  override_during = plan
  values = {
    login_server = "example.azurecr.io"
    id           = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.ContainerRegistry/registries/example"
  }
}

override_resource {
  target          = azurerm_communication_service.main
  override_during = plan
  values = {
    id = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.Communication/communicationServices/example"
  }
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
  target          = azurerm_application_insights.backend
  override_during = plan
  values = {
    id                = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.Insights/components/example"
    connection_string = "InstrumentationKey=00000000-0000-0000-0000-000000000000"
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

override_resource {
  target          = azurerm_user_assigned_identity.gateway[0]
  override_during = plan
  values = {
    id           = "/subscriptions/33333333-3333-3333-3333-333333333333/resourceGroups/example-rg/providers/Microsoft.ManagedIdentity/userAssignedIdentities/gateway"
    principal_id = "88888888-8888-8888-8888-888888888888"
    client_id    = "99999999-9999-9999-9999-999999999999"
  }
}

override_resource {
  target          = azapi_data_plane_resource.gateway_voice_agent[0]
  override_during = plan
  values          = { output = { versions = { latest = { version = "3" } } } }
}

override_resource {
  target          = azuread_application.gateway_webhook[0]
  override_during = plan
  values = {
    id        = "/applications/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    client_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
  }
}

override_resource {
  target          = azuread_service_principal.gateway_webhook[0]
  override_during = plan
  values          = { object_id = "dddddddd-dddd-dddd-dddd-dddddddddddd" }
}

override_resource {
  target          = random_uuid.gateway_eventgrid_role[0]
  override_during = plan
  values          = { result = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee" }
}

override_data {
  target          = data.azuread_service_principal.gateway_eventgrid[0]
  override_during = plan
  values          = { object_id = "cccccccc-cccc-cccc-cccc-cccccccccccc" }
}

run "azure_mode" {
  command = plan

  assert {
    condition = (
      length(azurerm_user_assigned_identity.gateway) == 1 &&
      length(azurerm_role_assignment.gateway_acs_operator) == 1 &&
      length(azuread_app_role_assignment.gateway_mcp) == 1 &&
      length(azurerm_container_app.gateway) == 1 &&
      length(azapi_data_plane_resource.gateway_voice_agent) == 1 &&
      length(azuread_application.gateway_webhook) == 1 &&
      length(azuread_app_role_assignment.gateway_eventgrid) == 1 &&
      length(azurerm_eventgrid_system_topic_event_subscription.gateway) == 0
    )
    error_message = "The gateway, agent, and identities must be present by default without enabling call routing."
  }

  assert {
    condition = (
      azuread_application_redirect_uris.operator_browser.type == "SPA" &&
      toset(azuread_application_redirect_uris.operator_browser.redirect_uris) == toset([
        "https://backend.example.azurecontainerapps.io/operator",
        "http://localhost:8000/operator",
        "http://127.0.0.1:8000/operator",
      ])
    )
    error_message = "The operator SPA must allow the Azure and local operator redirects."
  }

  assert {
    condition = (
      azapi_resource.foundry_application_insights.parent_id == azurerm_cognitive_account_project.main.id &&
      azapi_resource.foundry_application_insights.body.properties.category == "AppInsights" &&
      azapi_resource.foundry_application_insights.body.properties.target == azurerm_application_insights.backend.id &&
      azapi_resource.foundry_application_insights.body.properties.authType == "ProjectManagedIdentity" &&
      azapi_resource.foundry_application_insights.body.properties.isSharedToAll == false &&
      azapi_resource.foundry_application_insights.body.properties.metadata.ResourceId == azurerm_application_insights.backend.id &&
      azapi_resource.foundry_application_insights.body.properties.metadata.ApplicationInsightsConnectionString == azurerm_application_insights.backend.connection_string &&
      azurerm_role_assignment.foundry_trace_publisher.scope == azurerm_application_insights.backend.id &&
      azurerm_role_assignment.foundry_trace_publisher.principal_id == azurerm_cognitive_account_project.main.identity[0].principal_id &&
      azurerm_role_assignment.foundry_trace_publisher.role_definition_name == "Monitoring Metrics Publisher"
    )
    error_message = "The Foundry project must connect to Application Insights using its managed identity with trace ingestion permission."
  }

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
        "check_connectivity", "get_open_work_order", "get_caller_history", "set_issue",
        "record_safety", "report_hazard", "create_work_order"
      ])
    )
    error_message = "The policy agent must use the authenticated connection and the intended tool allowlist."
  }

  assert {
    condition = (
      azapi_data_plane_resource.policy_agent.parent_id == "example.services.ai.azure.com/api/projects/surecall-voice" &&
      azurerm_cognitive_deployment.backend.name == "policy-deployment" &&
      azurerm_cognitive_deployment.backend_gpt54.model[0].name == "gpt-5.4" &&
      azapi_data_plane_resource.policy_agent.body.definition.model == "surecall-backend-gpt54" &&
      azapi_data_plane_resource.policy_agent.body.definition.text.format.type == "text" &&
      azurerm_cognitive_deployment.gpt_live.sku[0].capacity == 6 &&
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

  assert {
    condition = (
      azapi_data_plane_resource.voice_agent.body.definition.greeting == yamldecode(file("${path.module}/../voice/azure.yaml")).services["surecall-voice"].greeting &&
      azapi_data_plane_resource.voice_agent.body.definition.greeting.type == "template" &&
      length(trimspace(azapi_data_plane_resource.voice_agent.body.definition.greeting.text)) > 0
    )
    error_message = "The voice agent must use the fixed greeting configured in voice/azure.yaml."
  }
}

run "gateway_mcp_identity" {
  command = plan

  variables {
    enable_gateway                     = true
    enable_gateway_webhook_identity    = true
    gateway_image_digest               = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    gateway_target_raw_id              = "28:orgid:example"
    gateway_eventgrid_client_id        = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    gateway_eventgrid_writer_object_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
  }

  override_resource {
    target          = random_uuid.mcp_role
    override_during = plan
    values          = { result = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" }
  }

  assert {
    condition = (
      azuread_application.gateway_webhook[0].sign_in_audience == "AzureADMyOrg" &&
      azuread_application.gateway_webhook[0].api[0].requested_access_token_version == 2 &&
      one(azuread_application.gateway_webhook[0].app_role).value == "AzureEventGridSecureWebhookSubscriber" &&
      toset(one(azuread_application.gateway_webhook[0].app_role).allowed_member_types) == toset(["Application", "User"]) &&
      azuread_service_principal.gateway_webhook[0].app_role_assignment_required &&
      azuread_app_role_assignment.gateway_eventgrid[0].principal_object_id == "cccccccc-cccc-cccc-cccc-cccccccccccc" &&
      azuread_app_role_assignment.gateway_eventgrid[0].app_role_id == "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee" &&
      azuread_app_role_assignment.gateway_eventgrid[0].resource_object_id == "dddddddd-dddd-dddd-dddd-dddddddddddd" &&
      azuread_app_role_assignment.gateway_eventgrid_writer[0].principal_object_id == "ffffffff-ffff-ffff-ffff-ffffffffffff" &&
      azuread_app_role_assignment.gateway_eventgrid_writer[0].resource_object_id == "dddddddd-dddd-dddd-dddd-dddddddddddd" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["EVENTGRID_AUDIENCE"] == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    )
    error_message = "The gateway must accept v2 tokens only for the webhook app and authorize Event Grid and the explicit writer."
  }

  assert {
    condition = (
      azuread_app_role_assignment.gateway_mcp[0].app_role_id == random_uuid.mcp_role.result &&
      azuread_app_role_assignment.gateway_mcp[0].principal_object_id == "88888888-8888-8888-8888-888888888888" &&
      azuread_app_role_assignment.gateway_mcp[0].resource_object_id == azuread_service_principal.backend.object_id &&
      { for env in azurerm_container_app.backend.template[0].container[0].env : env.name => env.value }["GATEWAY_MCP_PRINCIPAL_ID"] == "88888888-8888-8888-8888-888888888888" &&
      { for env in azurerm_container_app.backend.template[0].container[0].env : env.name => env.value }["GATEWAY_MCP_CLIENT_ID"] == "99999999-9999-9999-9999-999999999999"
    )
    error_message = "The gateway's distinct principal and client must be assigned MCP access and pinned in the backend."
  }

  assert {
    condition = (
      azapi_data_plane_resource.gateway_voice_agent[0].body.definition.delegation.type == "client" &&
      azapi_data_plane_resource.gateway_voice_agent[0].body.definition.store == false &&
      length(azurerm_eventgrid_system_topic_event_subscription.gateway) == 0 &&
      azapi_data_plane_resource.voice_agent.body.definition.delegation.type == "foundry_managed_agent" &&
      azurerm_role_assignment.gateway_foundry_consumer[0].scope == azurerm_cognitive_account_project.main.id &&
      azurerm_role_assignment.gateway_registry_pull[0].scope == azurerm_container_registry.backend.id &&
      azurerm_role_assignment.gateway_acs_operator[0].scope == azurerm_communication_service.main.id &&
      azurerm_role_assignment.gateway_acs_operator[0].role_definition_name == "Communication and Email Service Owner" &&
      azurerm_role_assignment.gateway_acs_operator[0].principal_id == azurerm_user_assigned_identity.gateway[0].principal_id &&
      azurerm_container_app.gateway[0].template[0].min_replicas == 1 &&
      azurerm_container_app.gateway[0].template[0].max_replicas == 1 &&
      azurerm_container_app.gateway[0].ingress[0].target_port == 8001 &&
      azurerm_container_app.gateway[0].template[0].container[0].image == "example.azurecr.io/surecall-gateway@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["FOUNDRY_VOICE_AGENT_VERSION"] == "3"
    )
    error_message = "The gateway must use its own pinned client agent, scoped identities, and one-replica container."
  }
}

run "webhook_identity_without_gateway" {
  command = plan

  variables {
    enable_gateway                     = false
    enable_gateway_webhook_identity    = true
    gateway_eventgrid_client_id        = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    gateway_eventgrid_writer_object_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
  }

  assert {
    condition = (
      length(azuread_application.gateway_webhook) == 1 &&
      length(azuread_app_role_assignment.gateway_eventgrid) == 1 &&
      length(azuread_app_role_assignment.gateway_eventgrid_writer) == 1 &&
      length(azurerm_container_app.gateway) == 0 &&
      length(azapi_data_plane_resource.gateway_voice_agent) == 0 &&
      length(azurerm_user_assigned_identity.gateway) == 0 &&
      length(azurerm_role_assignment.gateway_acs_operator) == 0
    )
    error_message = "Preparing the webhook identity must not deploy the gateway or client-delegation agent."
  }
}

run "webhook_identity_requires_eventgrid_client" {
  command = plan

  variables {
    enable_gateway                  = false
    enable_gateway_webhook_identity = true
    gateway_eventgrid_client_id     = null
  }

  expect_failures = [terraform_data.gateway_webhook_guard]
}

run "gateway_requires_configuration" {
  command = plan
  variables {
    gateway_image_digest = null
  }
  expect_failures = [terraform_data.gateway_guard]
}

run "gateway_requires_webhook_identity" {
  command = plan

  variables {
    enable_gateway                  = true
    enable_gateway_webhook_identity = false
    gateway_image_digest            = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    gateway_target_raw_id           = "28:orgid:example"
    gateway_eventgrid_client_id     = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
  }

  expect_failures = [terraform_data.gateway_guard]
}

run "gateway_without_subscription_writer" {
  command = plan
  variables {
    enable_gateway                     = true
    enable_gateway_webhook_identity    = true
    gateway_image_digest               = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    gateway_target_raw_id              = "28:orgid:example"
    gateway_eventgrid_client_id        = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    gateway_eventgrid_writer_object_id = null
  }

  assert {
    condition = (
      length(azuread_app_role_assignment.gateway_eventgrid_writer) == 0 &&
      output.gateway_webhook.subscription_writer_granted == false
    )
    error_message = "The subscription writer must not receive access unless explicitly selected."
  }
}

run "gateway_rejects_invalid_writer" {
  command = plan
  variables {
    gateway_eventgrid_writer_object_id = "not-an-object-id"
  }
  expect_failures = [var.gateway_eventgrid_writer_object_id]
}

run "select_existing_backend" {
  command = plan

  variables {
    backend_active_model = "existing"
  }

  assert {
    condition     = azapi_data_plane_resource.policy_agent.body.definition.model == "policy-deployment"
    error_message = "Selecting the existing backend must direct the policy agent to that deployment."
  }
}

run "reject_unknown_backend" {
  command = plan

  variables {
    backend_active_model = "unknown"
  }

  expect_failures = [var.backend_active_model]
}

run "reject_duplicate_backend_names" {
  command = plan

  variables {
    backend_gpt54_deployment_name = "policy-deployment"
  }

  expect_failures = [azurerm_cognitive_deployment.backend_gpt54]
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
      azurerm_container_app.backend.template[0].container[0].image == "example.azurecr.io/surecall-gptlive@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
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
