#!/usr/bin/env bash
# One-time Google Cloud setup for the Cloud Run demo. Read docs/deploy-gcp.md first.
#
#   PROJECT_ID=my-demo-project GITHUB_REPO=owner/support-desk-agent ./deploy/gcp-setup.sh
#
# Creates: an Artifact Registry repository (with a cleanup policy), a deploy and a runtime service
# account, a Workload Identity pool for GitHub Actions, and the Gemini key secret. Safe to re-run:
# steps that already exist are skipped.
set -euo pipefail

: "${PROJECT_ID:?set PROJECT_ID}"
: "${GITHUB_REPO:?set GITHUB_REPO, e.g. owner/support-desk-agent}"
REGION="${REGION:-europe-west1}"
REPOSITORY=support-desk
POOL=github
PROVIDER=github-actions
DEPLOYER="deployer@${PROJECT_ID}.iam.gserviceaccount.com"
RUNTIME="support-desk-runtime@${PROJECT_ID}.iam.gserviceaccount.com"
exists() { "$@" >/dev/null 2>&1; }

gcloud config set project "$PROJECT_ID" >/dev/null
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format 'value(projectNumber)')

echo "==> Enabling APIs"
gcloud services enable run.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com \
  iamcredentials.googleapis.com sts.googleapis.com

echo "==> Artifact Registry repository (keeps the 2 newest images; the free tier is 0.5 GB)"
exists gcloud artifacts repositories describe "$REPOSITORY" --location "$REGION" ||
  gcloud artifacts repositories create "$REPOSITORY" --repository-format docker --location "$REGION"
gcloud artifacts repositories set-cleanup-policies "$REPOSITORY" --location "$REGION" \
  --policy "$(dirname "$0")/cleanup-policy.json" --no-dry-run

echo "==> Service accounts"
exists gcloud iam service-accounts describe "$DEPLOYER" ||
  gcloud iam service-accounts create deployer --display-name "GitHub Actions deployer"
exists gcloud iam service-accounts describe "$RUNTIME" ||
  gcloud iam service-accounts create support-desk-runtime --display-name "Support desk agent (runtime)"
for role in roles/run.admin roles/artifactregistry.writer; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$DEPLOYER" --role "$role" \
    --condition None >/dev/null
done
# The deployer may deploy services that run as the runtime account, and nothing else.
gcloud iam service-accounts add-iam-policy-binding "$RUNTIME" --member "serviceAccount:$DEPLOYER" \
  --role roles/iam.serviceAccountUser >/dev/null

echo "==> Workload Identity Federation for $GITHUB_REPO (no keys stored in GitHub)"
exists gcloud iam workload-identity-pools describe "$POOL" --location global ||
  gcloud iam workload-identity-pools create "$POOL" --location global --display-name "GitHub Actions"
exists gcloud iam workload-identity-pools providers describe "$PROVIDER" --workload-identity-pool "$POOL" --location global ||
  gcloud iam workload-identity-pools providers create-oidc "$PROVIDER" \
    --location global --workload-identity-pool "$POOL" \
    --issuer-uri "https://token.actions.githubusercontent.com" \
    --attribute-mapping "google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
    --attribute-condition "assertion.repository == '${GITHUB_REPO}' && assertion.ref == 'refs/heads/main'"
gcloud iam service-accounts add-iam-policy-binding "$DEPLOYER" --role roles/iam.workloadIdentityUser \
  --member "principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/attribute.repository/${GITHUB_REPO}" \
  >/dev/null

echo "==> Secrets (only the runtime account can read them)"
add_secret() {
  local name=$1 prompt=$2
  if exists gcloud secrets describe "$name"; then
    echo "    $name exists; add a version with: gcloud secrets versions add $name --data-file=-"
  else
    read -rsp "    $prompt: " value && echo
    printf '%s' "$value" | gcloud secrets create "$name" --replication-policy automatic --data-file=-
  fi
  gcloud secrets add-iam-policy-binding "$name" --member "serviceAccount:$RUNTIME" \
    --role roles/secretmanager.secretAccessor >/dev/null
}
add_secret gemini-api-key "Gemini API key (from a project WITHOUT billing, see docs/deploy-gcp.md)"
if [ "${WITH_LANGFUSE:-false}" = "true" ]; then
  add_secret langfuse-public-key "Langfuse public key"
  add_secret langfuse-secret-key "Langfuse secret key"
fi

cat <<EOT

Done. Add these as GitHub repository *variables* (Settings > Secrets and variables > Actions > Variables):

  GCP_PROJECT_ID                  $PROJECT_ID
  GCP_REGION                      $REGION
  GCP_WORKLOAD_IDENTITY_PROVIDER  projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/providers/${PROVIDER}
  GCP_DEPLOY_SERVICE_ACCOUNT      $DEPLOYER
  GCP_RUNTIME_SERVICE_ACCOUNT     $RUNTIME
  ENABLE_LANGFUSE                 ${WITH_LANGFUSE:-false}

None of these are secrets. Then push to main, or run the "Deploy to Cloud Run" workflow by hand.
EOT
