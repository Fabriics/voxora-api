variable "project_name" {
  description = "Project name used as prefix for all resources"
  type        = string
  default     = "voxora"
}

variable "environment" {
  description = "Deployment environment"
  type        = string
  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be dev, staging, or prod"
  }
}

variable "location" {
  description = "Azure region"
  type        = string
  default     = "italynorth"   # Milan — primary region for GDPR/data residency
}

variable "resource_group_name" {
  description = "Resource group name"
  type        = string
  default     = "voxora-prod-rg"
}

variable "db_password" {
  description = "PostgreSQL admin password"
  type        = string
  sensitive   = true   # never shown in plan output or state
}

variable "api_image_tag" {
  description = "Docker image tag to deploy (usually the git SHA)"
  type        = string
  default     = "latest"
}
