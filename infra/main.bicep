// Explicit per IaC-backpressure guidance (no implicit/tenant scope).
targetScope = 'resourceGroup'

// AEUF Cost Forecaster — production infrastructure (Azure, australiaeast).
//
// PHASED DEPLOYMENT
// =================
// First deploy:  enableAuth=false  (default)  →  no Easy Auth, relaxed probes
//   → builds infra, exposes the FQDN
//   → manually patch Entra App Registration with the FQDN as redirect URI
//   → first push of real image happens via GitHub Actions
//
// Second deploy: enableAuth=true              →  Easy Auth wired, strict probes
//   → use `infra/deploy.sh phase2` after Entra is patched
//
// This split sidesteps the chicken-and-egg of needing the FQDN to register
// the redirect URI BEFORE the deploy that produces the FQDN, and avoids the
// AcrPull role propagation lag biting the first revision pull.

@description('Project short name; everything is named after this.')
param projectName string = 'aeuf'

@description('Azure region for all resources.')
param location string = 'australiaeast'

@description('Container image to deploy. On first deploy use a placeholder that listens on $AEUF_PORT.')
param containerImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('Enable Easy Auth + strict health probes. SECURE DEFAULT = true (fail-closed): the app trusts the X-MS-CLIENT-PRINCIPAL header, so it MUST sit behind Easy Auth. The two-phase bootstrap (deploy.sh phase1) passes enableAuth=false EXPLICITLY for the hello-world image, then phase2 re-enables it — so this default only affects single-shot/raw deploys, which should be authenticated. Only set false for a deliberate, never-public bootstrap.')
param enableAuth bool = true

@description('Entra App Registration clientId for Easy Auth (only used when enableAuth=true).')
param entraClientId string = ''

@description('Entra tenant ID for Easy Auth.')
param entraTenantId string = subscription().tenantId

@description('Entra client secret. Only used when enableAuth=true.')
@secure()
param entraClientSecret string = ''

@description('Force-admin allow-list for the auth middleware (comma-separated emails). Set this to your bootstrap admin email(s); empty means no force-admins.')
param forceAdminEmails string = ''

@description('Use Managed Identity for ACR pull + storage blob writes (and disables the ACR admin user). SECURE DEFAULT = true: avoids embedding the storage-account key + ACR admin password as Container App secrets. REQUIRES the deploying account to have Owner or User Access Administrator (to create the AcrPull / Storage Blob role assignments). Set false to fall back to ACR admin creds + storage key (works with plain Contributor, but less secure).')
param useManagedIdentity bool = true

@description('GitHub PAT (prefer a fine-grained, EXPIRING token) for the SAML identity sync + Copilot billing-API ingestion. Least-privilege scopes: read:org (org-scope identity sync) or read:enterprise (enterprise scope) + manage_billing:enterprise (billing). Do NOT use admin:org — the sync only READS externalIdentities, so the write/destroy scope is unnecessary blast radius. Leave empty to disable the sync (admin can paste a one-off token in the UI). Rotate regularly.')
@secure()
param githubAdminToken string = ''

@description('Store github-admin-token in Key Vault and read it via a live KV reference (system identity → Key Vault Secrets User). SECURE DEFAULT = true: keeps the PAT out of the Container App secret store. Set false to keep the token as an inline Container App secret (less secure). When true, the first deploy seeds the KV secret from githubAdminToken (if provided); rotate by updating the KV secret directly.')
param useKeyVault bool = true

@description('GitHub enterprise slug for the Copilot billing-API ingestion (e.g. your-enterprise). Empty disables the API sync endpoints (they return "not configured").')
param githubEnterpriseSlug string = ''

@description('Enable the in-process nightly Copilot billing sync (the app schedules itself; no external trigger, no shared secret). Requires githubEnterpriseSlug + the token.')
param nightlySyncEnabled bool = false

@description('Environment suffix baked into globally-unique ACR / storage resource names (e.g. aeuf<envName><hash>). Default keeps existing prod deploys stable; override to "dev" / "staging" for non-prod environments. Capped at 8 chars: storage account names cap at 24 (prefix=4 + uniqueString=13 leaves 7 effective; 8 here gives one byte of headroom for short prefixes only).')
@allowed(['prod', 'dev', 'staging', 'test', 'sbx'])
param envName string = 'prod'

