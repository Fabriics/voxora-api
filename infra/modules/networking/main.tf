/**
 * Networking module.
 *
 * Creates a VNet with two subnets:
 *   - aca_subnet:      Azure Container Apps environment (delegated)
 *   - postgres_subnet: PostgreSQL Flexible Server (delegated)
 *
 * PostgreSQL is only reachable from within the VNet — no public endpoint.
 * This is enforced by the subnet delegation and private DNS zone.
 *
 * CIDR planning (avoids overlap with common corporate ranges):
 *   VNet:            10.1.0.0/16
 *   ACA subnet:      10.1.0.0/23  (512 addresses — Container Apps requires /23 minimum)
 *   Postgres subnet: 10.1.2.0/28  (16 addresses — sufficient for Flexible Server)
 *
 * Reference:
 * https://learn.microsoft.com/en-us/azure/container-apps/vnet-custom
 * https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/concepts-networking
 */

variable "resource_group_name" {}
variable "location"            {}
variable "project_name"        {}
variable "environment"         {}
variable "tags"                {}

resource "azurerm_virtual_network" "main" {
  name                = "${var.project_name}-vnet-${var.environment}"
  resource_group_name = var.resource_group_name
  location            = var.location
  address_space       = ["10.1.0.0/16"]
  tags                = var.tags
}

# ── Container Apps subnet ─────────────────────────────────────────────────────
# Must be /23 or larger for Workload Profile environments.
# Reference: https://learn.microsoft.com/en-us/azure/container-apps/vnet-custom#subnet-requirements

resource "azurerm_subnet" "aca" {
  name                 = "aca-subnet"
  resource_group_name  = var.resource_group_name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = ["10.1.0.0/23"]

  delegation {
    name = "aca-delegation"
    service_delegation {
      name    = "Microsoft.App/environments"
      actions = ["Microsoft.Network/virtualNetworks/subnets/join/action"]
    }
  }
}

# ── PostgreSQL subnet ─────────────────────────────────────────────────────────

resource "azurerm_subnet" "postgres" {
  name                 = "postgres-subnet"
  resource_group_name  = var.resource_group_name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = ["10.1.2.0/28"]

  delegation {
    name = "postgres-delegation"
    service_delegation {
      name    = "Microsoft.DBforPostgreSQL/flexibleServers"
      actions = ["Microsoft.Network/virtualNetworks/subnets/join/action"]
    }
  }
}

# ── Private DNS zone for PostgreSQL ──────────────────────────────────────────

resource "azurerm_private_dns_zone" "postgres" {
  name                = "${var.project_name}-${var.environment}.private.postgres.database.azure.com"
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_private_dns_zone_virtual_network_link" "postgres" {
  name                  = "${var.project_name}-postgres-dns-link"
  resource_group_name   = var.resource_group_name
  private_dns_zone_name = azurerm_private_dns_zone.postgres.name
  virtual_network_id    = azurerm_virtual_network.main.id
  registration_enabled  = false
  tags                  = var.tags
}

# ── Outputs ───────────────────────────────────────────────────────────────────

output "vnet_id"            { value = azurerm_virtual_network.main.id }
output "aca_subnet_id"      { value = azurerm_subnet.aca.id }
output "postgres_subnet_id" { value = azurerm_subnet.postgres.id }
output "postgres_dns_zone_id" { value = azurerm_private_dns_zone.postgres.id }
