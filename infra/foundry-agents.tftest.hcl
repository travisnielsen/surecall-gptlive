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
  subscription_id                   = "33333333-3333-3333-3333-333333333333"
  resource_group_name               = "example-rg"
  location                          = "eastus2"
  acs_data_location                 = "United States"
  public_network_access_enabled     = true
  gpt_live_deployment_name          = "live-deployment"
  gpt_live_model_version            = "example"
  gpt_live_model_sku                = "Standard"
  semantic_model_name               = "synthetic-model"
  semantic_model_version            = "synthetic-version"
  semantic_model_sku                = "GlobalStandard"
  semantic_model_capacity           = 1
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

run "gateway_deploys_all_agents_without_enabling_workflow" {
  command = plan

  assert {
    condition = (
      length(azurerm_cognitive_deployment.semantic) == 1 &&
      length(azapi_data_plane_resource.gateway_semantic_agent) == 1 &&
      length(azapi_data_plane_resource.gateway_order_matcher) == 1 &&
      length(azapi_data_plane_resource.gateway_workflow_voice_agent) == 1 &&
      contains(
        [for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name],
        "FOUNDRY_POLICY_AGENT_NAME"
      ) &&
      contains(
        [for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name],
        "FOUNDRY_ORDER_MATCHER_NAME"
      ) &&
      contains(
        [for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name],
        "APPLICATIONINSIGHTS_CONNECTION_STRING"
      ) &&
      !contains(
        [for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name],
        "GATEWAY_ENABLE_WORKFLOW"
      )
    )
    error_message = "The gateway must deploy all agents and their shared model without activating the workflow."
  }
}

run "workflow_requires_all_gates" {
  command = plan

  variables {
    enable_gateway_workflow = true
  }

  expect_failures = [terraform_data.gateway_workflow_guard]
}

run "workflow_voice_can_be_prepared_without_activation" {
  command = plan

  assert {
    condition = (
      length(azapi_data_plane_resource.gateway_workflow_voice_agent) == 1 &&
      azapi_data_plane_resource.gateway_workflow_voice_agent[0].body.definition.greeting ==
      azapi_data_plane_resource.gateway_voice_agent[0].body.definition.greeting &&
      azapi_data_plane_resource.gateway_workflow_voice_agent[0].body.definition.structured_inputs ==
      azapi_data_plane_resource.gateway_voice_agent[0].body.definition.structured_inputs &&
      !contains(
        [for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name],
        "GATEWAY_ENABLE_WORKFLOW"
      )
    )
    error_message = "Preparing the separate voice agent must preserve the greeting and not activate the workflow."
  }
}

run "workflow_passes_pinned_agent_and_destination" {
  command = plan

  variables {
    enable_gateway_workflow = true
    gateway_transfer_number = "+12045550100"
    semantic_model_name     = "synthetic-model"
    semantic_model_version  = "synthetic-version"
    semantic_model_sku      = "GlobalStandard"
    semantic_model_capacity = 1
  }

  override_resource {
    target          = azapi_data_plane_resource.gateway_semantic_agent[0]
    override_during = plan
    values          = { output = { versions = { latest = { version = "2" } } } }
  }

  override_resource {
    target          = azapi_data_plane_resource.gateway_order_matcher[0]
    override_during = plan
    values          = { output = { versions = { latest = { version = "3" } } } }
  }

  override_resource {
    target          = azapi_data_plane_resource.gateway_workflow_voice_agent[0]
    override_during = plan
    values          = { output = { versions = { latest = { version = "4" } } } }
  }

  assert {
    condition = (
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["GATEWAY_ENABLE_WORKFLOW"] == "true" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["GATEWAY_WORKFLOW_VOICE_AGENT_VERSION"] == "4" &&
      output.gateway_workflow_agents.semantic.version == "2" &&
      output.gateway_workflow_agents.order_matcher.version == "3" &&
      output.gateway_workflow_agents.voice.version == "4" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["GATEWAY_TRANSFER_NUMBER"] == "+12045550100"
    )
    error_message = "The explicitly enabled workflow must receive its pinned voice agent and transfer destination."
  }
}

run "order_matcher_is_pinned_and_reuses_semantic_model" {
  command = plan

  override_resource {
    target          = azapi_data_plane_resource.gateway_semantic_agent[0]
    override_during = plan
    values          = { output = { versions = { latest = { version = "2" } } } }
  }

  override_resource {
    target          = azapi_data_plane_resource.gateway_order_matcher[0]
    override_during = plan
    values          = { output = { versions = { latest = { version = "3" } } } }
  }

  assert {
    condition = (
      azapi_data_plane_resource.gateway_order_matcher[0].body.definition.model == azurerm_cognitive_deployment.semantic[0].name &&
      azapi_data_plane_resource.gateway_order_matcher[0].body.definition.text.format.strict &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["FOUNDRY_ORDER_MATCHER_VERSION"] == "3"
    )
    error_message = "The matcher must reuse the semantic model and pass its pinned version."
  }
}

run "semantic_agent_requires_model_configuration" {
  command = plan

  variables {
    semantic_model_name = null
  }

  expect_failures = [terraform_data.semantic_agent_guard]
}