var prefix = projectName
var tags = { project: projectName, managedBy: 'bicep' }
var kvName = 'aeuf-kv-${uniqueString(resourceGroup().id)}'

// ────────────────────────────────────────────────────────────────────────────
// Storage
// ────────────────────────────────────────────────────────────────────────────
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: '${prefix}${envName}${uniqueString(resourceGroup().id)}'
  location: location
  tags: tags
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
    largeFileSharesState: 'Enabled'
  }
}

resource fileService 'Microsoft.Storage/storageAccounts/fileServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource dataShare 'Microsoft.Storage/storageAccounts/fileServices/shares@2023-05-01' = {
  parent: fileService
  name: '${prefix}-data'
  properties: { shareQuota: 100, enabledProtocols: 'SMB' }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: { deleteRetentionPolicy: { enabled: true, days: 14 } }
}

resource backupContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: '${prefix}-backups'
  properties: { publicAccess: 'None' }
}

// ────────────────────────────────────────────────────────────────────────────
// ACR (Standard). adminUserEnabled flips with useManagedIdentity:
//   - false  → Container App pulls via system identity + AcrPull role
//   - true   → Container App pulls via username/password (Contributor-friendly)
// ────────────────────────────────────────────────────────────────────────────
resource acr 'Microsoft.ContainerRegistry/registries@2023-11-01-preview' = {
  name: '${prefix}${envName}${uniqueString(resourceGroup().id)}'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: {
    adminUserEnabled: !useManagedIdentity
    publicNetworkAccess: 'Enabled'
  }
}

// ────────────────────────────────────────────────────────────────────────────
// Telemetry
// ────────────────────────────────────────────────────────────────────────────
resource logWorkspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${prefix}-logs'
  location: location
  tags: tags
  properties: { sku: { name: 'PerGB2018' }, retentionInDays: 30 }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${prefix}-ai'
  location: location
  tags: tags
  kind: 'web'
  properties: { Application_Type: 'web', WorkspaceResourceId: logWorkspace.id }
}

// ────────────────────────────────────────────────────────────────────────────
// Key Vault for the github-admin-token (opt-in via useKeyVault). The Container
// App reads it via a live KV reference using its system-assigned identity
// (Key Vault Secrets User, granted below). Default off keeps the inline secret.
// ────────────────────────────────────────────────────────────────────────────
resource keyVault 'Microsoft.KeyVault/vaults@2023-07-01' = if (useKeyVault) {
  name: kvName
  location: location
  tags: tags
  properties: {
    sku: { family: 'A', name: 'standard' }
    tenantId: subscription().tenantId
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 7
  }
}

// Seed the secret from the param on first deploy (if provided). Rotate by updating
// this secret directly in Key Vault — no redeploy needed (the app reads it live).
resource kvGithubToken 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = if (useKeyVault && !empty(githubAdminToken)) {
  parent: keyVault
  name: 'github-admin-token'
  properties: { value: githubAdminToken }
}

// ────────────────────────────────────────────────────────────────────────────
// Container Apps Environment + Files storage
// ────────────────────────────────────────────────────────────────────────────
resource caEnv 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${prefix}-env'
  location: location
  tags: tags
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logWorkspace.properties.customerId
        sharedKey: listKeys(logWorkspace.id, '2023-09-01').primarySharedKey
      }
    }
  }
}

resource caEnvStorage 'Microsoft.App/managedEnvironments/storages@2024-03-01' = {
  parent: caEnv
  name: '${prefix}-data-storage'
  properties: {
    azureFile: {
      accountName: storage.name
      accountKey: listKeys(storage.id, '2023-05-01').keys[0].value
      shareName: dataShare.name
      accessMode: 'ReadWrite'
    }
  }
}

// ────────────────────────────────────────────────────────────────────────────
// Container App
// ────────────────────────────────────────────────────────────────────────────
// Probe path differs by phase. Phase 1 (no auth) uses tcpSocket so the
// hello-world bootstrap image passes; phase 2 uses /health (real image).
var probesPhase1 = [
  { type: 'Liveness',  tcpSocket: { port: 3420 }, periodSeconds: 30 }
  { type: 'Readiness', tcpSocket: { port: 3420 }, periodSeconds: 10, initialDelaySeconds: 5 }
]
var probesPhase2 = [
  { type: 'Liveness',  httpGet: { path: '/health', port: 3420 }, periodSeconds: 30 }
  { type: 'Readiness', httpGet: { path: '/health', port: 3420 }, periodSeconds: 10, initialDelaySeconds: 10 }
]

