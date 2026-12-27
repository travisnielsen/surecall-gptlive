locals {
  gateway_name = "${local.prefix}-gateway"
}

resource "azurerm_eventgrid_system_topic" "acs" {
  count = var.enable_acs_eventgrid_topic ? 1 : 0

  name                = substr("${local.compact}acsevents", 0, 50)
  location            = "global"
  resource_group_name = azurerm_resource_group.main.name
  source_resource_id  = azurerm_communication_service.main.id
  topic_type          = "Microsoft.Communication.CommunicationServices"
  tags                = local.tags
}

output "acs_eventgrid_system_topic_id" {
  description = "ACS Event Grid system topic ID; null when disabled."
  value       = var.enable_acs_eventgrid_topic ? azurerm_eventgrid_system_topic.acs[0].id : null
}

resource "terraform_data" "gateway_webhook_guard" {
  count = var.enable_gateway_webhook_identity ? 1 : 0

  lifecycle {
    precondition {
      condition     = var.gateway_eventgrid_client_id != null
      error_message = "Configure the verified Event Grid application client ID before enabling the webhook identity."
    }
  }
}

resource "terraform_data" "gateway_guard" {
  count = var.enable_gateway ? 1 : 0

  lifecycle {
    precondition {
      condition     = var.enable_gateway_webhook_identity
      error_message = "Enable the gateway webhook identity before enabling the gateway."
    }
    precondition {
      condition     = var.gateway_image_digest != null
      error_message = "Build the gateway image and supply gateway_image_digest before enabling the gateway."
    }
    precondition {
      condition     = try(length(trimspace(var.gateway_target_raw_id)) > 0, false)
      error_message = "gateway_target_raw_id must identify the expected ACS target."
    }
    precondition {
      condition = try(
        can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", var.gateway_eventgrid_client_id)) &&
        lower(var.gateway_eventgrid_client_id) != "00000000-0000-0000-0000-000000000000",
        false
      )
      error_message = "Configure the verified, nonzero Event Grid application client ID."
    }
  }
}

resource "terraform_data" "gateway_workflow_guard" {
  count = var.enable_gateway_workflow ? 1 : 0

  lifecycle {
    precondition {
      condition     = local.semantic_agent_enabled
      error_message = "Enable the gateway and configure its semantic model before enabling the workflow."
    }
    precondition {
      condition     = var.gateway_workflow_validation_acknowledged
      error_message = "Separately validate the exact deployed workflow contracts before enabling the workflow."
    }
    precondition {
      condition     = var.gateway_transfer_number != null
      error_message = "Configure an explicit E.164 transfer destination before enabling the workflow."
    }
  }
}

resource "terraform_data" "gateway_subscription_guard" {
  count = var.enable_gateway_event_subscription ? 1 : 0

  lifecycle {
    precondition {
      condition     = var.enable_acs_eventgrid_topic
      error_message = "Enable the ACS system topic before enabling the gateway event subscription."
    }
    precondition {
      condition     = var.enable_gateway && var.enable_gateway_webhook_identity
      error_message = "Enable the gateway and webhook identity before enabling the gateway event subscription."
    }
    precondition {
      condition     = var.gateway_eventgrid_writer_object_id != null
      error_message = "Configure the subscription writer object ID before enabling the gateway event subscription."
    }
  }
}

resource "azurerm_role_assignment" "gateway_registry_pull" {
  count = var.enable_gateway ? 1 : 0

  scope                = azurerm_container_registry.backend.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.gateway[0].principal_id
}

resource "azurerm_role_assignment" "gateway_foundry_consumer" {
  count = var.enable_gateway ? 1 : 0

  scope              = azurerm_cognitive_account_project.main.id
  role_definition_id = "/subscriptions/${var.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/eed3b665-ab3a-47b6-8f48-c9382fb1dad6"
  principal_id       = azurerm_user_assigned_identity.gateway[0].principal_id
}

