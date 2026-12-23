resource "azurerm_storage_account" "backend" {
  name                            = substr("${local.compact}data", 0, 24)
  resource_group_name             = azurerm_resource_group.main.name
  location                        = azurerm_resource_group.main.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  account_kind                    = "StorageV2"
  https_traffic_only_enabled      = true
  min_tls_version                 = "TLS1_2"
  public_network_access           = "Disabled"
  allow_nested_items_to_be_public = false
  shared_access_key_enabled       = false
  tags                            = local.tags
}

resource "azapi_resource" "backend_table" {
  type      = "Microsoft.Storage/storageAccounts/tableServices/tables@2025-06-01"
  name      = "SurecallDemo"
  parent_id = "${azurerm_storage_account.backend.id}/tableServices/default"
  body      = { properties = {} }
}
