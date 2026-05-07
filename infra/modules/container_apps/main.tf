/**
 * Container Apps Environment + API + Worker containers.
 *
 * CRITICAL NOTES:
 * 1. Use Workload Profile environment (not Consumption-only) for VNet integration.
 *    Cannot be changed after creation.
 * 2. API: min_replicas=1 to eliminate cold start latency for voice calls.
 * 3. Worker: min_replicas=0, scales on Redis queue depth via KEDA.
 *
 * Reference:
 * - Container Apps: https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/container_app
 * - KEDA Redis scaler: https://keda.sh/docs/2.13/scalers/redis-lists/
 */

variable "resource_group_name" {}
variable "location" {}
variable "project_name" {}
variable "environment" {}
variable "acr_login_server" {}
variable "acr_id" {}
variable "subnet_id" {}
variable "key_vault_url" {}
variable "tags" {}

# ── Log Analytics (required by Container Apps) ────────────────────────────────

resource "azurerm_log_analytics_workspace" "main" {
  name                = "${var.project_name}-logs-${var.environment}"
  resource_group_name = var.resource_group_name
  location            = var.location
  sku                 = "PerGB2018"
  retention_in_days   = 30
  tags                = var.tags
}

# ── Container Apps Environment (Workload Profile — required for VNet) ─────────

resource "azurerm_container_app_environment" "main" {
  name                       = "${var.project_name}-env-${var.environment}"
  resource_group_name        = var.resource_group_name
  location                   = var.location
  log_analytics_workspace_id = azurerm_log_analytics_workspace.main.id

  # VNet integration — MUST be set at creation, cannot be added later
  infrastructure_subnet_id = var.subnet_id

  # Workload profile required for VNet integration
  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
    minimum_count         = 0
    maximum_count         = 10
  }

  tags = var.tags
}

# ── Managed Identity for API ──────────────────────────────────────────────────

resource "azurerm_user_assigned_identity" "api" {
  name                = "${var.project_name}-api-identity-${var.environment}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

# Grant AcrPull permission so the container can pull images
resource "azurerm_role_assignment" "acr_pull" {
  scope                = var.acr_id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.api.principal_id
}

# ── API Container App ─────────────────────────────────────────────────────────

resource "azurerm_container_app" "api" {
  name                         = "${var.project_name}-api-${var.environment}"
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = var.resource_group_name
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.api.id]
  }

  registry {
    server   = var.acr_login_server
    identity = azurerm_user_assigned_identity.api.id
  }

  ingress {
    external_enabled = true
    target_port      = 8000
    traffic_weight {
      percentage      = 100
      latest_revision = true
    }
  }

  template {
    # min_replicas=1: eliminates cold start for Retell voice tool calls.
    # Cold start of ~300-500ms is unacceptable for voice AI latency budget.
    min_replicas = 1
    max_replicas = 10

    container {
      name   = "api"
      image  = "${var.acr_login_server}/${var.project_name}-api:latest"
      cpu    = 0.5
      memory = "1Gi"

      # Scale on HTTP concurrent requests
      # 1 replica handles ~50 concurrent requests comfortably
      # Scale at 10 concurrent to stay well within capacity

      env {
        name  = "ENVIRONMENT"
        value = var.environment == "prod" ? "production" : var.environment
      }
      env {
        name  = "KEY_VAULT_URL"
        value = var.key_vault_url
      }
      env {
        name  = "LOG_LEVEL"
        value = var.environment == "prod" ? "INFO" : "DEBUG"
      }

      liveness_probe {
        transport        = "HTTP"
        path             = "/health"
        port             = 8000
        initial_delay    = 15
        interval_seconds   = 30
        failure_count_threshold = 3
      }

      readiness_probe {
        transport        = "HTTP"
        path             = "/ready"
        port             = 8000
        interval_seconds   = 10
        failure_count_threshold = 3
      }
    }

    http_scale_rule {
      name                = "http-scaling"
      concurrent_requests = 10
    }
  }
}

# ── Worker Container App ──────────────────────────────────────────────────────

resource "azurerm_container_app" "worker" {
  name                         = "${var.project_name}-worker-${var.environment}"
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = var.resource_group_name
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.api.id]
  }

  registry {
    server   = var.acr_login_server
    identity = azurerm_user_assigned_identity.api.id
  }

  # No ingress — worker is not reachable from outside
  template {
    min_replicas = 0   # scales to zero when queue is empty
    max_replicas = 5

    container {
      name    = "worker"
      image   = "${var.acr_login_server}/${var.project_name}-api:latest"
      cpu     = 0.25
      memory  = "0.5Gi"
      command = ["python", "-m", "app.workers.registry"]

      env {
        name  = "ENVIRONMENT"
        value = var.environment == "prod" ? "production" : var.environment
      }
      env {
        name  = "KEY_VAULT_URL"
        value = var.key_vault_url
      }
    }
  }
}

# ── Outputs ───────────────────────────────────────────────────────────────────

output "api_principal_id" {
  value = azurerm_user_assigned_identity.api.principal_id
}

output "api_fqdn" {
  value = azurerm_container_app.api.latest_revision_fqdn
}