// Build secrets and registry config based on mode.
var entraSecret      = enableAuth ? [ { name: 'entra-client-secret', value: entraClientSecret } ] : []
var acrPwdSecret     = useManagedIdentity ? [] : [
  { name: 'acr-pwd', value: listCredentials(acr.id, '2023-11-01-preview').passwords[0].value }
]
var storageKeySecret = useManagedIdentity ? [] : [
  { name: 'storage-account-key', value: listKeys(storage.id, '2023-05-01').keys[0].value }
]
var githubTokenSecret = useKeyVault ? [
  { name: 'github-admin-token', keyVaultUrl: 'https://${kvName}${environment().suffixes.keyvaultDns}/secrets/github-admin-token', identity: 'system' }
] : (empty(githubAdminToken) ? [] : [
  { name: 'github-admin-token', value: githubAdminToken }
])
var allSecrets = concat(entraSecret, acrPwdSecret, storageKeySecret, githubTokenSecret)

// Copilot billing-API ingestion env (all inert when their inputs are empty).
var ghTokenEnv = (useKeyVault || !empty(githubAdminToken)) ? [
  { name: 'AEUF_GITHUB_ADMIN_TOKEN', secretRef: 'github-admin-token' }
] : []
var entSlugEnv = empty(githubEnterpriseSlug) ? [] : [
  { name: 'AEUF_GITHUB_ENTERPRISE_SLUG', value: githubEnterpriseSlug }
]
var nightlyEnv = nightlySyncEnabled ? [
  { name: 'AEUF_NIGHTLY_SYNC_ENABLED', value: 'true' }
] : []
var billingExtraEnv = concat(ghTokenEnv, entSlugEnv, nightlyEnv)

var registryConfig = useManagedIdentity ? [
  { server: acr.properties.loginServer, identity: 'system' }
] : [
  {
    server: acr.properties.loginServer
    username: listCredentials(acr.id, '2023-11-01-preview').username
    passwordSecretRef: 'acr-pwd'
  }
]

