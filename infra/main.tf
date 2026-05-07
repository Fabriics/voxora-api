terraform {
  required_version = ">= 1.6"
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 3.110"
    }
    azuread = {
      source  = "hashicorp/azuread"
      version = "~> 2.53"
    }
  }

  # Remote state — Azure Blob Storage
  backend "azurerm" {
    resource_group_name  = "voxora-tfstate-rg"
    storage_account_name = "voxoratfstate"
    container_name       = "tfstate"
    key                  = "prod.terraform.tfstate"
  }
}

provider "azurerm" {
  features {
    key_vault {
      purge_soft_delete_on_destroy    = false
      recover_soft_deleted_key_vaults = true
    }
  }
}

# ── Data sources ──────────────────────────────────────────────────────────────

data "azurerm_client_config" "current" {}

# ── Locals ────────────────────────────────────────────────────────────────────

locals {
  tags = {
    project     = "voxora"
    environment = var.environment
    managed_by  = "terraform"
  }
}

# ── Resource group ────────────────────────────────────────────────────────────

resource "azurerm_resource_group" "main" {
  name     = var.resource_group_name
  location = var.location
  tags     = local.tags
}

# ── Azure Container Registry ──────────────────────────────────────────────────

resource "azurerm_container_registry" "acr" {
  name                = "${replace(var.project_name, "-", "")}acr${var.environment}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  sku                 = "Basic"   # upgrade to Standard when geo-replication needed
  admin_enabled       = false     # use Managed Identity, not admin credentials
  tags                = local.tags
}

# ── Modules ───────────────────────────────────────────────────────────────────

module "networking" {
  source              = "./modules/networking"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  project_name        = var.project_name
  environment         = var.environment
  tags                = local.tags
}

module "postgres" {
  source               = "./modules/postgres"
  resource_group_name  = azurerm_resource_group.main.name
  location             = azurerm_resource_group.main.location
  project_name         = var.project_name
  environment          = var.environment
  subnet_id            = module.networking.postgres_subnet_id
  virtual_network_id   = module.networking.vnet_id
  private_dns_zone_id  = module.networking.postgres_dns_zone_id  # FIX: from networking
  db_password          = var.db_password
  tags                 = local.tags
}

module "keyvault" {
  source              = "./modules/keyvault"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  project_name        = var.project_name
  environment         = var.environment
  tenant_id           = data.azurerm_client_config.current.tenant_id
  tags                = local.tags
  api_principal_id    = module.container_apps.api_principal_id
}

module "container_apps" {
  source              = "./modules/container_apps"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  project_name        = var.project_name
  environment         = var.environment
  acr_login_server    = azurerm_container_registry.acr.login_server
  acr_id              = azurerm_container_registry.acr.id
  subnet_id           = module.networking.aca_subnet_id
  key_vault_url       = module.keyvault.vault_uri
  tags                = local.tags
}
