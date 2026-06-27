#!/usr/bin/env bash
# AEUF Cost Forecaster — orchestrated phased deploy.
#
# Phase 1 (`./deploy.sh phase1`):
#   - Ensures resource group exists
#   - Deploys Bicep with enableAuth=false + bootstrap image
#   - Outputs the FQDN you need to register in Entra
#
# Phase 2 (`./deploy.sh phase2`):
#   - Re-deploys Bicep with enableAuth=true
#   - Forces a new revision so the auth config + secrets re-resolve
#   - Pre-flight checks: Entra App Registration has the redirect URI configured
#
# Build/push of the real container image happens between phase 1 and phase 2 via
# GitHub Actions (push to `main`). You can also do it manually via `./deploy.sh build`.
#
# Required env (export before running):
#   AZURE_RESOURCE_GROUP     (default: rg-aeuf)
#   AEUF_ENTRA_CLIENT_ID     (Entra App Registration client ID; required for phase2)
#   AEUF_ENTRA_TENANT_ID     (Entra tenant; defaults to your az login context)
#   AEUF_ENTRA_CLIENT_SECRET (only required for phase2)
#
# Tested with: az CLI 2.55+, Bicep CLI 0.21+

set -euo pipefail

readonly RG="${AZURE_RESOURCE_GROUP:-rg-aeuf}"
readonly LOCATION="${AZURE_LOCATION:-australiaeast}"
readonly PROJECT_NAME="${PROJECT_NAME:-aeuf}"
readonly BICEP_FILE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/main.bicep"

# AEUF_USE_MANAGED_IDENTITY=true switches Container App + backup job to use
# managed identity for ACR pulls and Storage writes. Requires the deploying
# account to be Owner (or have User Access Administrator) on the RG so it can
# create role assignments. SECURE DEFAULT = true (no ACR admin password /
# storage key embedded as Container App secrets). If you only have Contributor
# (can't create role assignments), opt out with AEUF_USE_MANAGED_IDENTITY=false
# — that falls back to ACR admin user + storage key.
readonly USE_MI="${AEUF_USE_MANAGED_IDENTITY:-true}"

# Phase-1 placeholder image (real image arrives via `build` between phases).
readonly BOOTSTRAP_IMAGE='mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

# Force-admin emails (always promoted to admin regardless of Entra roles).
# Empty by default — set AEUF_FORCE_ADMINS to your bootstrap admin email(s)
# (comma-separated) before phase2, or nobody can reach the admin UI.
readonly FORCE_ADMINS="${AEUF_FORCE_ADMINS:-}"

# Environment suffix used in globally-unique storage / ACR names
# (aeuf<envName><hash>). Default 'prod' for stable existing deploys; set to
# 'dev' / 'staging' / etc. for non-prod environments.
readonly ENV_NAME="${AEUF_ENV:-prod}"

C_RESET=$'\033[0m'; C_BLUE=$'\033[1;34m'; C_GREEN=$'\033[1;32m'; C_YELLOW=$'\033[1;33m'; C_RED=$'\033[1;31m'
log()   { echo "${C_BLUE}▸${C_RESET} $*"; }
ok()    { echo "${C_GREEN}✓${C_RESET} $*"; }
warn()  { echo "${C_YELLOW}!${C_RESET} $*"; }
die()   { echo "${C_RED}✗${C_RESET} $*" >&2; exit 1; }

require_var() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then die "Required env var $name is not set."; fi
}

ensure_az_extension() {
  if ! az extension show --name containerapp >/dev/null 2>&1; then
    log "Installing 'containerapp' az extension"
    az extension add --name containerapp --upgrade --yes
  fi
}

# Backpressure gate: fail fast on any Bicep type/syntax/scope error BEFORE
# we touch Azure. `az bicep build --stdout` runs the full type-checker.
# Anything wrong here is found in seconds locally, not minutes into a deploy.
validate_bicep() {
  log "Validating Bicep template (az bicep build)…"
  local errors
  if ! errors=$(az bicep build --file "$BICEP_FILE" --stdout 2>&1 >/dev/null); then
    warn "Bicep validation FAILED:"
    echo "$errors" | sed 's/^/    /'
    die "Fix the Bicep errors above before deploying."
  fi
  ok "Bicep template compiles cleanly."
}

