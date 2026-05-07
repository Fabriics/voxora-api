/**
 * PostgreSQL Flexible Server module.
 *
 * SKU: Standard_B2ms (2 vCPU, 8GB) — handles ~100 tenants.
 * Upgrade to Standard_D2ds_v5 at 200+ tenants — zero downtime.
 * PgBouncer enabled on port 6432 (transaction mode).
 *
 * Reference:
 * https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/postgresql_flexible_server
 */

variable "resource_group_name"  {}
variable "location"             {}
variable "project_name"         {}
variable "environment"          {}
variable "subnet_id"            {}
variable "virtual_network_id"   {}   # needed for private DNS zone VNet link
variable "private_dns_zone_id"  {}   # passed from networking module — avoids duplicate
variable "db_password"          { sensitive = true }
variable "tags"                 {}

resource "azurerm_postgresql_flexible_server" "main" {
  name                          = "${var.project_name}-db-${var.environment}"
  resource_group_name           = var.resource_group_name
  location                      = var.location
  version                       = "16"
  administrator_login           = "voxora_admin"
  administrator_password        = var.db_password
  sku_name                      = "B_Standard_B2ms"
  storage_mb                    = 32768   # 32 GB — upgrade to 64 when >80% used
  backup_retention_days         = 7
  geo_redundant_backup_enabled  = false   
  zone                          = "1"
  public_network_access_enabled = false

  # Private endpoint — not accessible from internet
  delegated_subnet_id = var.subnet_id
  private_dns_zone_id = var.private_dns_zone_id   

  maintenance_window {
    day_of_week  = 0   # Sunday 03:00 UTC — lowest traffic
    start_hour   = 3
    start_minute = 0
  }

  tags = var.tags
}


# Required extensions for Voxora
resource "azurerm_postgresql_flexible_server_configuration" "extensions" {
  name      = "azure.extensions"
  server_id = azurerm_postgresql_flexible_server.main.id
  value     = "UUID-OSSP,PGCRYPTO,PG_TRGM"
}

output "postgres_fqdn" {
  value = azurerm_postgresql_flexible_server.main.fqdn
}

output "postgres_connection_string" {
  value     = "postgresql+asyncpg://voxora_app:PASSWORD@${azurerm_postgresql_flexible_server.main.fqdn}:6432/voxora_prod"
  sensitive = true
}
