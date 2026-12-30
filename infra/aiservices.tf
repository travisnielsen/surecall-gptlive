resource "azurerm_cognitive_account" "foundry" {
  name                          = substr("${local.compact}ai", 0, 24)
  location                      = azurerm_resource_group.main.location
  resource_group_name           = azurerm_resource_group.main.name
  kind                          = "AIServices"
  sku_name                      = "S0"
  custom_subdomain_name         = substr("${local.compact}ai", 0, 24)
  local_auth_enabled            = false
  project_management_enabled    = true
  public_network_access_enabled = var.public_network_access_enabled
  tags                          = local.tags

  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_cognitive_account_project" "main" {
  name                 = "surecall-voice"
  cognitive_account_id = azurerm_cognitive_account.foundry.id
  location             = azurerm_resource_group.main.location

  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_cognitive_deployment" "gpt_live" {
  name                 = var.gpt_live_deployment_name
  cognitive_account_id = azurerm_cognitive_account.foundry.id

  model {
    format  = "OpenAI"
    name    = var.gpt_live_model_name
    version = var.gpt_live_model_version
  }

  sku {
    name     = var.gpt_live_model_sku
    capacity = var.gpt_live_model_capacity
  }
}

resource "azurerm_cognitive_deployment" "call_observer" {
  count = local.call_observer_enabled ? 1 : 0

  name                 = var.call_observer_model_deployment_name
  cognitive_account_id = azurerm_cognitive_account.foundry.id

  model {
    format  = "OpenAI"
    name    = var.call_observer_model_name
    version = var.call_observer_model_version
  }

  sku {
    name     = var.call_observer_model_sku
    capacity = var.call_observer_model_capacity
  }

  depends_on = [terraform_data.call_observer_guard]
}

# Keeps the existing model deployment instead of deleting and recreating it.
moved {
  from = azurerm_cognitive_deployment.semantic
  to   = azurerm_cognitive_deployment.call_observer
}