ensure_rg() {
  if ! az group show -n "$RG" >/dev/null 2>&1; then
    log "Creating resource group $RG in $LOCATION"
    az group create -n "$RG" -l "$LOCATION" --tags project="$PROJECT_NAME" -o none
    ok "Created $RG"
  fi
}

phase1() {
  ensure_az_extension
  validate_bicep
  ensure_rg

  log "envName: $ENV_NAME (override via AEUF_ENV)"
  log "Deploying phase 1 (no auth, bootstrap image, tcpSocket probe)…"
  local stamp; stamp="aeuf-p1-$(date +%Y%m%d-%H%M%S)"

  az deployment group create \
    --resource-group "$RG" \
    --name "$stamp" \
    --template-file "$BICEP_FILE" \
    --parameters \
      projectName="$PROJECT_NAME" \
      location="$LOCATION" \
      containerImage="$BOOTSTRAP_IMAGE" \
      enableAuth=false \
      forceAdminEmails="$FORCE_ADMINS" \
      useManagedIdentity="$USE_MI" \
      envName="$ENV_NAME" \
    --output none

  local fqdn acr_name
  fqdn=$(az deployment group show -g "$RG" -n "$stamp" --query properties.outputs.appFqdn.value -o tsv)
  acr_name=$(az deployment group show -g "$RG" -n "$stamp" --query properties.outputs.acrName.value -o tsv)
  ok "Phase 1 deployed."
  echo
  echo "  ${C_GREEN}App FQDN:${C_RESET}     https://${fqdn}/"
  echo "  ${C_GREEN}Redirect URI:${C_RESET} https://${fqdn}/.auth/login/aad/callback"
  echo "  ${C_GREEN}ACR name:${C_RESET}     ${acr_name}"
  echo

  cat <<EOF
${C_YELLOW}NEXT — manual steps before phase 2:${C_RESET}

  1. Register the redirect URI in your Entra App Registration:
       Entra Portal → App Registrations → AEUF Cost Forecaster
       → Authentication → + Add a platform → Web
       → Redirect URI: https://${fqdn}/.auth/login/aad/callback
       → Tick: ID tokens, Access tokens
       → Save

  2. Assign yourself the AEUF Admin role:
       Entra Portal → Enterprise applications → AEUF Cost Forecaster
       → Users and groups → + Add user/group
       → Pick yourself, role: AEUF Admin
       (If AEUF_FORCE_ADMINS is set, those emails are also force-promoted to
       admin in code, so this is belt-and-braces.)

  3. Build + push the real container image:
       gh workflow run deploy.yml --ref main
     (or run './deploy.sh build' to do it locally)

  4. Run phase 2:
       export AEUF_ENTRA_CLIENT_ID=<from-app-registration>
       export AEUF_ENTRA_CLIENT_SECRET=<from-app-registration-secrets>
       ./deploy.sh phase2
EOF
}

