using 'main.bicep'

param projectName    = 'aeuf'
param location       = 'australiaeast'
param entraClientId  = readEnvironmentVariable('AEUF_ENTRA_CLIENT_ID', '00000000-0000-0000-0000-000000000000')
param entraTenantId  = readEnvironmentVariable('AEUF_ENTRA_TENANT_ID', '00000000-0000-0000-0000-000000000000')
@secure()
param entraClientSecret = readEnvironmentVariable('AEUF_ENTRA_CLIENT_SECRET', 'placeholder-set-via-env')

// Copilot billing-API ingestion. Defaults reflect the DEPLOYED reality (the prod env
// has the PAT in Key Vault + the nightly in-process sync), so a future deploy.sh run
// preserves it instead of reverting. A fresh environment that doesn't want this overrides
// AEUF_USE_KEY_VAULT=false. The PAT itself is NOT committed — it lives in Key Vault and is
// read via the live KV reference; githubAdminToken only (re)seeds the KV secret if supplied.
@secure()
param githubAdminToken = readEnvironmentVariable('AEUF_GITHUB_ADMIN_TOKEN', '')
param useKeyVault = bool(readEnvironmentVariable('AEUF_USE_KEY_VAULT', 'true'))
param githubEnterpriseSlug = readEnvironmentVariable('AEUF_GITHUB_ENTERPRISE_SLUG', 'acme-enterprise')
param nightlySyncEnabled = bool(readEnvironmentVariable('AEUF_NIGHTLY_SYNC_ENABLED', 'true'))
