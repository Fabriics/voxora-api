output "api_url" {
  description = "FQDN of the API Container App (before custom domain)"
  value       = "https://${module.container_apps.api_fqdn}"
}

output "acr_login_server" {
  description = "Container Registry URL for docker push"
  value       = azurerm_container_registry.acr.login_server
}

output "key_vault_url" {
  description = "Key Vault URI — set as KEY_VAULT_URL env var in Container Apps"
  value       = module.keyvault.vault_uri
}

output "postgres_fqdn" {
  description = "PostgreSQL server FQDN (private — only reachable from VNet)"
  value       = module.postgres.postgres_fqdn
  sensitive   = false
}