phase2() {
  require_var AEUF_ENTRA_CLIENT_ID
  require_var AEUF_ENTRA_CLIENT_SECRET
  ensure_az_extension
  validate_bicep

  # Pre-flight: confirm Entra has the redirect URI registered for OUR FQDN.
  local fqdn
  fqdn=$(az containerapp show -g "$RG" -n "${PROJECT_NAME}-app" --query properties.configuration.ingress.fqdn -o tsv)
  if [[ -z "$fqdn" ]]; then die "Container App not found — run phase1 first."; fi
  local expected="https://${fqdn}/.auth/login/aad/callback"
  log "Pre-flight: checking Entra App Registration $AEUF_ENTRA_CLIENT_ID has redirect URI $expected"
  local registered
  registered=$(az ad app show --id "$AEUF_ENTRA_CLIENT_ID" --query "web.redirectUris" -o tsv 2>/dev/null || true)
  if ! grep -q "$expected" <<<"$registered"; then
    warn "Redirect URI '$expected' not found in App Registration's web.redirectUris."
    warn "Currently registered:"
    echo "$registered" | sed 's/^/    /'
    read -rp "Continue anyway? [y/N] " ans
    [[ "$ans" =~ ^[Yy]$ ]] || die "Aborting. Patch the App Registration first."
  else
    ok "Redirect URI confirmed."
  fi

  # Use the currently-deployed image (don't override with bootstrap).
  local current_image
  current_image=$(az containerapp show -g "$RG" -n "${PROJECT_NAME}-app" --query "properties.template.containers[0].image" -o tsv)
  if [[ "$current_image" == "$BOOTSTRAP_IMAGE" ]]; then
    warn "Container is still on the bootstrap image. Did you push the real image?"
    warn "  Run: ./deploy.sh build   (or trigger the GitHub Actions deploy workflow)"
    read -rp "Continue with bootstrap image anyway? [y/N] " ans
    [[ "$ans" =~ ^[Yy]$ ]] || die "Aborting. Push the real image first."
  fi
  log "Using current container image: $current_image"
  log "envName: $ENV_NAME (override via AEUF_ENV)"

  log "Deploying phase 2 (Easy Auth enabled, /health probe, image preserved)…"
  local stamp; stamp="aeuf-p2-$(date +%Y%m%d-%H%M%S)"

  az deployment group create \
    --resource-group "$RG" \
    --name "$stamp" \
    --template-file "$BICEP_FILE" \
    --parameters \
      projectName="$PROJECT_NAME" \
      location="$LOCATION" \
      containerImage="$current_image" \
      enableAuth=true \
      entraClientId="$AEUF_ENTRA_CLIENT_ID" \
      entraTenantId="${AEUF_ENTRA_TENANT_ID:-$(az account show --query tenantId -o tsv)}" \
      entraClientSecret="$AEUF_ENTRA_CLIENT_SECRET" \
      forceAdminEmails="$FORCE_ADMINS" \
      useManagedIdentity="$USE_MI" \
      envName="$ENV_NAME" \
    --output none

  ok "Phase 2 deployed."

  # Force a new revision so the entra-client-secret + auth config re-resolve.
  log "Forcing a new revision to re-resolve secrets…"
  az containerapp revision copy -g "$RG" -n "${PROJECT_NAME}-app" -o none
  local new_revision
  new_revision=$(az containerapp revision list -g "$RG" -n "${PROJECT_NAME}-app" \
    --query "sort_by([], &properties.createdTime)[-1].name" -o tsv)
  ok "New revision: $new_revision"

  log "Waiting for revision to be Healthy…"
  for _ in {1..60}; do
    local state
    state=$(az containerapp revision show -g "$RG" -n "${PROJECT_NAME}-app" \
      --revision "$new_revision" --query "properties.healthState" -o tsv 2>/dev/null || echo "Unknown")
    echo "  health: $state"
    if [[ "$state" == "Healthy" ]]; then break; fi
    if [[ "$state" == "Unhealthy" ]]; then
      warn "Revision unhealthy. Logs:"
      az containerapp logs show -g "$RG" -n "${PROJECT_NAME}-app" --revision "$new_revision" --tail 50
      die "Phase 2 revision did not become healthy."
    fi
    sleep 5
  done

  echo
  ok "Done. Open https://${fqdn}/ to sign in."
}

build() {
  local acr_name
  acr_name=$(az acr list -g "$RG" --query "[?starts_with(name,'${PROJECT_NAME}prod')].name | [0]" -o tsv)
  [[ -z "$acr_name" ]] && die "ACR not found in $RG. Run phase1 first."
  local tag; tag=$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d-%H%M%S)
  log "Building image for $acr_name with tag $tag (server-side via ACR Tasks)"
  az acr build --registry "$acr_name" --image "${PROJECT_NAME}:${tag}" --image "${PROJECT_NAME}:latest" "$(cd "$(dirname "$BICEP_FILE")/.." && pwd)"
  log "Updating Container App to ${PROJECT_NAME}:${tag}…"
  az containerapp update -g "$RG" -n "${PROJECT_NAME}-app" \
    --image "${acr_name}.azurecr.io/${PROJECT_NAME}:${tag}" --output none
  ok "Image deployed: ${acr_name}.azurecr.io/${PROJECT_NAME}:${tag}"
}

