# Support

AEUF is open-source software provided **as-is and unsupported**, under the MIT
License (see [`LICENSE`](LICENSE)). Please read this before deploying it —
especially before connecting it to your GitHub enterprise.

## What you get

- **Best-effort community support** via GitHub Issues. Bug reports, questions,
  and pull requests are welcome and reviewed when maintainers have time.
- The source, documentation ([`README.md`](README.md), [`AGENTS.md`](AGENTS.md),
  [`docs/`](docs/)), and a synthetic demo dataset so you can evaluate it.

## What you do NOT get

- **No SLA, no guaranteed response time, no production support, no warranty,
  and no liability** of any kind (the MIT disclaimer is the controlling legal
  text). There is no commercial support offering.
- No guarantee that any figure the tool produces is correct or fit for any
  purpose.

## Your responsibilities before relying on it

By deploying AEUF you accept that **you must validate that it fits your needs**:

1. **Validate the numbers.** AEUF *reconstructs and estimates* costs and bills
   from vendor exports and a pricebook. Reconcile its output against your actual
   vendor invoices before using it for any decision. Cost views are clearly
   labelled (inference / billed / normalised) precisely because they differ.
2. **Own the GitHub integration.** The optional Copilot billing-API ingestion
   uses a **classic personal access token with broad scopes**
   (`manage_billing:enterprise`, and `admin:org` / `read:enterprise` for the
   identity sync). You are responsible for:
   - understanding and accepting what those scopes grant against *your* enterprise;
   - issuing the token at the minimum scope that works for you;
   - storing it securely (Key Vault / secret store — never in the repo) and
     rotating it;
   - the accuracy and completeness of the data the integration pulls.
   The CSV-upload path needs no token and is the lower-privilege option.
3. **Own your deployment.** Authentication (Entra Easy Auth), network exposure,
   data residency, and access control are your configuration. See
   [`docs/DEPLOY-AZURE.md`](docs/DEPLOY-AZURE.md) and
   [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

## Reporting a vulnerability

Do **not** open a public issue for security problems — see
[`SECURITY.md`](SECURITY.md) for private reporting.
