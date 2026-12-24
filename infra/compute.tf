resource "azurerm_container_app_environment" "backend" {
  name                       = "${local.prefix}-env"
  resource_group_name        = azurerm_resource_group.main.name
  location                   = azurerm_resource_group.main.location
  logs_destination           = "log-analytics"
  log_analytics_workspace_id = azurerm_log_analytics_workspace.backend.id
  infrastructure_subnet_id   = azurerm_subnet.container_apps.id
  tags                       = local.tags

  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }
}

resource "azurerm_container_app" "backend" {
  name                         = "${local.prefix}-backend"
  container_app_environment_id = azurerm_container_app_environment.backend.id
  resource_group_name          = azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.backend.id]
  }

  registry {
    server   = azurerm_container_registry.backend.login_server
    identity = azurerm_user_assigned_identity.backend.id
  }

  secret {
    name  = "appinsights"
    value = azurerm_application_insights.backend.connection_string
  }

  template {
    min_replicas = 1
    max_replicas = 1
    container {
      name   = "backend"
      image  = "${azurerm_container_registry.backend.login_server}/surecall-gptlive@${var.backend_image_digest == null ? "" : var.backend_image_digest}"
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "TABLES_ENDPOINT"
        value = azurerm_storage_account.backend.primary_table_endpoint
      }
      env {
        name  = "TABLES_NAME"
        value = azapi_resource.backend_table.name
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.backend.client_id
      }
      env {
        name        = "APPLICATIONINSIGHTS_CONNECTION_STRING"
        secret_name = "appinsights"
      }
      env {
        name  = "AUTH_MODE"
        value = "entra"
      }
      env {
        name  = "LOG_LEVEL"
        value = var.backend_log_level
      }
      env {
        name  = "ENTRA_TENANT_ID"
        value = data.azuread_client_config.backend.tenant_id
      }
      env {
        name  = "ENTRA_API_CLIENT_ID"
        value = azuread_application.backend.client_id
      }
      env {
        name  = "OPERATOR_SPA_CLIENT_ID"
        value = azuread_application_registration.operator_browser.client_id
      }
      env {
        name  = "FOUNDRY_MCP_PRINCIPAL_ID"
        value = azurerm_cognitive_account_project.main.identity[0].principal_id
      }
      env {
        name  = "FOUNDRY_MCP_CLIENT_ID"
        value = data.azuread_service_principal.foundry_project.client_id
      }
      dynamic "env" {
        for_each = var.enable_gateway ? {
          GATEWAY_MCP_PRINCIPAL_ID = azurerm_user_assigned_identity.gateway[0].principal_id
          GATEWAY_MCP_CLIENT_ID    = azurerm_user_assigned_identity.gateway[0].client_id
        } : {}
        content {
          name  = env.key
          value = env.value
        }
      }
      liveness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/health"
      }
      readiness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/ready"
      }
    }
  }

  ingress {
    external_enabled           = true
    allow_insecure_connections = false
    target_port                = 8000
    transport                  = "http"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  depends_on = [
    azurerm_role_assignment.table_data,
    azurerm_role_assignment.table_create,
    azurerm_role_assignment.registry_pull,
    azurerm_private_endpoint.table,
    azurerm_private_dns_zone_virtual_network_link.table,
    azurerm_subnet_nat_gateway_association.container_apps,
    azurerm_subnet_network_security_group_association.container_apps,
    azurerm_subnet_network_security_group_association.private_endpoints,
  ]

  lifecycle {
    precondition {
      condition     = var.backend_image_digest != null
      error_message = "Build the backend image and supply backend_image_digest before deploying the Container App."
    }
  }
}
