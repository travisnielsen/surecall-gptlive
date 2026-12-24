output "foundry_project_id" {
  description = "Foundry project resource ID."
  value       = azurerm_cognitive_account_project.main.id
}

output "foundry_project_endpoints" {
  description = "Service-reported Foundry project endpoints."
  value       = azurerm_cognitive_account_project.main.endpoints
}

output "foundry_project_endpoint" {
  description = "Service-reported Foundry project endpoint used for the agents."
  value       = local.foundry_project_endpoint
}

output "foundry_project_identity" {
  description = "Foundry project managed identity IDs for configuring the local backend."
  value = {
    principal_id = azurerm_cognitive_account_project.main.identity[0].principal_id
    client_id    = data.azuread_service_principal.foundry_project.client_id
  }
}

output "foundry_mcp_endpoint" {
  description = "MCP endpoint configured in the Foundry connection and policy agent."
  value       = local.foundry_mcp_endpoint
}

output "foundry_mcp_connection_id" {
  description = "Terraform-managed Foundry MCP connection resource ID."
  value       = azapi_resource.foundry_mcp.id
}

output "foundry_policy_agent_version" {
  description = "Latest policy-agent version observed by Terraform; verify before use."
  value       = azapi_data_plane_resource.policy_agent.output.versions.latest.version
}

output "foundry_voice_agent_version" {
  description = "Latest voice-agent version observed by Terraform; verify before use."
  value       = azapi_data_plane_resource.voice_agent.output.versions.latest.version
}

output "network_id" {
  description = "Demo virtual network resource ID."
  value       = azurerm_virtual_network.main.id
}

output "backend_registry_name" {
  description = "Terraform-managed backend image registry."
  value       = azurerm_container_registry.backend.name
}

output "backend_registry_subscription_id" {
  description = "Subscription containing the backend image registry."
  value       = var.subscription_id
  depends_on  = [azurerm_container_registry.backend]
}

output "table_private_endpoint_id" {
  description = "Private endpoint for the backend Table service."
  value       = azurerm_private_endpoint.table.id
}

output "foundry_private_endpoint_id" {
  description = "Inbound Foundry private endpoint for clients in the demo VNet."
  value       = azurerm_private_endpoint.foundry.id
}

output "communication_service_id" {
  description = "ACS resource ID; no phone integration is configured."
  value       = azurerm_communication_service.main.id
}
output "backend_mcp_endpoint" {
  description = "Candidate authenticated MCP endpoint; deployment and integration remain unverified."
  value       = local.azure_mcp_endpoint
}

output "backend_application_insights_id" {
  description = "Application Insights resource connected to the Foundry project."
  value       = azurerm_application_insights.backend.id
}

output "backend_api_audience" {
  description = "Entra resource identifier for the Foundry MCP project connection."
  value       = azuread_application_identifier_uri.backend.identifier_uri
}

output "backend_operator_scope" {
  description = "Delegated Entra scope for the assigned demo operator."
  value       = "${azuread_application_identifier_uri.backend.identifier_uri}/Operator.Access"
}

output "backend_operator_page" {
  description = "Candidate operator page; browser sign-in requires administrator consent."
  value       = "https://${azurerm_container_app.backend.ingress[0].fqdn}/operator"
}

output "backend_operator_browser_client_id" {
  description = "Public Entra application client ID for the operator browser."
  value       = azuread_application_registration.operator_browser.client_id
}
