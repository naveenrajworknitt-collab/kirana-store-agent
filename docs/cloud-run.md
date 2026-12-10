# Kirana on Cloud Run

This setup targets a single low-traffic store in `us-central1`. The storefront stays public. Customers register for individual accounts. The owner uses a separate password account created by a trusted operator with Firestore access. Local runs still use SQLite, local photos, and Ollama by default.

## Cost estimate before approval

Pricing checked December 10, 2026. The estimate assumes a dedicated eligible project and unused free allowances on its billing account.

| Service | Example usage | Estimated monthly charge |
| --- | --- | --- |
| Cloud Run, request based | 1 vCPU, 768 MiB, 10,000 requests at 2 billed seconds each, min 0 and max 1 | $0 within 180,000 vCPU-seconds, 360,000 GiB-seconds, and 2 million requests |
| Firestore Native | One free-eligible database, under 1 GiB, 25,000 reads and 2,000 writes/day | $0 within 50,000 reads and 20,000 writes/day |
| Cloud Storage Standard | 100 MB of photos, 300 uploads/replacements and 10,000 reads/month | $0 within US regional free allowances of 5 GB-month, 5,000 Class A and 50,000 Class B operations |
| Cloud Build | 10 approved builds/month, up to 10 minutes each, default pool | $0 within its 2,500 eligible minutes, or up to $0.60 at the listed $0.006/minute if already exhausted |
| Artifact Registry | Keep image storage below the 0.5 GB monthly free allowance | $0 if within allowance |
| Secret Manager | One active secret version if Gemini is enabled | $0 within six active versions and 10,000 accesses/month |
| Gemini Developer API | Disabled by default. Optional 25 attempts/day, 750 attempts/month at 1,200 input and 512 output tokens each | $0 with Gemini off. About $0.80 on Flash-Lite paid rates at this example usage |

The fallback deployment estimate is **$0/month** under those assumptions. Gemini 3.1 Flash-Lite lists $0.25 per million text input tokens and $1.50 per million output and thinking tokens on the paid tier. Verify whether your specific hackathon credit applies to Gemini Developer API before enabling it. Free-tier prompts may be used to improve Google's products. Use synthetic shop data for the free-tier demo.

Cloud Run's response traffic, internet egress, build image retention, and Firestore read amplification can change the estimate. Track actual bytes and operations after deployment. The example assumes outbound delivery stays within the applicable free egress allowance. The one-time local image upload uses no Cloud Build minutes. GitHub deployments use the default Cloud Build pool with an approval gate and a 10-minute timeout. There is no Cloud SQL, load balancer, VPC connector, GPU, or always-on worker.

Create a project-scoped $5 billing budget with alerts, for example at 50%, 80%, and 100%, before deploying. An alerts-only budget does not stop usage. Check whether a spend cap is available for your billing account and credit. Instance limits reduce capacity and the Gemini counter prevents calls past the configured daily count, but neither caps total Google Cloud charges. Confirm eligibility, regional location, and credit expiry before approval.

