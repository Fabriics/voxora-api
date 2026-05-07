/**
 * Azure Key Vault module.
 *
 * Stores all application secrets. Access granted exclusively via
 * Managed Identity — no passwords, no connection strings in config.
 *
 * Secret naming convention:
 *   database-url               → PostgreSQL connection string
 *   redis-url                  → Upstash Redis TLS URL
 *   retell-webhook-secret      → HMAC secret for Retell
 *   twilio-account-sid         → Twilio
 *   twilio-auth-token          → Twilio
 *   cal-api-key-default        → Cal.com default key
 *   cal-key-{tenant-slug}      → Per-tenant Cal.com key
 *
 * Reference:
 * https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/key_vault
 */

variable "resource_group_name" {}
variable "location"            {}
variable "project_name"        {}
variable "environment"         {}
variable "tenant_id"           {}
variable "api_principal_id"    {}
variable "tags"                {}

data "azurerm_client_config" "current" {}

resource "azurerm_key_vault" "main" {
  name                        = "${var.project_name}-kv-${var.environment}"
  resource_group_name         = var.resource_group_name
  location                    = var.location
  tenant_id                   = var.tenant_id
  sku_name                    = "standard"
  soft_delete_retention_days  = 90
  purge_protection_enabled    = true   # prevents accidental permanent deletion

  # Network ACLs — only allow access from within the VNet and Azure services
  network_acls {
    bypass         = "AzureServices"
    default_action = "Deny"
    # IP rules added per environment in tfvars (e.g. developer workstation CIDRs)
  }

  tags = var.tags
}

# ── Access policies ───────────────────────────────────────────────────────────

# Terraform service principal — needed to create secrets during apply
resource "azurerm_key_vault_access_policy" "terraform" {
  key_vault_id = azurerm_key_vault.main.id
  tenant_id    = var.tenant_id
  object_id    = data.azurerm_client_config.current.object_id

  secret_permissions = ["Get", "List", "Set", "Delete", "Recover", "Backup", "Restore"]
}

# API / Worker Managed Identity — read-only access to secrets at runtime
resource "azurerm_key_vault_access_policy" "api" {
  key_vault_id = azurerm_key_vault.main.id
  tenant_id    = var.tenant_id
  object_id    = var.api_principal_id

  secret_permissions = ["Get", "List"]
  # No Set/Delete — app cannot modify its own secrets
}

output "vault_uri" {
  value = azurerm_key_vault.main.vault_uri
}

output "vault_id" {
  value = azurerm_key_vault.main.id
}