resource "azurerm_role_assignment" "gateway_acs_operator" {
  count = var.enable_gateway ? 1 : 0

  scope                = azurerm_communication_service.main.id
  role_definition_name = "Communication and Email Service Owner"
  principal_id         = azurerm_user_assigned_identity.gateway[0].principal_id
}

resource "azapi_data_plane_resource" "gateway_voice_agent" {
  count = var.enable_gateway ? 1 : 0

  type      = "Microsoft.Foundry/agents@v1"
  name      = local.gateway_voice_config.name
  parent_id = trimprefix(local.foundry_project_endpoint, "https://")

  create_headers = local.voice_preview_headers
  read_headers   = local.voice_preview_headers
  update_headers = local.voice_preview_headers
  delete_headers = local.voice_preview_headers

  body = {
    name = local.gateway_voice_config.name
    definition = {
      kind              = local.gateway_voice_config.kind
      sub_protocol      = local.gateway_voice_config.sub_protocol
      model_type        = local.gateway_voice_config.model_type
      model             = azurerm_cognitive_deployment.gpt_live.name
      instructions      = local.gateway_voice_config.instructions
      greeting          = local.gateway_voice_config.greeting
      structured_inputs = local.gateway_voice_config.structured_inputs
      store             = local.gateway_voice_config.store
      delegation        = local.gateway_voice_config.delegation
    }
  }

  response_export_values = ["versions.latest.version"]
  depends_on             = [terraform_data.gateway_guard]
}

resource "azapi_data_plane_resource" "gateway_workflow_voice_agent" {
  count = var.enable_gateway ? 1 : 0

  type      = "Microsoft.Foundry/agents@v1"
  name      = local.workflow_voice_config.name
  parent_id = trimprefix(local.foundry_project_endpoint, "https://")

  create_headers = local.voice_preview_headers
  read_headers   = local.voice_preview_headers
  update_headers = local.voice_preview_headers
  delete_headers = local.voice_preview_headers

  body = {
    name = local.workflow_voice_config.name
    definition = {
      kind              = local.workflow_voice_config.kind
      sub_protocol      = local.workflow_voice_config.sub_protocol
      model_type        = local.workflow_voice_config.model_type
      model             = azurerm_cognitive_deployment.gpt_live.name
      instructions      = local.workflow_voice_config.instructions
      greeting          = local.workflow_voice_config.greeting
      structured_inputs = local.workflow_voice_config.structured_inputs
      store             = local.workflow_voice_config.store
      delegation        = local.workflow_voice_config.delegation
    }
  }

  response_export_values = ["versions.latest.version"]
}

data "azapi_resource" "gateway_acs" {
  count = var.enable_gateway ? 1 : 0

  type                   = "Microsoft.Communication/communicationServices@2023-03-31"
  resource_id            = azurerm_communication_service.main.id
  response_export_values = ["properties.immutableResourceId"]
}

