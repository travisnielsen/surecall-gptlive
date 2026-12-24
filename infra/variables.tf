variable "azure_tenant_id" {
  description = "Tenant containing the Azure resources and calling application; defaults to the Azure provider tenant."
  type        = string
  default     = null
}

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
  default     = "gpt-live-1.2"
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
  description = "GPT-Live deployment SKU capacity; 6 represents 6,000 TPM for the verified GlobalStandard deployment."
  type        = number
  default     = 6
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

variable "backend_active_model" {
  description = "Backend deployment used by the policy agent: gpt-5.4 or existing."
  type        = string
  default     = "gpt-5.4"

  validation {
    condition     = contains(["gpt-5.4", "existing"], var.backend_active_model)
    error_message = "backend_active_model must be gpt-5.4 or existing."
  }
}

variable "backend_gpt54_deployment_name" {
  description = "Separate GPT-5.4 backend deployment name."
  type        = string
  default     = "surecall-backend-gpt54"
}

variable "backend_gpt54_model_version" {
  description = "GPT-5.4 model version, subject to regional availability."
  type        = string
  default     = "2026-03-05"
}

variable "backend_gpt54_model_sku" {
  description = "GPT-5.4 backend deployment SKU."
  type        = string
  default     = "GlobalStandard"
}

variable "backend_gpt54_model_capacity" {
  description = "GPT-5.4 backend deployment capacity."
  type        = number
  default     = 10
}

variable "backend_image_digest" {
  description = "Digest of the backend image built in the Terraform-managed registry."
  type        = string
  default     = null

  validation {
    condition     = var.backend_image_digest == null ? true : can(regex("^sha256:[0-9a-f]{64}$", var.backend_image_digest))
    error_message = "backend_image_digest must be a lowercase sha256 image digest."
  }
}

variable "backend_log_level" {
  description = "Application log level; DEBUG may log sensitive caller and call identifiers."
  type        = string
  default     = "INFO"

  validation {
    condition     = contains(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], var.backend_log_level)
    error_message = "backend_log_level must be DEBUG, INFO, WARNING, ERROR, or CRITICAL."
  }
}

variable "enable_acs_eventgrid_topic" {
  description = "Create the ACS Event Grid system topic without creating a subscription or changing call routing."
  type        = bool
  default     = false
}

variable "enable_gateway" {
  description = "Deploy the client-delegation gateway; does not change call routing."
  type        = bool
  default     = true
}

variable "enable_gateway_webhook_identity" {
  description = "Prepare the gateway webhook Entra identity without changing call routing."
  type        = bool
  default     = true
}

variable "enable_gateway_event_subscription" {
  description = "Route matching ACS incoming calls to the gateway. Enable only after the gateway and webhook identity are deployed and verified."
  type        = bool
  default     = false
}

variable "gateway_webhook_origin" {
  description = "Optional HTTPS origin for routing calls to a local gateway; null uses the Azure gateway."
  type        = string
  default     = null

  validation {
    condition = var.gateway_webhook_origin == null ? true : can(regex(
      "^https://[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+/?$",
      var.gateway_webhook_origin
    ))
    error_message = "gateway_webhook_origin must be an HTTPS hostname without a path, credentials, port, query, or fragment."
  }
}

variable "gateway_image_digest" {
  description = "Digest of the separately built gateway image."
  type        = string
  default     = null

  validation {
    condition     = var.gateway_image_digest == null ? true : can(regex("^sha256:[0-9a-f]{64}$", var.gateway_image_digest))
    error_message = "gateway_image_digest must be a lowercase sha256 image digest."
  }
}

variable "gateway_target_raw_id" {
  description = "Exact incoming ACS target raw ID for this gateway."
  type        = string
  default     = null
}

variable "gateway_eventgrid_client_id" {
  description = "Verified Event Grid application client ID authorized for the webhook."
  type        = string
  default     = null

  validation {
    condition = var.gateway_eventgrid_client_id == null ? true : (
      can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", var.gateway_eventgrid_client_id)) &&
      lower(var.gateway_eventgrid_client_id) != "00000000-0000-0000-0000-000000000000"
    )
    error_message = "gateway_eventgrid_client_id must be a nonzero application client ID."
  }
}

variable "gateway_eventgrid_writer_object_id" {
  description = "Optional object ID of the user or service principal that will create the event subscription."
  type        = string
  default     = null

  validation {
    condition = var.gateway_eventgrid_writer_object_id == null ? true : (
      can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", var.gateway_eventgrid_writer_object_id)) &&
      lower(var.gateway_eventgrid_writer_object_id) != "00000000-0000-0000-0000-000000000000"
    )
    error_message = "gateway_eventgrid_writer_object_id must be a nonzero object ID."
  }
}

variable "backend_operator_user_object_id" {
  description = "Entra object ID of the user authorized to operate the demo."
  type        = string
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