run "gateway_agents_are_absent_when_gateway_disabled" {
  command = plan

  variables {
    enable_gateway = false
  }

  assert {
    condition = (
      length(azurerm_cognitive_deployment.semantic) == 0 &&
      length(azapi_data_plane_resource.gateway_semantic_agent) == 0 &&
      length(azapi_data_plane_resource.gateway_order_matcher) == 0 &&
      length(azapi_data_plane_resource.gateway_workflow_voice_agent) == 0
    )
    error_message = "The gateway agents and shared model must not be deployed without the gateway."
  }
}

run "semantic_agent_uses_configured_model_and_version" {
  command = plan

  override_resource {
    target          = azapi_data_plane_resource.gateway_semantic_agent[0]
    override_during = plan
    values          = { output = { versions = { latest = { version = "2" } } } }
  }

  assert {
    condition = (
      azurerm_cognitive_deployment.semantic[0].model[0].name == "synthetic-model" &&
      azurerm_cognitive_deployment.semantic[0].model[0].version == "synthetic-version" &&
      azapi_data_plane_resource.gateway_semantic_agent[0].body.definition.kind == "prompt" &&
      azapi_data_plane_resource.gateway_semantic_agent[0].body.definition.model == azurerm_cognitive_deployment.semantic[0].name &&
      azapi_data_plane_resource.gateway_semantic_agent[0].body.definition.text.format.type == "json_schema" &&
      azapi_data_plane_resource.gateway_semantic_agent[0].body.definition.text.format.strict &&
      azapi_data_plane_resource.gateway_semantic_agent[0].body.definition.reasoning.effort == "low" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["FOUNDRY_POLICY_REASONING_EFFORT"] == "low" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["FOUNDRY_POLICY_AGENT_VERSION"] == "2" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.secret_name }["APPLICATIONINSIGHTS_CONNECTION_STRING"] == "appinsights"
    )
    error_message = "The semantic agent must use the explicitly configured model and pass its pinned version to the gateway."
  }
}

run "semantic_reasoning_effort_is_configurable" {
  command = plan

  variables {
    semantic_reasoning_effort = "high"
  }

  assert {
    condition = (
      azapi_data_plane_resource.gateway_semantic_agent[0].body.definition.reasoning.effort == "high" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["FOUNDRY_POLICY_REASONING_EFFORT"] == "high"
    )
    error_message = "The observer agent and gateway must receive the same configured reasoning effort."
  }
}

run "semantic_reasoning_effort_rejects_invalid_values" {
  command = plan

  variables {
    semantic_reasoning_effort = "fast"
  }

  expect_failures = [var.semantic_reasoning_effort]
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
      output.backend_mcp_endpoint == "https://backend.example.azurecontainerapps.io/mcp"
    )
    error_message = "The gateway must use the Container App MCP endpoint."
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
    gateway_log_level                  = "DEBUG"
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
      azapi_data_plane_resource.gateway_voice_agent[0].name == "surecall-voice-assistant" &&
      azapi_data_plane_resource.gateway_voice_agent[0].body.definition.delegation.type == "client" &&
      azapi_data_plane_resource.gateway_voice_agent[0].body.definition.store == false &&
      azapi_data_plane_resource.gateway_voice_agent[0].body.definition.greeting == local.gateway_voice_config.greeting &&
      azapi_data_plane_resource.gateway_voice_agent[0].body.definition.structured_inputs == local.gateway_voice_config.structured_inputs &&
      length(azurerm_eventgrid_system_topic_event_subscription.gateway) == 0 &&
      azurerm_role_assignment.gateway_foundry_consumer[0].scope == azurerm_cognitive_account_project.main.id &&
      azurerm_role_assignment.gateway_registry_pull[0].scope == azurerm_container_registry.backend.id &&
      azurerm_role_assignment.gateway_acs_operator[0].scope == azurerm_communication_service.main.id &&
      azurerm_role_assignment.gateway_acs_operator[0].role_definition_name == "Communication and Email Service Owner" &&
      azurerm_role_assignment.gateway_acs_operator[0].principal_id == azurerm_user_assigned_identity.gateway[0].principal_id &&
      azurerm_container_app.gateway[0].template[0].min_replicas == 1 &&
      azurerm_container_app.gateway[0].template[0].max_replicas == 1 &&
      azurerm_container_app.gateway[0].ingress[0].target_port == 8001 &&
      azurerm_container_app.gateway[0].template[0].container[0].image == "example.azurecr.io/surecall-gateway@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["GATEWAY_LOG_LEVEL"] == "DEBUG" &&
      { for env in azurerm_container_app.gateway[0].template[0].container[0].env : env.name => env.value }["FOUNDRY_VOICE_AGENT_VERSION"] == "3"
    )
    error_message = "The gateway must use its own pinned client agent, scoped identities, and one-replica container."
  }
}

run "gateway_rejects_invalid_log_level" {
  command = plan

  variables {
    gateway_log_level = "verbose"
  }

  expect_failures = [var.gateway_log_level]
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