resource "azurerm_container_app" "gateway" {
  count = var.enable_gateway ? 1 : 0

  name                         = local.gateway_name
  container_app_environment_id = azurerm_container_app_environment.backend.id
  resource_group_name          = azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.gateway[0].id]
  }

  registry {
    server   = azurerm_container_registry.backend.login_server
    identity = azurerm_user_assigned_identity.gateway[0].id
  }

  dynamic "secret" {
    for_each = local.semantic_agent_enabled ? [1] : []
    content {
      name  = "appinsights"
      value = azurerm_application_insights.backend.connection_string
    }
  }

  template {
    min_replicas = 1
    max_replicas = 1
    container {
      name   = "gateway"
      image  = "${azurerm_container_registry.backend.login_server}/surecall-gateway@${var.gateway_image_digest == null ? "" : var.gateway_image_digest}"
      cpu    = 0.5
      memory = "1Gi"

      dynamic "env" {
        for_each = merge({
          GATEWAY_PUBLIC_URL          = "https://${local.gateway_name}.${azurerm_container_app_environment.backend.default_domain}"
          GATEWAY_MAX_CALLS           = "1"
          GATEWAY_LOG_LEVEL           = var.gateway_log_level
          ACS_RESOURCE_ID             = azurerm_communication_service.main.id
          ACS_AUTH_AUDIENCE           = data.azapi_resource.gateway_acs[0].output.properties.immutableResourceId
          ACS_TARGET_RAW_ID           = var.gateway_target_raw_id
          ACS_ENDPOINT                = "https://${azurerm_communication_service.main.hostname}"
          EVENTGRID_TENANT_ID         = data.azuread_client_config.backend.tenant_id
          EVENTGRID_AUDIENCE          = try(azuread_application.gateway_webhook[0].client_id, null)
          EVENTGRID_CLIENT_ID         = var.gateway_eventgrid_client_id
          AZURE_CLIENT_ID             = azurerm_user_assigned_identity.gateway[0].client_id
          ENTRA_API_CLIENT_ID         = azuread_application.backend.client_id
          MCP_ENDPOINT                = local.azure_mcp_endpoint
          FOUNDRY_PROJECT_ENDPOINT    = local.foundry_project_endpoint
          FOUNDRY_VOICE_AGENT_NAME    = azapi_data_plane_resource.gateway_voice_agent[0].name
          FOUNDRY_VOICE_AGENT_VERSION = tostring(azapi_data_plane_resource.gateway_voice_agent[0].output.versions.latest.version)
          }, local.semantic_agent_enabled ? {
          FOUNDRY_POLICY_AGENT_NAME    = azapi_data_plane_resource.gateway_semantic_agent[0].name
          FOUNDRY_POLICY_AGENT_VERSION = tostring(azapi_data_plane_resource.gateway_semantic_agent[0].output.versions.latest.version)
          FOUNDRY_POLICY_MODEL         = azurerm_cognitive_deployment.semantic[0].name
          } : {}, local.semantic_agent_enabled ? {
          FOUNDRY_ORDER_MATCHER_NAME    = azapi_data_plane_resource.gateway_order_matcher[0].name
          FOUNDRY_ORDER_MATCHER_VERSION = tostring(azapi_data_plane_resource.gateway_order_matcher[0].output.versions.latest.version)
          } : {}, local.workflow_enabled ? {
          GATEWAY_ENABLE_WORKFLOW                  = "true"
          GATEWAY_WORKFLOW_VALIDATION_ACKNOWLEDGED = "true"
          GATEWAY_TRANSFER_NUMBER                  = var.gateway_transfer_number
          GATEWAY_WORKFLOW_VOICE_AGENT_NAME        = azapi_data_plane_resource.gateway_workflow_voice_agent[0].name
          GATEWAY_WORKFLOW_VOICE_AGENT_VERSION     = tostring(azapi_data_plane_resource.gateway_workflow_voice_agent[0].output.versions.latest.version)
        } : {})
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = local.semantic_agent_enabled ? [1] : []
        content {
          name        = "APPLICATIONINSIGHTS_CONNECTION_STRING"
          secret_name = "appinsights"
        }
      }

      liveness_probe {
        transport = "HTTP"
        port      = 8001
        path      = "/health"
      }
      readiness_probe {
        transport = "HTTP"
        port      = 8001
        path      = "/health"
      }
    }
  }

  ingress {
    external_enabled           = true
    allow_insecure_connections = false
    target_port                = 8001
    transport                  = "http"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  depends_on = [
    terraform_data.gateway_guard,
    terraform_data.gateway_workflow_guard,
    azuread_app_role_assignment.gateway_mcp,
    azuread_app_role_assignment.gateway_eventgrid,
    azurerm_role_assignment.gateway_registry_pull,
    azurerm_role_assignment.gateway_foundry_consumer,
    azurerm_role_assignment.gateway_acs_operator,
    azurerm_subnet_nat_gateway_association.container_apps,
    azurerm_subnet_network_security_group_association.container_apps,
  ]

  lifecycle {
    precondition {
      condition     = can(regex("^[1-9][0-9]*$", tostring(azapi_data_plane_resource.gateway_voice_agent[0].output.versions.latest.version)))
      error_message = "Foundry must return a positive client-delegation agent version before starting the gateway."
    }
  }
}

