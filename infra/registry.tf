resource "azurerm_container_registry" "backend" {
  name                          = "sc${substr(replace(lower(var.project_name), "/[^a-z0-9]/", ""), 0, 20)}${random_string.suffix.result}acr"
  resource_group_name           = azurerm_resource_group.main.name
  location                      = azurerm_resource_group.main.location
  sku                           = "Basic"
  admin_enabled                 = false
  public_network_access_enabled = true
  tags                          = local.tags
}
