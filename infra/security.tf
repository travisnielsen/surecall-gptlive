data "azuread_client_config" "backend" {}

data "azuread_service_principal" "foundry_project" {
  object_id = azurerm_cognitive_account_project.main.identity[0].principal_id
}

resource "azurerm_user_assigned_identity" "backend" {
  name                = "${local.prefix}-backend"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = local.tags
}

resource "azurerm_role_assignment" "table_data" {
  scope                = azapi_resource.backend_table.id
  role_definition_name = "Storage Table Data Contributor"
  principal_id         = azurerm_user_assigned_identity.backend.principal_id
}

resource "azurerm_role_definition" "table_create" {
  name        = "${local.prefix}-table-create"
  scope       = azurerm_resource_group.main.id
  description = "Create tables for the demo backend."

  permissions {
    actions = ["Microsoft.Storage/storageAccounts/tableServices/tables/write"]
  }

  assignable_scopes = [azurerm_resource_group.main.id]
}

resource "azurerm_role_assignment" "table_create" {
  scope              = azurerm_storage_account.backend.id
  role_definition_id = azurerm_role_definition.table_create.role_definition_resource_id
  principal_id       = azurerm_user_assigned_identity.backend.principal_id
}

resource "azurerm_role_assignment" "registry_pull" {
  scope                = var.backend_registry_id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.backend.principal_id
}

resource "azurerm_role_assignment" "vault_secrets" {
  scope                = var.backend_key_vault_id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.backend.principal_id
}

resource "random_uuid" "mcp_role" {}
resource "random_uuid" "operator_role" {}
resource "random_uuid" "operator_scope" {}

resource "azuread_application" "backend" {
  display_name     = "${local.prefix}-backend-api"
  sign_in_audience = "AzureADMyOrg"

  api {
    requested_access_token_version = 2
    oauth2_permission_scope {
      id                         = random_uuid.operator_scope.result
      value                      = "Operator.Access"
      type                       = "Admin"
      admin_consent_display_name = "Operate the demo SureCall demo"
      admin_consent_description  = "Allow the signed-in operator to use the demo backend."
      enabled                    = true
    }
  }

  app_role {
    id                   = random_uuid.mcp_role.result
    allowed_member_types = ["Application"]
    display_name         = "MCP access"
    description          = "Allow the Foundry project to use the MCP endpoint."
    value                = "Surecall.Mcp"
    enabled              = true
  }

  app_role {
    id                   = random_uuid.operator_role.result
    allowed_member_types = ["User"]
    display_name         = "Demo operator"
    description          = "Allow an assigned operator to use the demo backend."
    value                = "Surecall.Operator"
    enabled              = true
  }
}

resource "azuread_application_identifier_uri" "backend" {
  application_id = azuread_application.backend.id
  identifier_uri = "api://${azuread_application.backend.client_id}"
}

resource "azuread_service_principal" "backend" {
  client_id                    = azuread_application.backend.client_id
  app_role_assignment_required = true
}

resource "azuread_app_role_assignment" "foundry_mcp" {
  app_role_id         = random_uuid.mcp_role.result
  principal_object_id = azurerm_cognitive_account_project.main.identity[0].principal_id
  resource_object_id  = azuread_service_principal.backend.object_id
}

resource "azuread_app_role_assignment" "operator" {
  app_role_id         = random_uuid.operator_role.result
  principal_object_id = var.backend_operator_user_object_id
  resource_object_id  = azuread_service_principal.backend.object_id
}

resource "azuread_application_registration" "operator_browser" {
  display_name     = "${local.prefix}-operator-browser"
  sign_in_audience = "AzureADMyOrg"
}

resource "azuread_service_principal" "operator_browser" {
  client_id = azuread_application_registration.operator_browser.client_id
}

resource "azuread_application_api_access" "operator_browser" {
  application_id = azuread_application_registration.operator_browser.id
  api_client_id  = azuread_application.backend.client_id
  scope_ids      = [random_uuid.operator_scope.result]
}

resource "azuread_application_redirect_uris" "operator_browser" {
  application_id = azuread_application_registration.operator_browser.id
  type           = "SPA"
  redirect_uris  = ["https://${azurerm_container_app.backend.ingress[0].fqdn}/operator"]
}