resource "azurerm_eventgrid_system_topic_event_subscription" "gateway" {
  count = (
    var.enable_gateway_event_subscription &&
    var.enable_acs_eventgrid_topic &&
    var.enable_gateway &&
    var.enable_gateway_webhook_identity &&
    var.gateway_eventgrid_writer_object_id != null
  ) ? 1 : 0

  name                  = "gateway-incoming-call"
  resource_group_name   = azurerm_resource_group.main.name
  system_topic          = azurerm_eventgrid_system_topic.acs[0].name
  event_delivery_schema = "EventGridSchema"
  included_event_types  = ["Microsoft.Communication.IncomingCall"]

  webhook_endpoint {
    url                               = "${var.gateway_webhook_origin == null ? "https://${azurerm_container_app.gateway[0].ingress[0].fqdn}" : trimsuffix(var.gateway_webhook_origin, "/")}/events"
    active_directory_tenant_id        = data.azuread_client_config.backend.tenant_id
    active_directory_app_id_or_uri    = azuread_application.gateway_webhook[0].client_id
    max_events_per_batch              = 1
    preferred_batch_size_in_kilobytes = 64
  }

  advanced_filter {
    string_in {
      key    = "data.to.rawId"
      values = [var.gateway_target_raw_id]
    }
  }

  retry_policy {
    max_delivery_attempts = 2
    event_time_to_live    = 1
  }

  depends_on = [
    terraform_data.gateway_subscription_guard,
    azuread_app_role_assignment.gateway_eventgrid,
    azuread_app_role_assignment.gateway_eventgrid_writer,
  ]
}

output "gateway" {
  description = "Gateway endpoint and identity for separately approved configuration; null when disabled."
  value = var.enable_gateway ? {
    endpoint     = "https://${azurerm_container_app.gateway[0].ingress[0].fqdn}"
    principal_id = azurerm_user_assigned_identity.gateway[0].principal_id
    client_id    = azurerm_user_assigned_identity.gateway[0].client_id
    agent_name   = azapi_data_plane_resource.gateway_voice_agent[0].name
    agent_version = tostring(
      azapi_data_plane_resource.gateway_voice_agent[0].output.versions.latest.version
    )
  } : null
}

output "gateway_workflow_agents" {
  description = "Deployed workflow agent names and versions; null when the gateway is disabled."
  value = local.semantic_agent_enabled ? {
    semantic = {
      name    = azapi_data_plane_resource.gateway_semantic_agent[0].name
      version = tostring(azapi_data_plane_resource.gateway_semantic_agent[0].output.versions.latest.version)
    }
    order_matcher = {
      name    = azapi_data_plane_resource.gateway_order_matcher[0].name
      version = tostring(azapi_data_plane_resource.gateway_order_matcher[0].output.versions.latest.version)
    }
    voice = {
      name    = azapi_data_plane_resource.gateway_workflow_voice_agent[0].name
      version = tostring(azapi_data_plane_resource.gateway_workflow_voice_agent[0].output.versions.latest.version)
    }
  } : null
}

output "gateway_webhook" {
  description = "Nonsecret webhook identity details for a separately approved Event Grid subscription."
  value = var.enable_gateway_webhook_identity ? {
    tenant_id                   = data.azuread_client_config.backend.tenant_id
    application_client_id       = azuread_application.gateway_webhook[0].client_id
    application_id_uri          = azuread_application_identifier_uri.gateway_webhook[0].identifier_uri
    eventgrid_client_id         = var.gateway_eventgrid_client_id
    subscription_writer_granted = var.gateway_eventgrid_writer_object_id != null
  } : null
}
