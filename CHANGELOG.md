# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-06-26 — Initial public release

First public, MIT-licensed release of AEUF (Agentic Engineering Usage &
Forecast): ingest, normalise, analyse, and forecast the cost of agentic
development tools across vendors.

### Added

- **Multi-vendor ingestion.** GitHub Copilot enterprise billing CSV exports
  ("Premium Request Usage Report") and Claude Code (`ccusage`) JSON, each
  normalised through a dedicated adapter.
- **Canonical event schema.** A single vendor-agnostic event row that both
  adapters target, stored in DuckDB.
- **Pricebook.** A LiteLLM-derived `(vendor, model, date) → rates` table for
  per-token inference costing, kept separate from the actual bill.
- **Cross-vendor identity.** Collapses the same person across Copilot and Claude
  Code into one canonical user via GitHub SAML SSO mappings
  (`login → email`), so usage and cost attribute to a single identity.
- **Current vs usage-based billing reconciliation.** Computes the actual bill
  under both the subscription/seat model (valid until the 2026-06-01 transition)
  and the usage-based AI-credit model (org-pooled allowance, day-prorated across
  the transition and the 2026-09-01 pool-tier change), reconciled to vendor
  invoices.
- **Business-unit attribution.** Practice/BU taxonomy with Entra department →
  practice mapping and email → practice role mapping, so cost rolls up by
  business unit, with `bu_owner` RBAC scoping.
- **Forecaster.** Tool-mix + projection model that re-anchors on the last
  complete month and projects the bill with observation-based optimisations and
  tool-by-tool caps.
- **Azure Container Apps deployment.** Phased Bicep deploy (`infra/deploy.sh`)
  with Microsoft Entra ID SSO ("Easy Auth"), three app roles
  (`aeuf.admin` / `aeuf.bu_owner` / `aeuf.viewer`), optional managed-identity and
  Key Vault modes, an in-process nightly Copilot billing sync, and a GitHub
  Actions OIDC deploy workflow.

[0.1.0]: https://github.com/your-org/aeuf/releases/tag/v0.1.0
