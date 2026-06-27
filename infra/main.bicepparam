using 'main.bicep'

param projectName    = 'aeuf'
param location       = 'australiaeast'
param entraClientId  = readEnvironmentVariable('AEUF_ENTRA_CLIENT_ID', '00000000-0000-0000-0000-000000000000')
param entraTenantId  = readEnvironmentVariable('AEUF_ENTRA_TENANT_ID', '00000000-0000-0000-0000-000000000000')
@secure()
param entraClientSecret = readEnvironmentVariable('AEUF_ENTRA_CLIENT_SECRET', 'placeholder-set-via-env')

// Copilot billing-API ingestion (optional). Leave the enterprise slug empty to
// disable the API sync endpoints — the app still works via CSV upload. To enable:
// set AEUF_GITHUB_ENTERPRISE_SLUG and supply a manage_billing:enterprise PAT
// (AEUF_GITHUB_ADMIN_TOKEN). The PAT is never committed — with useKeyVault=true it
// is stored in Key Vault and read via a live reference; githubAdminToken only
// (re)seeds the KV secret if supplied.
@secure()
param githubAdminToken = readEnvironmentVariable('AEUF_GITHUB_ADMIN_TOKEN', '')
param useKeyVault = bool(readEnvironmentVariable('AEUF_USE_KEY_VAULT', 'true'))
param githubEnterpriseSlug = readEnvironmentVariable('AEUF_GITHUB_ENTERPRISE_SLUG', '')
param nightlySyncEnabled = bool(readEnvironmentVariable('AEUF_NIGHTLY_SYNC_ENABLED', 'false'))

// Secure-by-default. Managed Identity (no ACR admin password / storage key as
// app secrets) needs the deployer to have Owner/User-Access-Administrator;
// set AEUF_USE_MANAGED_IDENTITY=false to fall back to Contributor-friendly mode.
param useManagedIdentity = bool(readEnvironmentVariable('AEUF_USE_MANAGED_IDENTITY', 'true'))
// Easy Auth on by default (fail-closed). deploy.sh's phased bootstrap overrides
// this explicitly; set AEUF_ENABLE_AUTH=false only for a deliberate, never-public bootstrap.
param enableAuth = bool(readEnvironmentVariable('AEUF_ENABLE_AUTH', 'true'))