preflight() {
  ensure_az_extension
  log "Checking your account's permissions on $RG"

  local me
  me=$(az ad signed-in-user show --query "userPrincipalName" -o tsv 2>/dev/null \
       || az account show --query "user.name" -o tsv)
  echo "  Identity: $me"

  if ! az group show -n "$RG" >/dev/null 2>&1; then
    warn "Resource group $RG does not exist yet."
    log "Will be created on first deploy. Checking subscription-level perms instead…"
    local sub_scope
    sub_scope="/subscriptions/$(az account show --query id -o tsv)"
    az role assignment list --assignee "$me" --scope "$sub_scope" \
      --query "[].{role:roleDefinitionName, scope:scope}" -o tsv | sed 's/^/    /'
  else
    log "Roles on $RG:"
    az role assignment list --assignee "$me" -g "$RG" --include-inherited \
      --query "[].{role:roleDefinitionName, scope:scope}" -o tsv | sed 's/^/    /'
  fi

  echo
  log "Checking if you can create role assignments…"
  local has_uaa=false
  if az role assignment list --assignee "$me" -g "$RG" --include-inherited \
       --query "[?roleDefinitionName=='Owner' || roleDefinitionName=='User Access Administrator'] | length(@)" -o tsv 2>/dev/null | grep -qE '^[1-9]'; then
    has_uaa=true
  elif az role assignment list --assignee "$me" \
       --scope "/subscriptions/$(az account show --query id -o tsv)" \
       --query "[?roleDefinitionName=='Owner' || roleDefinitionName=='User Access Administrator'] | length(@)" -o tsv 2>/dev/null | grep -qE '^[1-9]'; then
    has_uaa=true
  fi

  if $has_uaa; then
    ok "You have Owner or User Access Administrator → CAN create role assignments."
    echo
    echo "    Recommended mode:  AEUF_USE_MANAGED_IDENTITY=true"
    echo "    What that gives:   ACR pull via Managed Identity (no admin user)"
    echo "                       Storage backup via Managed Identity (no account key)"
    echo "                       Better security posture."
  else
    warn "You appear to have only Contributor (no role-assignment perms)."
    echo
    echo "    Recommended mode:  AEUF_USE_MANAGED_IDENTITY=false  (default)"
    echo "    What that gives:   ACR pull via admin username + password (in Container App secret)"
    echo "                       Storage backup via account key (in Job secret)"
    echo "                       Zero role assignments — works with plain Contributor."
    echo
    echo "    To rotate to managed-identity mode later (after IT grants Owner/UAA):"
    echo "        export AEUF_USE_MANAGED_IDENTITY=true"
    echo "        ./deploy.sh phase2     # re-deploys with new mode"
  fi
}

destroy() {
  warn "This will delete the entire resource group $RG and ALL data + backups."
  read -rp "Type the resource group name to confirm: " ans
  [[ "$ans" == "$RG" ]] || die "Confirmation mismatch — aborting."
  az group delete -n "$RG" --yes --no-wait
  ok "Delete in progress. Use 'az group show -n $RG' to monitor."
}

usage() {
  cat <<EOF
Usage: $(basename "$0") <command>

Commands:
  preflight Inspect your RBAC on the target RG; recommend Contributor vs MI mode
  phase1    Initial infra deploy (no auth, bootstrap image)
  build     Build + push the real image via ACR Tasks (server-side, no local Docker needed)
  phase2    Enable Easy Auth (run AFTER patching Entra App Reg with the FQDN)
  destroy   Delete the resource group (interactive confirmation)
  help      Show this help

Environment:
  AZURE_RESOURCE_GROUP     (default: rg-aeuf)
  AZURE_LOCATION           (default: australiaeast)
  PROJECT_NAME             (default: aeuf)
  AEUF_FORCE_ADMINS        bootstrap admin email(s), comma-separated (set before phase2)
  AEUF_ENV                 prod | dev | staging | test | sbx (default: prod).
                             Drives the env suffix in storage / ACR names
                             (aeuf<envName><hash>). Bicep @allowed-gated.
  AEUF_USE_MANAGED_IDENTITY  true | false (default false → ACR admin user + storage key,
                             works with plain Contributor on the RG)
  AEUF_ENTRA_CLIENT_ID     (required for phase2)
  AEUF_ENTRA_TENANT_ID     (defaults to current az tenant)
  AEUF_ENTRA_CLIENT_SECRET (required for phase2)
EOF
}

case "${1:-help}" in
  preflight) preflight ;;
  phase1)    phase1 ;;
  phase2)    phase2 ;;
  build)     build ;;
  destroy)   destroy ;;
  help|-h|--help) usage ;;
  *) usage; exit 1 ;;
esac
