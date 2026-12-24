resource "azurerm_log_analytics_workspace" "backend" {
  name                = substr("${local.prefix}-logs", 0, 63)
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  sku                 = "PerGB2018"
  retention_in_days   = 30
  tags                = local.tags
}

resource "azurerm_application_insights" "backend" {
  name                = substr("${local.prefix}-insights", 0, 255)
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  workspace_id        = azurerm_log_analytics_workspace.backend.id
  application_type    = "web"
  tags                = local.tags
}

resource "azurerm_role_assignment" "foundry_trace_publisher" {
  scope                = azurerm_application_insights.backend.id
  role_definition_name = "Monitoring Metrics Publisher"
  principal_id         = azurerm_cognitive_account_project.main.identity[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azapi_resource" "foundry_application_insights" {
  type                      = "Microsoft.CognitiveServices/accounts/projects/connections@2025-09-01"
  name                      = "surecall-application-insights"
  parent_id                 = azurerm_cognitive_account_project.main.id
  schema_validation_enabled = false

  body = {
    properties = {
      category      = "AppInsights"
      target        = azurerm_application_insights.backend.id
      authType      = "ProjectManagedIdentity"
      isSharedToAll = false
      metadata = {
        ApiType                             = "Azure"
        ResourceId                          = azurerm_application_insights.backend.id
        ApplicationInsightsConnectionString = azurerm_application_insights.backend.connection_string
      }
    }
  }

  depends_on = [azurerm_role_assignment.foundry_trace_publisher]
}