[Cloud Run pricing](https://cloud.google.com/run/pricing) · [Cloud Build pricing](https://cloud.google.com/build/pricing) · [Google Cloud free allowances](https://docs.cloud.google.com/free/docs/free-cloud-features) · [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.1-flash-lite) · [Billing budgets](https://docs.cloud.google.com/billing/docs/how-to/budgets)

## 1. Review the plan locally

Use a dedicated GCP project, the Google Cloud CLI, and Docker. An operator must be able to enable APIs, create the resources below, change project and bucket IAM, and deploy as the runtime service account. A configured project and billing account are required for live deployment.

```bash
bash scripts/bootstrap-gcp.sh
bash scripts/deploy-cloud-run.sh
bash scripts/build-cloud-image.sh kirana-cloud-local:check
docker run --rm -p 127.0.0.1:8080:8080 -e KIRANA_NLU_PROVIDER=fallback kirana-cloud-local:check
```

The first two commands print plans. The image build and container run stay local. Open [the local health endpoint](http://127.0.0.1:8080/healthz). The container uses a non-root user and listens on Cloud Run's `PORT`.

## 2. Bootstrap after approving the estimate

Set the project ID and choose a globally unique private photo bucket name. Run in an empty, dedicated project. If resources already exist, review their regions, IAM, and Firestore mode before reusing them. The bootstrap command is intended for first-time resource creation.

```bash
export PROJECT_ID='your-gcp-project-id'
export PHOTO_BUCKET='your-unique-kirana-photo-bucket'
gcloud auth login
bash scripts/bootstrap-gcp.sh --apply
```

This creates the default Firestore Native database, the regional Standard photo bucket with uniform access and public access prevention, a Docker repository, and a runtime identity. The identity has Firestore read/write access in the dedicated project, object access in the one photo bucket, and access to an optional Gemini secret. Cloud Run uses this identity via Application Default Credentials. Keep service-account key files out of the project and deployment.

There is no shared owner secret in this version. After any optional import below, provision the owner before exposing the store.

For **optional Gemini**, set `KIRANA_NLU_PROVIDER=gemini` before first bootstrap so it creates the Gemini secret and its runtime binding. If you already bootstrapped with fallback, create `kirana-gemini-key` in Secret Manager and grant `roles/secretmanager.secretAccessor` on that secret to `kirana-runtime@$PROJECT_ID.iam.gserviceaccount.com`. Use a Gemini Developer API key restricted to the Generative Language API. Add it through stdin to keep the value out of shell history, set `GEMINI_SECRET_VERSION` to its numeric version, and use `KIRANA_GEMINI_DAILY_LIMIT=25` initially. The application switches to its deterministic parser if Gemini fails or reaches the daily quota.

## 3. Optionally import an existing store before first deploy

A new cloud store starts with an empty catalog and no accounts. If you want the existing inventory and order history, import the local SQLite file before the first Cloud Run startup. The import includes account password hashes, carts, recent chats, orders, and product photos from the matching `.photos` directory. Existing sessions and retry aliases are excluded, so migrated users sign in again. Legacy guest orders stay visible only to owners. Resolve customer data handling before uploading real data.

```bash
uv pip install --python .venv/bin/python --link-mode=copy -e '.[dev,ui,cloud]'
.venv/bin/python -m kirana.import_cloud data/kirana.db
# After checking the row counts and approving the copy:
gcloud auth application-default login
export GOOGLE_CLOUD_PROJECT="$PROJECT_ID"
export KIRANA_PHOTO_BUCKET="$PHOTO_BUCKET"
.venv/bin/python -m kirana.import_cloud data/kirana.db --apply
```

The dry run reads the local file in read-only mode and validates the references without contacting Google. Writing requires an empty target namespace and is limited to 450 rows so it can publish one atomic Firestore batch. An operator running the import needs Firestore and bucket permissions on the intended project. Do not run a second import over a live store. Plan a separate migration for larger stores.

### Provision the owner account

Use operator Application Default Credentials with `roles/datastore.user` in the dedicated project. Set the same project, Firestore database, and store namespace you will use in Cloud Run. The command prompts for the password without echoing it. Use a distinct owner email and a strong, unique password. The public registration route can create only customer accounts.

```bash
gcloud auth application-default login
KIRANA_BACKEND=firestore GOOGLE_CLOUD_PROJECT="$PROJECT_ID" \
  KIRANA_FIRESTORE_DATABASE='(default)' KIRANA_FIRESTORE_STORE=kirana \
  .venv/bin/python -m kirana.accounts create-owner owner@example.com
```

To rotate an owner's password and invalidate their sessions, run the same command with `reset-owner-password` in place of `create-owner`. An owner request already authorized before a rotation can finish. Remove `KIRANA_OWNER_TOKEN` and `KIRANA_LEGACY_DEMO` from any existing Cloud Run service before switching to the new image. The continuous-deployment preflight checks for these obsolete settings. [Set up local Application Default Credentials](https://docs.cloud.google.com/docs/authentication/set-up-adc-local-dev-environment)

## 4. Create the first Cloud Run service

```bash
bash scripts/deploy-cloud-run.sh --apply
gcloud run services describe kirana --region=us-central1 --project "$PROJECT_ID" \
  --format='value(status.url)'
```

The script builds on your machine, pushes to Artifact Registry, pins the Gemini secret version when configured, and deploys with request-based billing, one application worker, 768 MiB of memory, concurrency 1, minimum 0, and both service and revision maximum 1. It does not start Cloud Build. The default assistant is the no-cost deterministic parser. The Docker image uses a pinned base digest and the runtime versions in `requirements-cloud.txt`. Update these pins together with a fresh container smoke test.

### Cloud Run console settings

To create the initial service from the console after approval, first build and push the first image to `us-central1-docker.pkg.dev/PROJECT_ID/kirana/app:IMAGE_TAG`. In **Cloud Run → Services → Deploy container**, select **Deploy one revision from an existing container image**, then enter that image URL. The script above can do this initial step instead.

| Console field | Value |
| --- | --- |
| Service name and region | `kirana` in `us-central1` |
| Authentication and ingress | **Allow unauthenticated invocations** (public storefront), **All** ingress |
| Billing | **Request-based** |
| Service scaling | **Automatic**, minimum **0**, maximum **1** |
| Container resources | **1 CPU**, **768 MiB**, **concurrency 1**, request timeout **60 seconds** |
| Container port | **8080**. Leave command and arguments blank so the image starts Uvicorn on `0.0.0.0:$PORT` |
| Revision scaling | Minimum **0** and maximum **1** where those controls are available |
| Execution environment | **Default**, startup CPU boost **off** |
| Security → Service account | `kirana-runtime@PROJECT_ID.iam.gserviceaccount.com` |
| Traffic | **100% to latest revision** |

Under **Containers → Variables & Secrets**, use these values.

| Type | Name | Value |
| --- | --- | --- |
| Variable | `KIRANA_BACKEND` | `firestore` |
| Variable | `GOOGLE_CLOUD_PROJECT` | Your GCP project ID |
| Variable | `KIRANA_FIRESTORE_DATABASE` | `(default)` |
| Variable | `KIRANA_FIRESTORE_STORE` | `kirana` |
| Variable | `KIRANA_PHOTO_BUCKET` | Your private bucket name, without `gs://` |
| Variable | `KIRANA_NLU_PROVIDER` | `fallback` for the initial deployment |

For Gemini, change the provider to `gemini`, set `GEMINI_MODEL=gemini-3.1-flash-lite` and `KIRANA_GEMINI_DAILY_LIMIT=25`, and map `GEMINI_API_KEY` to a numbered version of `kirana-gemini-key`. Leave Gemini disabled until you verify billing eligibility. Cloud Run supplies `PORT` automatically. Leave emulator URLs, `GOOGLE_APPLICATION_CREDENTIALS`, `OLLAMA_URL`, `KIRANA_OWNER_TOKEN`, and `KIRANA_LEGACY_DEMO` unset.

[Cloud Run runtime contract](https://docs.cloud.google.com/run/docs/container-contract) · [Cloud Run billing and CPU settings](https://docs.cloud.google.com/run/docs/configuring/billing-settings)

### Live verification checklist

Use the returned HTTPS URL for these checks before sending users to it:

1. Confirm `GET /healthz`, `GET /`, and `GET /api/catalog` return 200. Confirm the catalog excludes exact stock quantities and owner diagnostics.
2. Confirm unauthorized owner API calls return 401. Sign in at `/owner` with the provisioned owner account, add one synthetic product and a photo, and check that the public photo route renders it. The bucket itself stays private.
3. In one browser, register a customer, add the product, place the order, and check its invoice. Replay the checkout with the same key and check the receipt ID and ledger. In a second browser, register a different customer and confirm it has an empty bag, cannot open the first invoice, and cannot use the owner API.
4. Restart or deploy a fresh revision, then check that the same Firestore order, ledger, and bucket photo still load. Verify the actual IAM bindings and billing metrics in the Cloud console.
5. Remove unused image tags once a rollback image is no longer needed. Review billing and hold off on paid backups, scheduled exports, or scaling until approved.

## 5. Connect GitHub for continuous deployment

Use the checked-in `cloudbuild.yaml` with a Cloud Build trigger. The first service must already exist with the settings above. The pipeline checks those settings before spending time building and again before deployment. It updates only the image, so future pushes do not overwrite the console environment, secrets, or resource settings.

### IAM for the deployment trigger

In **IAM & Admin → Service Accounts**, create `kirana-build@PROJECT_ID.iam.gserviceaccount.com`. Give that identity only these permissions:

| Role | Scope |
| --- | --- |
| Artifact Registry Writer (`roles/artifactregistry.writer`) | The `us-central1/kirana` repository |
| Cloud Run Developer (`roles/run.developer`) | The existing `kirana` Cloud Run service |
| Service Account User (`roles/iam.serviceAccountUser`) | The `kirana-runtime` service account |
| Logs Writer (`roles/logging.logWriter`) | The GCP project |

The trigger operator needs permission to manage Cloud Build triggers and act as `kirana-build`. Approvers need the Cloud Build Approver role. Keep the Cloud Build service agent's default service-agent role in the same project. The build account needs no Firestore roles, no photo bucket role, and no Secret Manager access.

The **runtime** account separately has Cloud Datastore User (`roles/datastore.user`) in the dedicated project, Storage Object User (`roles/storage.objectUser`) on the photo bucket, and Secret Manager Secret Accessor (`roles/secretmanager.secretAccessor`) on the optional Gemini secret. The Cloud Run service agent can pull images from same-project Artifact Registry using its default service-agent permissions.

[Cloud Run deployment IAM](https://docs.cloud.google.com/run/docs/reference/iam/roles) · [User-managed Cloud Build identities](https://docs.cloud.google.com/build/docs/securing-builds/configure-user-specified-service-accounts)

### Trigger console settings

1. In **Cloud Build → Triggers** select your project. Connect GitHub via the **Cloud Build GitHub App** and grant access only to `naveenrajworknitt-collab/kirana-store-agent`. For the GitHub App (1st gen), use **global** to use the default build pool. If your connection is regional, create the trigger in the same region as that connection and keep the default pool.
2. Create a trigger named `kirana-github-deploy`. Select **Push to a branch**, that GitHub repository, and branch regex **`^master$`** once the reviewed branch is merged. Until then, use **`^secure-multi-user-retail$`** only if you explicitly want to deploy from the review branch.
3. Select **Cloud Build configuration file (YAML or JSON)**, use **Repository** as the location, and enter **`/cloudbuild.yaml`**. Use the **kirana-build** service account. Leave substitutions blank.
4. Turn on **Require approval before build executes**. Save the trigger after reviewing costs. Approve only the latest intended commit and serialize approvals to prevent an older build from deploying after a newer build.
5. For a commit containing `[skip ci]`, use **Run** on the trigger, select the intended branch, then approve the build. For future pushes, inspect **Cloud Build → History**, then the Cloud Run revision and the live verification checklist above.

Use this trigger in place of the trigger generated by the Cloud Run **Set up continuous deployment** button. Enabling both would build and deploy each push twice.

[Existing-service GitHub continuous deployment](https://docs.cloud.google.com/run/docs/manually-set-up-continuous-deployment) · [Trigger approval and skip behavior](https://docs.cloud.google.com/build/docs/automating-builds/create-manage-triggers)

## What persists and what to monitor

Each store row is persisted in Firestore. Existing SQLite rules run against a per-connection in-memory projection. A Firestore batch conditionally updates a store revision alongside every changed row. That conditional write prevents stale projections from replacing newer orders, stock, or ledger values. Competing requests that lose the write can retry. Checkout retries should keep the same request key and browser cookie. Billing line items and their stored prices commit with the inventory deduction and stock ledger. Quotes are computed from persisted product prices.

This implementation suits a small single-store deployment. On a cache miss, each worker reloads the store rows, and the revision document serializes writes across workers. Monitor read counts and latency before expanding usage. Large imports, bulk updates, point-in-time recovery, managed backups, and multi-store scaling need separate planning.

Product photos are private Storage objects and the application serves only the generated photo filenames at the public photo route. A successful replacement uses a new URL. If Firestore's write outcome is unknown, the uploaded object is retained because a confirmed product may reference it. Reconcile abandoned objects before deletion.

Accounts, sessions, bags, the most recent 32 assistant messages, orders, and checkout retry aliases persist through scale-to-zero. A customer can recover an invoice from order history after signing in again. Browser retry aliases expire after seven days. A checkout created from the same cart has one durable key across approval paths and client retries. Diagnostic traces are temporary. Cloud Logging receives security event labels without passwords, session tokens, email addresses, checkout keys, or chat text. Supplier draft records persist in Firestore. Generated Markdown files in the instance scratch directory are temporary. InvenTree remains optional and has no credentials in the default deployment. The cloud owner route keeps the synthetic demo-history mutation off.

## Local regression and emulator checks

```bash
.venv/bin/python -m pytest -q
```

The regular tests include Gemini request mocks and skip the two-service integration tests when emulators are absent. The separate live Ollama parser test requires Ollama and `qwen2.5:7b`. It checks that the model itself responds before the application timeout. The storefront and CLI business-flow regressions use the deterministic parser or a simulated inference outage.

To exercise cloud persistence without provisioning anything, start disposable localhost emulators:

```bash
docker run --rm -d --name kirana-firestore-test -p 127.0.0.1:18831:8080 \
  gcr.io/google.com/cloudsdktool/google-cloud-cli:emulators \
  gcloud beta emulators firestore start --host-port=0.0.0.0:8080 --project=demo-kirana --quiet

docker run --rm -d --name kirana-gcs-test -p 127.0.0.1:18832:4443 \
  fsouza/fake-gcs-server:1.54.0 -scheme http -public-host 127.0.0.1:18832 \
  -external-url http://127.0.0.1:18832 -backend memory

FIRESTORE_EMULATOR_HOST=127.0.0.1:18831 STORAGE_EMULATOR_HOST=http://127.0.0.1:18832 \
  .venv/bin/python -m pytest -q tests/test_cloud_emulators.py
docker stop kirana-firestore-test kirana-gcs-test
```

The emulator tests require localhost and generate disposable store names. They cover owner authentication and cookie protection, product creation with a private photo, duplicate SKU cleanup, durable checkout recovery, owner-only access, stale-write rejection, and Gemini quota enforcement. Real project IAM, billing, Gemini calls, and a production Cloud Run URL require approval and live verification.

The application has no self-service password recovery, email verification, or owner MFA. A duplicate signup returns a conflict, so someone can infer whether a particular address is registered within the auth rate limits. Arrange operator-led owner credential rotation and review retention and customer privacy before public rollout. Registration and login share limits across a connecting peer, so a busy shared proxy may rate-limit unrelated users. The application limits credential attempts and assistant requests, while public traffic still consumes Cloud Run capacity. Monitor billing, error rates, Firestore contention, and abuse before expanding beyond the low-traffic single-store deployment. If Gemini is enabled, it receives the current customer utterance and the same customer’s pending product or quote context for intent parsing. Keep the fallback provider for deployments that must keep chat input within Kirana.