resource caApp 'Microsoft.App/containerApps@2024-03-01' = {
  name: '${prefix}-app'
  location: location
  tags: tags
  // System-assigned identity is still useful for Application Insights, etc.,
  // even in Contributor mode — but we only USE it for ACR pulls in MI mode.
  identity: { type: 'SystemAssigned' }
  properties: {
    managedEnvironmentId: caEnv.id
    // No workloadProfileName: the env is Consumption-Only (no workloadProfiles
    // configured on caEnv), and ARM rejects ANY workloadProfileName here —
    // even 'Consumption' — for that environment type.
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 3420
        transport: 'auto'
        allowInsecure: false
        traffic: [ { latestRevision: true, weight: 100 } ]
      }
      registries: registryConfig
      secrets: allSecrets
    }
    template: {
      // Init container reconciles the Azure Files (SMB) mount with the main
      // container's non-root user. Container Apps mounts Azure Files via cifs;
      // the precise default of file_mode / uid varies across regions and the
      // managedEnvironments/storages api-version. Belt-and-braces: an init
      // container runs as root, chowns /data to uid 10001 and sets a permissive
      // mode, then exits before the main container (which runs as `aeuf`,
      // uid 10001 per the Dockerfile) starts. Uses a public mariner busybox
      // image because reusing `containerImage` would inherit its USER aeuf
      // directive and the chown would no-op.
      //
      // Note: if the cifs mount does not honour chown (some Azure Files SMB
      // configurations silently no-op POSIX ownership changes), the chmod
      // u+rwX fallback still makes the dir owner-writable; if the mount
      // already exposes file_mode=0777 (the common default) the whole step
      // is a defensive no-op. The real defeat case is an SMB mount with
      // restrictive defaults AND non-root container; in that scenario the
      // follow-up is either NfsAzureFile (premium SKU) or reverting USER aeuf.
      initContainers: [
        {
          name: 'init-data-perms'
          image: 'mcr.microsoft.com/cbl-mariner/busybox:2.0'
          command: [ '/bin/sh', '-c' ]
          args: [ 'chown -R 10001:10001 /data 2>/dev/null; chmod -R u+rwX,g+rwX /data 2>/dev/null; ls -la /data | head' ]
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          volumeMounts: [ { volumeName: 'data', mountPath: '/data' } ]
        }
      ]
      containers: [
        {
          name: 'aeuf'
          image: containerImage
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: concat([
            { name: 'AEUF_DB',                                value: '/data/events.duckdb' }
            { name: 'AEUF_PORT',                              value: '3420' }
            { name: 'AEUF_FORCE_ADMINS',                      value: forceAdminEmails }
            { name: 'AEUF_LICENSES_PATH',                     value: '/data/licenses.yaml' }
            // bu_role_mapping + department_to_practice tables are DB-backed
            // (in events.duckdb). Optional one-time CSV seeds via
            //   AEUF_BU_ROLE_MAPPING_SEED_CSV
            //   AEUF_DEPT_PRACTICE_SEED_CSV
            // Not set here on purpose — admin populates via the dashboard
            // (Admin → BU role mapping / Department mapping). Set one of
            // these only if you want a fresh deploy to auto-seed from a
            // CSV at the named path (the migration only seeds when the
            // corresponding table is empty, so it's a no-op on re-deploy).
            { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING',  value: appInsights.properties.ConnectionString }
          ], billingExtraEnv)
          probes: enableAuth ? probesPhase2 : probesPhase1
          volumeMounts: [ { volumeName: 'data', mountPath: '/data' } ]
        }
      ]
      volumes: [
        { name: 'data', storageType: 'AzureFile', storageName: caEnvStorage.name }
      ]
      // Load-bearing for correctness, NOT just cost:
      //   1. DuckDB single-writer constraint — concurrent writers corrupt the file.
      //   2. design_app/auth + aeuf.core.{bu_role_mapping,department_to_practice}
      //      keep per-process caches with no cross-replica invalidation. Bumping
      //      maxReplicas would let one replica edit a mapping while another
      //      keeps serving stale permissions until restart.
      // Don't bump maxReplicas without addressing both. See
      //   src/aeuf/core/bu_role_mapping.py "In-process cache" note.
      scale: { minReplicas: 1, maxReplicas: 1 }
    }
  }
}

// AcrPull role assignment — only when useManagedIdentity=true.
// In Contributor mode, the Container App authenticates to ACR via
// username/passwordSecretRef from the registries config above, so no
// role assignment is needed.
var acrPullRoleId = '7f951dda-4ed3-4680-a7ca-43fe172d538d'
resource acrPullForApp 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (useManagedIdentity) {
  scope: acr
  name: guid(acr.id, caApp.id, acrPullRoleId)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', acrPullRoleId)
    principalId: caApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// Key Vault Secrets User for the Container App identity (opt-in via useKeyVault).
// No ARM circular dependency: the app's secret block only embeds the KV URL string;
// the role (which references the app principal) is applied after the app is created,
// and the revision reads the secret at container start. If the first revision starts
// before the role propagates, restart it.
var kvSecretsUserRoleId = '4633458b-17de-408a-b874-0445c86b69e6'
resource caKvAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (useKeyVault) {
  scope: keyVault
  name: guid(keyVault.id, caApp.id, kvSecretsUserRoleId)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', kvSecretsUserRoleId)
    principalId: caApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// ────────────────────────────────────────────────────────────────────────────
// Easy Auth (only when enableAuth=true)
// ────────────────────────────────────────────────────────────────────────────
resource caAppAuth 'Microsoft.App/containerApps/authConfigs@2024-03-01' = if (enableAuth) {
  parent: caApp
  name: 'current'
  properties: {
    platform: { enabled: true }
    globalValidation: {
      unauthenticatedClientAction: 'RedirectToLoginPage'
      redirectToProvider: 'azureactivedirectory'
      // /health is the Container Apps readiness probe — must answer 200 without
      // an Entra cookie. Without this, the probe gets a 302 to the login page
      // and the revision never goes Ready. Restrict to the exact path so we
      // don't accidentally surface any unauthenticated subpath.
      excludedPaths: [ '/health' ]
    }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          openIdIssuer: 'https://login.microsoftonline.com/${entraTenantId}/v2.0'
          clientId: entraClientId
          clientSecretSettingName: 'entra-client-secret'
        }
        validation: {
          allowedAudiences: [ 'api://${entraClientId}' ]
        }
      }
    }
    login: {
      // Off: AEUF reads claims from X-MS-CLIENT-PRINCIPAL per request,
      // doesn't read back stored tokens. Enabling requires a BlobStorage
      // SAS URL setting (api-version 2024-03-01+) which we don't provision.
      tokenStore: { enabled: false }
      preserveUrlFragmentsForLogins: true
    }
  }
}

