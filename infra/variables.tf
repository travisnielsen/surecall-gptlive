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

variable "enable_gateway_workflow" {
  description = "Enable the experimental call workflow for controlled use."
  type        = bool
  default     = false
}

variable "gateway_transfer_number" {
  description = "Explicit demo transfer destination in E.164 format; required for the workflow."
  type        = string
  default     = null

  validation {
    condition     = var.gateway_transfer_number == null ? true : can(regex("^\\+[1-9][0-9]{6,14}$", var.gateway_transfer_number))
    error_message = "gateway_transfer_number must be an E.164 phone number."
  }
}

variable "semantic_model_deployment_name" {
  description = "Deployment name for the semantic interpretation model."
  type        = string
  default     = "surecall-semantic"
}

variable "semantic_model_name" {
  description = "Text model name verified for semantic interpretation in the target region."
  type        = string
  default     = null
}

variable "semantic_model_version" {
  description = "Verified text model version for the target region."
  type        = string
  default     = null
}

variable "semantic_model_sku" {
  description = "Verified SKU for the semantic interpretation model."
  type        = string
  default     = null
}

variable "semantic_model_capacity" {
  description = "Approved capacity for the semantic interpretation model."
  type        = number
  default     = null
}

variable "semantic_reasoning_effort" {
  description = "Observer reasoning effort, passed to the prompt agent and gateway requests. Must be supported by the selected model."
  type        = string
  default     = "low"

  validation {
    condition     = contains(["none", "minimal", "low", "medium", "high", "xhigh", "max"], var.semantic_reasoning_effort)
    error_message = "semantic_reasoning_effort must be none, minimal, low, medium, high, xhigh, or max."
  }
}

variable "gateway_greeting_protection_seconds" {
  description = "Seconds of initial greeting audio that caller speech cannot interrupt. Set 0 to disable."
  type        = number
  default     = 5

  validation {
    condition     = var.gateway_greeting_protection_seconds >= 0 && var.gateway_greeting_protection_seconds <= 30
    error_message = "gateway_greeting_protection_seconds must be between 0 and 30."
  }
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

variable "gateway_log_level" {
  description = "Gateway application log level; DEBUG logs call diagnostic metadata."
  type        = string
  default     = "INFO"

  validation {
    condition     = contains(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], var.gateway_log_level)
    error_message = "gateway_log_level must be DEBUG, INFO, WARNING, ERROR, or CRITICAL."
  }
}

variable "gateway_export_logs" {
  description = "Export gateway application logs to Application Insights, in addition to container logs."
  type        = bool
  default     = false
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
