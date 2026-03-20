# Deploying to Google Cloud for €0

The demo runs on Cloud Run with the Gemini API free tier. This page is the setup, and the guard
rails that keep the bill at zero. Prices and limits were checked in December 2026; check the linked
pages again before you rely on them.

## What it uses, and what it costs

| Service | Free allowance | This project's use |
|---|---|---|
| [Gemini API](https://ai.google.dev/gemini-api/docs/rate-limits) via an AI Studio key | Free tier, no card. Small daily request limits per model, shown in [AI Studio](https://aistudio.google.com/rate-limit) | 1 to 4 model calls per customer message. The app stops at `SUPPORTDESK_DAILY_LLM_CALL_BUDGET` |
| [Cloud Run](https://cloud.google.com/run/pricing) (request-based billing) | 2 million requests, 180,000 vCPU-seconds and 360,000 GiB-seconds a month per billing account | 1 instance at most, scales to zero, CPU only while a request runs |
| [Artifact Registry](https://cloud.google.com/artifact-registry/pricing) | 0.5 GB of storage a month per billing account | A cleanup policy keeps the 2 newest images |
| [Secret Manager](https://cloud.google.com/secret-manager/pricing) | 6 active secret versions and 10,000 access operations a month | 1 to 3 secrets, read when an instance starts |
| GitHub Actions | Free minutes for the repository | Builds the image. Cloud Build is not used, because it is billed separately |
| [Langfuse Cloud Hobby](https://langfuse.com/pricing) (optional) | 50,000 units a month, 30-day retention, no card | One trace per customer message |

**Vertex AI is not used.** It is billed per token from the first request (apart from the trial
credit for new accounts). The free Gemini API serves the same models for a demo of this size.

## Two projects, on purpose

Cloud Run needs a billing account with a card, even when you stay inside the free tier. The Gemini
API, on the other hand, moves a project to the paid tier when it is linked to a billing account
([billing docs](https://ai.google.dev/gemini-api/docs/billing): "unlink a project from its billing
account to return to the free tier"). So keep them apart:

1. **`<name>-gemini`**, no billing account. Create the API key here in
   [AI Studio](https://aistudio.google.com/apikey).
2. **`<name>-demo`**, linked to your billing account. Cloud Run, Artifact Registry and Secret
   Manager live here. The Gemini key is stored as a secret in this project.

## Guard rails against surprise charges

A budget alert only sends an email; **it does not stop charges**. The protection is in the
configuration:

- `--max-instances 1` and `--min-instances 0`: there is never more than one instance, and none
  while nobody uses the demo.
- `--cpu-throttling` (request-based billing): CPU is billed only while a request is being handled.
- `--memory 512Mi`, `--timeout 60`, `--concurrency 20`.
- The app limits each client to 15 messages per 10 minutes and the whole demo to a daily number
  of model calls, and rejects messages over 2,000 characters.
- The image registry keeps only the two newest images.

Still, set a budget alert so you hear about anything unexpected:

1. Console > Billing > Budgets & alerts > Create budget.
2. Scope: the `<name>-demo` project. Amount: €1. Alerts at 50%, 90% and 100% of actual spend.
3. Check "Email alerts to billing admins and users".

If you ever want a hard stop, Google documents a pattern where a budget notification triggers a
function that unlinks billing ([cap costs with notifications](https://docs.cloud.google.com/billing/docs/how-to/disable-billing-with-notifications)).
It is not part of this setup, because it shuts the whole project down.

## Setup, once

Prerequisites: the [gcloud CLI](https://cloud.google.com/sdk/docs/install), signed in with
`gcloud auth login`, and the two projects above.

```bash
PROJECT_ID=<name>-demo GITHUB_REPO=daniyalmalik10/support-desk-agent ./deploy/gcp-setup.sh
# with Langfuse tracing as well:
WITH_LANGFUSE=true PROJECT_ID=<name>-demo GITHUB_REPO=daniyalmalik10/support-desk-agent ./deploy/gcp-setup.sh
```

The script enables the APIs, creates the image repository with its cleanup policy, a deployer and
a runtime service account, the Workload Identity pool that lets GitHub Actions deploy without a
stored key (only from `main` of this repository), and the secrets. It prints the repository
variables to add in GitHub under Settings > Secrets and variables > Actions > **Variables**.

After that, every push to `main` builds the image on GitHub, pushes it, deploys it and checks
`/api/health`. Without the variables, the deploy workflow is skipped with a warning.

## Region

`europe-west1` (Belgium) is the default: it is in Google's lowest price tier, which the free tier is
based on, and close to Germany. `europe-west3` (Frankfurt) works too but costs more beyond the free
tier. Change it with the `GCP_REGION` variable.

## Taking the demo down

```bash
gcloud run services delete support-desk-agent --region europe-west1
gcloud artifacts repositories delete support-desk --location europe-west1
```
