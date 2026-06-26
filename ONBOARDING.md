# Configuring AEUF for your organisation

This guide covers what to set up after cloning AEUF so it reflects **your**
organisation's seats, rates, business units, and data sources. It's deliberately
short and skimmable — for the full reference, see:

- [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) — every environment variable and config file.
- [`docs/DEPLOY-AZURE.md`](docs/DEPLOY-AZURE.md) — deploying to your own Azure subscription.

To try AEUF first with synthetic demo data (no configuration required), run
`./scripts/run-local.sh` and open <http://localhost:3420/>. The script seeds a
demo database and serves with auth bypassed for local evaluation only. Once
you've seen it working, come back here to wire in your own numbers.

---

## 1) Seat counts and rates — `data/licenses.yaml`

This file drives the two billing views the dashboard shows side by side:
**current** (subscription/seat) and **usage-based**. Edit it (or use the
**Admin → Licences** UI) so the figures match your invoices.

For GitHub Copilot, set:

- `monthly_fee_per_seat_usd` — your negotiated per-seat price.
- `licence_count` — your enterprise's Copilot seat count (or `null` to
  auto-detect from active seats). The pooled AI-credit allowance is
  `licence_count × pool_per_seat`, so this directly affects overage.
- `consumed_aics_override` (and per-month `periods:` overrides) — paste the
  official "consumed AI credits" number from GitHub's billing calculator when
  their billing engine filters rows the raw export can't replicate, so the
  bill matches the invoice exactly.

Claude Code has its own `vendors.claude-code` block with the same shape. The
shipped values are **examples** — replace seat counts and rates with your own.

## 2) Business-unit taxonomy — `data/practices.csv` + `data/department_to_practice.csv`

AEUF groups users into business units ("practices") so cost can be attributed
per team.

- `data/practices.csv` — your business units: `name`, `display_name`, `colour`,
  `owner_name`. Replace the sample rows with your own org chart.
- `data/department_to_practice.csv` — maps a person's HR/directory
  `department` string to a practice slug. This is what the optional Microsoft
  Graph sync (below) uses to auto-assign users. Add a row for each department
  name your directory emits.

Both are plain CSV and admin-editable — no code change needed to extend them.
Users without a practice can also be mapped manually via **Admin → Users**.

## 3) Bootstrap admin — `AEUF_FORCE_ADMINS`

Emails listed in `AEUF_FORCE_ADMINS` (comma-separated) are always promoted to
admin, regardless of directory role assignment — this avoids the "I can't get
into my own app" trap on first deploy. It is **empty by default**; set it to
your bootstrap admin email before your first deploy, e.g.:

```
AEUF_FORCE_ADMINS=admin@your-org.com
```

In a deployed environment this is set via the deploy script / pipeline (see
[`docs/DEPLOY-AZURE.md`](docs/DEPLOY-AZURE.md)). For local evaluation,
`./scripts/run-local.sh` already treats you as admin.

## 4) Copilot usage data — CSV upload (primary) or the billing API (optional)

GitHub Copilot is the primary supported vendor. Two ways to get its data in:

- **CSV upload (primary).** Export your Copilot premium-request usage report
  and drop the CSV on the **Upload** page. This is the recommended path and
  needs no tokens.
- **GitHub billing API (optional).** For automated ingestion, set
  `AEUF_GITHUB_ENTERPRISE_SLUG` to your enterprise slug (e.g. `your-enterprise`)
  and provide a classic PAT with the `manage_billing:enterprise` scope (in
  `AEUF_GITHUB_ADMIN_TOKEN`). The PAT should be owned by a billing-manager
  service account and SSO-authorised for the enterprise.

Claude Code is also supported: upload a `ccusage --json` export on the Upload
page (admin can bulk-upload; individuals can upload their own usage).

## 5) Cross-vendor identity — GitHub SAML sync (+ optional Graph practice sync)

Copilot rows are keyed by GitHub login; Claude rows are keyed by email. To
collapse the same person across both vendors into one row, sync their SSO email
from GitHub:

- **GitHub SAML identity sync** (**Admin → Identity sync**). Provide a PAT:
  - **Enterprise** scope — PAT with `read:enterprise`.
  - **Org** scope — PAT with `admin:org`.
  This writes each login's SSO email so the `unified_user_costs` view links
  Copilot and Claude usage for one person, even across multiple orgs.
- **Microsoft Graph practice sync (optional).** Reads each user's `department`
  from Microsoft Graph and stamps the matched practice (via
  `data/department_to_practice.csv`) onto their record. Uses the
  client-credentials flow against your app registration and requires the
  `User.Read.All` (Application) permission with tenant admin consent.

---

Once these five are configured, the dashboard reflects your organisation's real
seats, rates, teams, and usage. See [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md)
for the complete env/config reference and [`docs/DEPLOY-AZURE.md`](docs/DEPLOY-AZURE.md)
to deploy to your own Azure.