// ────────────────────────────────────────────────────────────────────────────
// Backup Container Apps Job (daily snapshot of DuckDB → blob).
// Auth model flips with useManagedIdentity:
//   - true  → managed identity + Storage Blob Data Contributor + --auth-mode login
//   - false → storage account key from a Job secret + --account-key (no role assignment)
// ────────────────────────────────────────────────────────────────────────────
var backupSecrets = useManagedIdentity ? [] : [
  { name: 'storage-account-key', value: listKeys(storage.id, '2023-05-01').keys[0].value }
]
var backupBashMI = 'set -euo pipefail; az login --identity > /dev/null; TS=$(date +%Y%m%d-%H%M%S); cp /data/events.duckdb /tmp/events-$TS.duckdb && az storage blob upload --account-name ${storage.name} --container-name ${backupContainer.name} --file /tmp/events-$TS.duckdb --name events-$TS.duckdb --auth-mode login --overwrite && echo "backup ok: events-$TS.duckdb"'
var backupBashKey = 'set -euo pipefail; TS=$(date +%Y%m%d-%H%M%S); cp /data/events.duckdb /tmp/events-$TS.duckdb && az storage blob upload --account-name ${storage.name} --container-name ${backupContainer.name} --file /tmp/events-$TS.duckdb --name events-$TS.duckdb --account-key "$STORAGE_KEY" --overwrite && echo "backup ok: events-$TS.duckdb"'
var backupEnv = useManagedIdentity ? [] : [ { name: 'STORAGE_KEY', secretRef: 'storage-account-key' } ]

resource caBackupJob 'Microsoft.App/jobs@2024-03-01' = {
  name: '${prefix}-backup'
  location: location
  tags: tags
  // Identity only useful in MI mode; harmless in key mode.
  identity: useManagedIdentity ? { type: 'SystemAssigned' } : { type: 'None' }
  properties: {
    environmentId: caEnv.id
    configuration: {
      triggerType: 'Schedule'
      replicaTimeout: 600
      scheduleTriggerConfig: {
        cronExpression: '0 18 * * *'   // 18:00 UTC = 04:00 AEST
        parallelism: 1
        replicaCompletionCount: 1
      }
      secrets: backupSecrets
    }
    template: {
      containers: [
        {
          name: 'backup'
          image: 'mcr.microsoft.com/azure-cli:latest'
          command: [ '/bin/bash', '-c' ]
          args: [ useManagedIdentity ? backupBashMI : backupBashKey ]
          env: backupEnv
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          volumeMounts: [ { volumeName: 'data', mountPath: '/data' } ]
        }
      ]
      volumes: [
        { name: 'data', storageType: 'AzureFile', storageName: caEnvStorage.name }
      ]
    }
  }
}

// Storage Blob Data Contributor — only when useManagedIdentity=true.
var blobContributorRoleId = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
resource backupJobBlobAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (useManagedIdentity) {
  scope: storage
  name: guid(storage.id, caBackupJob.id, blobContributorRoleId)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobContributorRoleId)
    principalId: caBackupJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// ────────────────────────────────────────────────────────────────────────────
// Outputs
// ────────────────────────────────────────────────────────────────────────────
output appFqdn            string = caApp.properties.configuration.ingress.fqdn
output appUrl             string = 'https://${caApp.properties.configuration.ingress.fqdn}'
output redirectUri        string = 'https://${caApp.properties.configuration.ingress.fqdn}/.auth/login/aad/callback'
output acrLoginServer     string = acr.properties.loginServer
output acrName            string = acr.name
output storageAccount     string = storage.name
output containerAppName   string = caApp.name
output enableAuthValue    bool   = enableAuth
output useManagedIdentity bool   = useManagedIdentity
