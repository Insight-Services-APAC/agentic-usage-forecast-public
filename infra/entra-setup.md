# Entra App Registration — manual setup

These steps run **once** before the first `az deployment`. Container Apps
Authentication wires to the App Registration created here; the FastAPI
middleware reads the resulting `X-MS-CLIENT-PRINCIPAL` header.

You'll need: an Entra Global Admin (or Application Admin) account, and
the FQDN you expect Container Apps to give you (or a temporary placeholder
that you patch after the first deploy).

## 1. Create the App Registration

1. Entra portal → **App Registrations** → **+ New registration**
2. Name: **AEUF Cost Forecaster**
3. Supported account types: **Accounts in this organizational directory only (Single tenant)**
4. Redirect URI: leave blank for now (we'll add it after Container Apps gives us an FQDN)
5. Register

Save the **Application (client) ID** and **Directory (tenant) ID** from the
overview page. You'll pass these as Bicep parameters.

## 2. Create a client secret

1. **Certificates & secrets** → **+ New client secret**
2. Description: `aeuf` (or your env name), expires 24 months
3. Copy the **Value** (visible only once — paste it into Key Vault now or save in a secret manager)

You'll pass this as the `entraClientSecret` Bicep parameter.

## 3. Add the three app roles

**App roles** → **+ Create app role** for each:

| Display name | Description | Allowed types | Value |
|---|---|---|---|
| AEUF Admin | Full access including the /admin page | Users/Groups | `aeuf.admin` |
| AEUF BU Owner | Scoped to one Business Unit | Users/Groups | `aeuf.bu_owner` |
| AEUF Viewer | Read-only access to all data | Users/Groups | `aeuf.viewer` |

The middleware in `design_app/auth.py` reads the `roles` claim with these exact values.

## 4. Expose an API (so the audience claim is right)

1. **Expose an API** → **Set** the Application ID URI: accept the default
   `api://<clientId>`
2. (Optional for v1) Add a scope `user_impersonation` for delegated access
   from other apps later

## 5. Patch the redirect URI after Container Apps deploys

The simplest source of the FQDN is the **phase-1 console output** — `deploy.sh
phase1` prints `App FQDN:` and `Redirect URI:` directly. If you need to fetch it
afterwards, note that `deploy.sh` names its deployments `aeuf-p1-<timestamp>` /
`aeuf-p2-<timestamp>` — there is **no** deployment named `main`, so
`-n main` will fail. Look the latest phase-1 deployment up by prefix:

```bash
RG=rg-aeuf   # or your AZURE_RESOURCE_GROUP
P1=$(az deployment group list -g "$RG" \
  --query "[?starts_with(name,'aeuf-p1')] | [0].name" -o tsv)
APP_FQDN=$(az deployment group show -g "$RG" -n "$P1" \
  --query properties.outputs.appFqdn.value -o tsv)
echo "$APP_FQDN"   # e.g. <your-app>.<random>.<region>.azurecontainerapps.io
```

Then in the App Registration → **Authentication** → **+ Add a platform** → **Web**:

- Redirect URI: `https://<APP_FQDN>/.auth/login/aad/callback`
- Front-channel logout URL: `https://<APP_FQDN>/.auth/logout`
- ID tokens: ✓ enabled
- Access tokens: ✓ enabled

## 6. Assign users to roles

1. Entra portal → **Enterprise applications** → search **AEUF Cost Forecaster**
2. **Users and groups** → **+ Add user/group**
3. For each user (or Entra group): assign one of the three roles

Group-based assignment scales better; create groups like `aeuf-admins`,
`aeuf-bu-owners`, `aeuf-viewers` and grant the role to the group.

## 7. (BU owner only) Map email → BU

For users assigned `aeuf.bu_owner`, the FastAPI middleware needs to know
which BU slug they own. Maintain `data/bu_role_mapping.csv`:

```csv
email,practice
bu-owner-1@example.com,data-and-ai
bu-owner-2@example.com,platform
```

The Admin > Users tab can edit this mapping after deploy.

---

## Verification

After the first deploy completes:

```bash
# Anonymous request should redirect to Entra login
curl -I https://$APP_FQDN/

# Look for: HTTP/2 302
# Location: https://login.microsoftonline.com/...
```

A signed-in browser session should hit `/` and land on the Overview page.
The header `X-MS-CLIENT-PRINCIPAL` is set by Container Apps before the
request reaches uvicorn — visible in App Insights traces.

## Troubleshooting

- **"AADSTS50105: User not assigned to a role"** — go to step 6 above; the
  user must be explicitly assigned. Tenant-wide access doesn't grant a role.
- **Redirect URI mismatch** — the URI in the App Registration must match
  the one Container Apps uses. Re-check both ends.
- **roles claim missing in JWT** — confirm the App Role's `Value` matches
  exactly (case-sensitive). The user must have Group/User assignment, not
  just be a member of the tenant.
