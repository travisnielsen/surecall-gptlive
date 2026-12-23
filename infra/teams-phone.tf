variable "enable_teams_phone_identity" {
  description = "Create an isolated calling application and Azure Bot. Apply requires separate approval."
  type        = bool
  default     = false
}

variable "allow_unverified_cross_tenant_experiment" {
  description = "Allow the calling identity to use a separate Teams tenant. Apply requires separate approval."
  type        = bool
  default     = false
}

variable "teams_phone_azure_tenant_id" {
  description = "Tenant containing the Azure resources and calling application; defaults to the Azure provider tenant."
  type        = string
  default     = null
}

variable "teams_phone_teams_tenant_id" {
  description = "Tenant containing the Teams resource account; defaults to the Azure tenant."
  type        = string
  default     = null
}

variable "teams_phone_application_name" {
  description = "Unique display name for a new calling application; defaults to a generated name."
  type        = string
  default     = null
}

variable "teams_phone_bot_name" {
  description = "Globally unique Azure Bot name; defaults to a generated name."
  type        = string
  default     = null
}

data "azurerm_client_config" "teams_phone" {
  count = var.enable_teams_phone_identity ? 1 : 0
}

data "azuread_client_config" "teams_phone" {
  count = var.enable_teams_phone_identity ? 1 : 0
}

locals {
  teams_phone_azure_tenant_id = var.enable_teams_phone_identity ? (
    var.teams_phone_azure_tenant_id != null ? var.teams_phone_azure_tenant_id : data.azurerm_client_config.teams_phone[0].tenant_id
  ) : null
  teams_phone_teams_tenant_id = var.enable_teams_phone_identity ? (
    var.teams_phone_teams_tenant_id != null ? var.teams_phone_teams_tenant_id : local.teams_phone_azure_tenant_id
  ) : null
  teams_phone_application_name = var.teams_phone_application_name != null ? var.teams_phone_application_name : "${local.prefix}-tpe"
  teams_phone_bot_name         = var.teams_phone_bot_name != null ? var.teams_phone_bot_name : "${local.prefix}-tpe"
}

resource "terraform_data" "teams_phone_guard" {
  count = var.enable_teams_phone_identity ? 1 : 0

  lifecycle {
    precondition {
      condition = try(
        can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", local.teams_phone_azure_tenant_id)) &&
        can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", local.teams_phone_teams_tenant_id)) &&
        lower(local.teams_phone_azure_tenant_id) != "00000000-0000-0000-0000-000000000000" &&
        lower(local.teams_phone_teams_tenant_id) != "00000000-0000-0000-0000-000000000000" &&
        (lower(local.teams_phone_azure_tenant_id) == lower(local.teams_phone_teams_tenant_id) || var.allow_unverified_cross_tenant_experiment) &&
        lower(local.teams_phone_azure_tenant_id) == lower(data.azurerm_client_config.teams_phone[0].tenant_id) &&
        lower(local.teams_phone_azure_tenant_id) == lower(data.azuread_client_config.teams_phone[0].tenant_id),
        false
      )
      error_message = "Use valid tenant IDs and matching Azure provider tenants; cross-tenant setup requires allow_unverified_cross_tenant_experiment."
    }

    precondition {
      condition     = try(trimspace(local.teams_phone_application_name) != "" && trimspace(local.teams_phone_bot_name) != "", false)
      error_message = "Specify a new, unique calling application name and Azure Bot name."
    }

    precondition {
      condition     = var.public_network_access_enabled
      error_message = "Teams Phone extensibility is not supported when Foundry public network access is disabled."
    }
  }
}

resource "azuread_application" "teams_phone" {
  count = var.enable_teams_phone_identity ? 1 : 0

  display_name = local.teams_phone_application_name
  sign_in_audience = (
    lower(local.teams_phone_azure_tenant_id) == lower(local.teams_phone_teams_tenant_id)
    ? "AzureADMyOrg" : "AzureADMultipleOrgs"
  )
  prevent_duplicate_names = true
  depends_on              = [terraform_data.teams_phone_guard]
}

resource "azuread_service_principal" "teams_phone" {
  count = var.enable_teams_phone_identity ? 1 : 0

  client_id = azuread_application.teams_phone[0].client_id
}

resource "azurerm_bot_service_azure_bot" "teams_phone" {
  count = var.enable_teams_phone_identity ? 1 : 0

  name                    = local.teams_phone_bot_name
  resource_group_name     = azurerm_resource_group.main.name
  location                = "global"
  sku                     = "S1"
  microsoft_app_id        = azuread_application.teams_phone[0].client_id
  microsoft_app_type      = "SingleTenant"
  microsoft_app_tenant_id = local.teams_phone_azure_tenant_id
  endpoint                = "https://eventgrid.azure.net"
  tags                    = local.tags

  depends_on = [azuread_service_principal.teams_phone]
}

resource "azurerm_bot_channel_ms_teams" "teams_phone" {
  count = var.enable_teams_phone_identity ? 1 : 0

  bot_name            = azurerm_bot_service_azure_bot.teams_phone[0].name
  resource_group_name = azurerm_resource_group.main.name
  location            = "global"
  calling_enabled     = true
  calling_web_hook    = "https://eventgrid.azure.net/"
}

output "teams_phone_identity" {
  description = "Nonsecret identifiers for the optional calling application and Azure Bot; null when disabled."
  value = var.enable_teams_phone_identity ? {
    azure_tenant_id             = local.teams_phone_azure_tenant_id
    teams_tenant_id             = local.teams_phone_teams_tenant_id
    subscription_id             = var.subscription_id
    acs_resource_id             = azurerm_communication_service.main.id
    application_client_id       = azuread_application.teams_phone[0].client_id
    application_object_id       = azuread_application.teams_phone[0].object_id
    service_principal_object_id = azuread_service_principal.teams_phone[0].object_id
    azure_bot_resource_id       = azurerm_bot_service_azure_bot.teams_phone[0].id
  } : null
}
