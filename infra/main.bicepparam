using 'main.bicep'

param projectName    = 'aeuf'
param location       = 'australiaeast'
param entraClientId  = readEnvironmentVariable('AEUF_ENTRA_CLIENT_ID', '00000000-0000-0000-0000-000000000000')
param entraTenantId  = readEnvironmentVariable('AEUF_ENTRA_TENANT_ID', '00000000-0000-0000-0000-000000000000')
@secure()
param entraClientSecret = readEnvironmentVariable('AEUF_ENTRA_CLIENT_SECRET', 'placeholder-set-via-env')

// Copilot billing-API ingestion (all default-off / empty → inert).
@secure()
param githubAdminToken = readEnvironmentVariable('AEUF_GITHUB_ADMIN_TOKEN', '')
param useKeyVault = bool(readEnvironmentVariable('AEUF_USE_KEY_VAULT', 'false'))
param githubEnterpriseSlug = readEnvironmentVariable('AEUF_GITHUB_ENTERPRISE_SLUG', '')
@secure()
param cronSecret = readEnvironmentVariable('AEUF_CRON_SECRET', '')
