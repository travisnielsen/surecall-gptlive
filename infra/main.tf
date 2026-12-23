resource "random_string" "suffix" {
  length  = 5
  upper   = false
  special = false
}

locals {
  prefix  = lower("${var.project_name}-${var.environment}-${random_string.suffix.result}")
  compact = replace(local.prefix, "-", "")
  tags = {
    application = "surecall-gptlive"
    environment = var.environment
    managed_by  = "terraform"
  }
}

resource "azurerm_resource_group" "main" {
  name     = var.resource_group_name
  location = var.location
  tags     = local.tags
}

resource "azurerm_communication_service" "main" {
  name                = substr("${local.compact}acs", 0, 63)
  resource_group_name = azurerm_resource_group.main.name
  data_location       = var.acs_data_location
  tags                = local.tags
}

