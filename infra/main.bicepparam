using 'main.bicep'

param projectName    = 'aeuf'
param location       = 'australiaeast'
param entraClientId  = readEnvironmentVariable('AEUF_ENTRA_CLIENT_ID', '00000000-0000-0000-0000-000000000000')
param entraTenantId  = readEnvironmentVariable('AEUF_ENTRA_TENANT_ID', '00000000-0000-0000-0000-000000000000')
@secure()
param entraClientSecret = readEnvironmentVariable('AEUF_ENTRA_CLIENT_SECRET', 'placeholder-set-via-env')
