#!/usr/bin/env bash
# Print the plan unless the operator explicitly requests resource creation.
set -euo pipefail
if [[ ${1:-} != "" && ${1:-} != "--apply" ]]; then
  echo "Usage: bash scripts/bootstrap-gcp.sh [--apply]" >&2; exit 2
fi
if [[ ${1:-} != "--apply" ]]; then
  cat <<'PLAN'
Plan only. See docs/cloud-run.md for the cost estimate and approval checkpoint.
Creates a regional Artifact Registry repository, a Firestore Native database,
a private Standard Storage bucket, a runtime service account, and metadata for
the owner secret. With KIRANA_NLU_PROVIDER=gemini it also creates Gemini secret
metadata. It does not create a Cloud Run service or add any secret values.
PLAN
  exit 0
fi
: "${PROJECT_ID:?Set the dedicated GCP project ID}"
: "${PHOTO_BUCKET:?Set a globally unique bucket name}"
region=us-central1
repository=kirana
account_id=kirana-runtime
runtime_account="$account_id@$PROJECT_ID.iam.gserviceaccount.com"

gcloud services enable run.googleapis.com cloudbuild.googleapis.com firestore.googleapis.com storage.googleapis.com \
  artifactregistry.googleapis.com secretmanager.googleapis.com iam.googleapis.com --project "$PROJECT_ID"
gcloud artifacts repositories create "$repository" --repository-format=docker --location="$region" --project "$PROJECT_ID"
gcloud firestore databases create --database='(default)' --location="$region" --type=firestore-native --project "$PROJECT_ID"
gcloud storage buckets create "gs://$PHOTO_BUCKET" --location="$region" \
  --default-storage-class=STANDARD --uniform-bucket-level-access --public-access-prevention --project "$PROJECT_ID"
gcloud iam service-accounts create "$account_id" --display-name="Kirana runtime" --project "$PROJECT_ID"
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$runtime_account" --role=roles/datastore.user
gcloud storage buckets add-iam-policy-binding "gs://$PHOTO_BUCKET" \
  --member="serviceAccount:$runtime_account" --role=roles/storage.objectUser --project "$PROJECT_ID"

secrets=(kirana-owner-token)
if [[ ${KIRANA_NLU_PROVIDER:-fallback} == gemini ]]; then
  secrets+=(kirana-gemini-key)
fi
for secret in "${secrets[@]}"; do
  gcloud secrets create "$secret" --replication-policy=user-managed --locations="$region" --project "$PROJECT_ID"
  gcloud secrets add-iam-policy-binding "$secret" --member="serviceAccount:$runtime_account" \
    --role=roles/secretmanager.secretAccessor --project "$PROJECT_ID"
done
