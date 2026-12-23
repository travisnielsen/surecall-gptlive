variable "subscription_id" {
  description = "Subscription selected for a separately approved deployment."
  type        = string
}

variable "resource_group_name" {
  description = "Name of the isolated experiment resource group."
  type        = string
}

variable "location" {
  description = "Region verified to support the selected models and voice agent."
  type        = string
}

variable "project_name" {
  description = "Short lowercase resource name prefix."
  type        = string
  default     = "surecall"
}

variable "environment" {
  description = "Isolated experiment environment."
  type        = string
  default     = "dev"
}

variable "acs_data_location" {
  description = "Supported ACS data location."
  type        = string
}

variable "public_network_access_enabled" {
  description = "Explicitly selected Foundry network access setting."
  type        = bool
}

variable "virtual_network_address_space" {
  description = "Address space for the demo VNet; choose a range that does not overlap connected networks."
  type        = list(string)
  default     = ["10.43.0.0/16"]
}

variable "container_apps_subnet_address_prefix" {
  description = "CIDR for the dedicated Container Apps workload-profile subnet."
  type        = string
  default     = "10.43.0.0/27"
}

variable "private_endpoints_subnet_address_prefix" {
  description = "CIDR for private endpoints, separate from the Container Apps subnet."
  type        = string
  default     = "10.43.1.0/24"
}

variable "gpt_live_deployment_name" {
  description = "GPT-Live deployment name used by the Terraform-managed voice agent."
  type        = string
  default     = "gpt-live-1"
}

variable "gpt_live_model_name" {
  description = "GPT-Live model name, selected separately from its deployment name."
  type        = string
  default     = "gpt-live-1"
}

variable "gpt_live_model_version" {
  description = "Verified GPT-Live model version for the selected region."
  type        = string
}

variable "gpt_live_model_sku" {
  description = "Verified GPT-Live deployment SKU."
  type        = string
}

variable "gpt_live_model_capacity" {
  description = "Verified GPT-Live deployment capacity."
  type        = number
}

variable "backend_deployment_name" {
  description = "Deployment name for the candidate managed backend agent."
  type        = string
}

variable "backend_model_name" {
  description = "Verified backend model name."
  type        = string
}

variable "backend_model_version" {
  description = "Verified backend model version."
  type        = string
}

variable "backend_model_sku" {
  description = "Verified backend deployment SKU."
  type        = string
}

variable "backend_model_capacity" {
  description = "Verified backend deployment capacity."
  type        = number
}

variable "backend_registry_id" {
  description = "Resource ID of an existing Azure Container Registry."
  type        = string
}

variable "backend_registry_server" {
  description = "Login server of the existing Azure Container Registry."
  type        = string
}

variable "backend_container_image" {
  description = "Immutable, previously published backend image in the existing registry."
  type        = string
}

variable "backend_key_vault_id" {
  description = "Resource ID of the existing RBAC-enabled Key Vault containing the diagnostic key."
  type        = string
}

variable "backend_operator_user_object_id" {
  description = "Entra object ID of the user authorized to operate the demo."
  type        = string
}

variable "backend_diagnostic_secret_id" {
  description = "Key Vault secret URI for a high-entropy diagnostic pseudonymization key."
  type        = string
}

variable "backend_diagnostic_run_label" {
  description = "Nonsecret demo test run label; rotate it and the diagnostic key between runs."
  type        = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_-]{1,32}$", var.backend_diagnostic_run_label))
    error_message = "Use 1-32 ASCII letters, digits, underscores, or hyphens."
  }
}

variable "mcp_mode" {
  description = "MCP endpoint configured in Foundry: azure or local. The Azure backend is deployed in both modes."
  type        = string
  default     = "azure"

  validation {
    condition     = contains(["azure", "local"], var.mcp_mode)
    error_message = "mcp_mode must be azure or local."
  }
}

variable "devtunnel_url" {
  description = "HTTPS dev tunnel origin or /mcp URL, required when mcp_mode is local."
  type        = string
  default     = null

  validation {
    condition = var.devtunnel_url == null ? true : can(regex(
      "^https://[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+(/mcp)?/?$",
      var.devtunnel_url
    ))
    error_message = "devtunnel_url must be an HTTPS hostname, optionally followed by /mcp, without credentials, a port, query, or fragment."
  }
}
