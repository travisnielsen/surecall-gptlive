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
