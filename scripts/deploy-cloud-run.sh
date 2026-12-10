#!/usr/bin/env bash
# Build, push, and deploy only when the operator explicitly supplies --apply.
set -euo pipefail
if [[ ${1:-} != "" && ${1:-} != "--apply" ]]; then
  echo "Usage: bash scripts/deploy-cloud-run.sh [--apply]" >&2; exit 2
fi
if [[ ${1:-} != "--apply" ]]; then
  cat <<'PLAN'
Plan only. See docs/cloud-run.md for the cost estimate and approval checkpoint.
Builds the image locally, pushes it to us-central1 Artifact Registry, and deploys
the public storefront to Cloud Run with request billing, min 0, max 1, and
container concurrency 1. Gemini is off unless explicitly selected.
PLAN
  exit 0
fi
: "${PROJECT_ID:?Set the dedicated GCP project ID}"
: "${PHOTO_BUCKET:?Set the private product photo bucket name}"
: "${OWNER_SECRET_VERSION:?Set the numeric owner secret version}"
[[ "$OWNER_SECRET_VERSION" =~ ^[1-9][0-9]*$ ]] || { echo "Pin a numeric owner secret version." >&2; exit 2; }
region=us-central1
service=kirana
provider=${KIRANA_NLU_PROVIDER:-fallback}
case "$provider" in fallback|gemini) ;; *) echo "Use fallback or gemini on Cloud Run." >&2; exit 2 ;; esac
secret_refs="KIRANA_OWNER_TOKEN=kirana-owner-token:$OWNER_SECRET_VERSION"
variables="KIRANA_BACKEND=firestore,GOOGLE_CLOUD_PROJECT=$PROJECT_ID,KIRANA_PHOTO_BUCKET=$PHOTO_BUCKET,KIRANA_NLU_PROVIDER=$provider"
if [[ "$provider" == gemini ]]; then
  : "${GEMINI_SECRET_VERSION:?Set the numeric Gemini secret version}"
  [[ "$GEMINI_SECRET_VERSION" =~ ^[1-9][0-9]*$ ]] || { echo "Pin a numeric Gemini secret version." >&2; exit 2; }
  limit=${KIRANA_GEMINI_DAILY_LIMIT:-25}
  [[ "$limit" =~ ^([0-9]|1[0-9]|2[0-5])$ ]] || { echo "Use a Gemini daily limit from 0 to 25." >&2; exit 2; }
  secret_refs+=",GEMINI_API_KEY=kirana-gemini-key:$GEMINI_SECRET_VERSION"
  variables+=",GEMINI_MODEL=gemini-3.1-flash-lite,KIRANA_GEMINI_DAILY_LIMIT=$limit"
fi

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
tag=${IMAGE_TAG:-$(git -C "$root" rev-parse --short HEAD)-$(date -u +%Y%m%d%H%M%S)}
registry="$region-docker.pkg.dev"
image="$registry/$PROJECT_ID/kirana/app:$tag"
gcloud auth configure-docker "$registry" --quiet
bash "$root/scripts/build-cloud-image.sh" "$image"
docker push "$image"
gcloud run deploy "$service" --image "$image" --region "$region" --project "$PROJECT_ID" \
  --service-account="kirana-runtime@$PROJECT_ID.iam.gserviceaccount.com" --allow-unauthenticated \
  --cpu=1 --memory=768Mi --concurrency=1 --min=0 --max=1 --min-instances=0 --max-instances=1 \
  --cpu-throttling --no-cpu-boost --timeout=60s --port=8080 \
  --set-env-vars="$variables" --set-secrets="$secret_refs"
