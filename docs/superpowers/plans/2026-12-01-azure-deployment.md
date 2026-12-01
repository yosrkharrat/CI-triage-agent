# Azure for Students Deployment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the GCP deployment with an Azure for Students one (~$4/month): VM for Temporal + worker, Container Apps for intake and sandbox, keyless deploys from GitHub.

**Architecture:** One B2ats v2 VM (public IP for egress only) runs the Temporal dev server and the worker under systemd, as the GCP free shape did. The intake is a Container App in a VNet-integrated environment that reaches Temporal on the VM's private IP. The sandbox is a Container Apps Job in a second environment with no VNet and no identity; it reports through a one-blob SAS URL the worker mints. Images live on ghcr.io.

**Tech Stack:** Terraform ≥ 1.9 with `hashicorp/azurerm ~> 4.0`; Python 3.12, httpx, `azure-identity`, `azure-storage-blob`; GitHub Actions with `azure/login@v2` (OIDC); Ubuntu 24.04 + cloud-init + Docker on the VM.

**Spec:** [docs/superpowers/specs/2026-12-01-azure-deployment-design.md](../specs/2026-12-01-azure-deployment-design.md)

## Global Constraints

- Commits are authored by Yosr only. **No `Co-Authored-By` trailer, no Claude attribution** in commits or PRs.
- Branch: `azure-deploy`. Never commit to `main`.
- Cost anti-goals: no NAT gateway, no Azure Container Registry, no Bastion, no Application Gateway, no private endpoints, no VM size other than `Standard_B2ats_v2` (fallback `Standard_B1s`), Log Analytics daily cap `0.15` GB.
- Budget: `$5` a month (expected spend ~$4), alerts at 50/90/100% ($2.50, $4.50, $5).
- No secret value we set appears in a `.tf` file, a plan, the state, an image or CI logs. Secret values are set by hand with `az keyvault secret set`.
- Storage account: `shared_access_key_enabled = false`; provider `storage_use_azuread = true`; backend `use_azuread_auth = true`. Log Analytics: `local_authentication_enabled = false`.
- `post_comments` defaults to `false`.
- Memory on the VM: Temporal `--memory 320m`, worker `--memory 480m`, `CI_TRIAGE_CONCURRENCY=1` (unchanged from `infra/terraform/free-cloud-init.yaml`).
- Sandbox job: 2 vCPU / 4 GiB, `replica_timeout_in_seconds = 900`, `replica_retry_limit = 0`, **no identity**, environment **without VNet**.
- Repository `yosrkharrat/CI-triage-agent` is public; images on ghcr are public and pulled without credentials.
- Local checks before every commit: `uv run ruff check src tests`, `uv run mypy`, `uv run pytest -q`; for Terraform `terraform fmt -check -recursive && terraform init -backend=false && terraform validate` in `infra/azure`.
- Nothing is applied to Azure by any task except Task 9, which the owner runs with Claude after signing up.

## Review Focus

1. **The sandbox never reports** (start accepted, container crashed before upload): the worker must return a timed-out `Reproduction` after its timeout, not hang. → Task 2, `test_a_job_that_never_reports_is_a_timeout`.
2. **The SAS expires before the job finishes** (queue wait + 900 s run): the upload would fail and look like a crash. Expiry must be ≥ timeout + margin. → Task 2, `test_the_sas_outlives_the_job`.
3. **Starting the job is refused** (403 after role drift, 429 quota): must raise `httpx.HTTPStatusError` so `failures.classify` types it, and since 30 Nov a failed reproduce no longer fails the triage. → Task 2, `test_a_refused_start_raises`.
4. **A patch near the override limit:** the cap is checked on the base64 length, not raw bytes. → Task 2, `test_a_patch_too_big_to_pass_is_refused_before_anything_runs`.
5. **A result blob that already exists** (retry, name clash): the sandbox's upload is create-only (`If-None-Match: *`) and never overwrites. → Task 1, `test_upload_is_create_only`.

---

### Task 1: Sandbox entrypoint reports through a SAS URL

**Files:**
- Modify: `sandbox/entry.py` (replace `token()` and `upload()`; keep `clip()`)
- Modify: `sandbox/Dockerfile` (comment only: no service account, a SAS URL)
- Create: `tests/test_sandbox_entry.py` (move `test_a_long_output_keeps_the_setup_marker` here from `tests/test_cloudrun_sandbox.py`)

**Interfaces:**
- Produces: the job reads `RESULT_URL` (a blob URL with SAS query) from its env; writes JSON `{"exit_code": int|None, "timed_out": bool, "output": str}` with `PUT`, headers `x-ms-blob-type: BlockBlob`, `If-None-Match: *`, `Content-Type: application/json`. `RESULT_URL` is removed from the command's env along with `CI_TRIAGE_SCRIPT` and `PATCH_B64`.

- [ ] **Step 1: Write the failing tests** (load `sandbox/entry.py` with `importlib.util.spec_from_file_location`, as the existing marker test does; monkeypatch `urllib.request.urlopen` to capture the request)

```python
def test_upload_puts_the_result_to_the_sas_url(monkeypatch):
    # RESULT_URL = "https://acct.blob.core.windows.net/sandbox-results/x.json?sv=...&sig=..."
    entry.upload({"exit_code": 1, "timed_out": False, "output": "boom"})
    assert req.get_method() == "PUT" and req.full_url == RESULT_URL
    assert req.headers["X-ms-blob-type"] == "BlockBlob"
    assert json.loads(req.data) == {"exit_code": 1, "timed_out": False, "output": "boom"}

def test_upload_is_create_only(monkeypatch):
    assert req.headers["If-none-match"] == "*"

def test_the_command_never_sees_the_result_url(monkeypatch):
    # run main() with CI_TRIAGE_SCRIPT='env', capture the uploaded output
    assert "RESULT_URL" not in uploaded["output"] and "sig=" not in uploaded["output"]
```

- [ ] **Step 2: Run** `uv run pytest tests/test_sandbox_entry.py -v` → the three new tests FAIL (no `RESULT_URL` handling).
- [ ] **Step 3: Implement** `upload(result: dict) -> None` as above with `urllib.request` (stdlib only, timeout 30). Delete `token()`. Update the module docstring: the job has no identity; it can write one blob, once.
- [ ] **Step 4: Run** `uv run pytest tests/test_sandbox_entry.py -v` → PASS.
- [ ] **Step 5: Commit** `git commit -m "Report sandbox results through a one-blob SAS URL"`

---

### Task 2: `ContainerAppsJobSandbox`, replacing the Cloud Run one

**Files:**
- Create: `src/ci_triage/aca_sandbox.py`
- Create: `tests/test_aca_sandbox.py`
- Modify: `src/ci_triage/sandbox.py` (`make_sandbox`: `"aca"` replaces `"cloudrun"`; error text lists `'docker', 'aca' or 'local'`)
- Modify: `pyproject.toml`, `uv.lock` (`uv add azure-identity azure-storage-blob`)
- Delete: `src/ci_triage/cloudrun_sandbox.py`, `tests/test_cloudrun_sandbox.py`

**Interfaces:**
- Consumes: `REPRO_SCRIPT`, `Reproduction`, `_result` from `ci_triage.sandbox`; Task 1's `RESULT_URL` contract.
- Produces:
  - `class ContainerAppsJobSandbox` (dataclass) with fields `job: str` (ARM id `/subscriptions/…/resourceGroups/…/providers/Microsoft.App/jobs/<name>`), `timeout: float = 900 + 300`, `poll: float = 10.0`, `token: Callable[[], str]` (ARM bearer token), `result_url: Callable[[str, timedelta], str]` (blob name, lifetime → write-only SAS URL), `read_result: Callable[[str], str | None]` (blob name → JSON text, or None if absent), `http: httpx.Client`.
  - `ContainerAppsJobSandbox.from_env() -> ContainerAppsJobSandbox` reading `CI_TRIAGE_SANDBOX_JOB`, `CI_TRIAGE_SANDBOX_ACCOUNT`, `CI_TRIAGE_SANDBOX_CONTAINER` (default `sandbox-results`), `AZURE_CLIENT_ID` (the worker identity), wiring `ManagedIdentityCredential(client_id=…)` for both the ARM token (`https://management.azure.com/.default`) and `BlobServiceClient` (user delegation key + `generate_blob_sas(permission=BlobSasPermissions(create=True, write=True))`).
  - `describe() -> "aca-job:<name>"`; `run(repo_url, sha, command, patch=None) -> Reproduction`.
  - `MAX_PATCH_B64_CHARS = 24_000`.
  - Worker env `CI_TRIAGE_SANDBOX=aca`.

- [ ] **Step 1: Write the failing tests** (mock ARM with `httpx.MockTransport`; `token=lambda: "tok"`, `result_url=lambda name, ttl: f"https://acct.blob/{name}?sig=x"`, `read_result` from a dict that fills after N polls; `poll=0.0`, `timeout=5`)

```python
def test_starts_the_job_with_the_script_and_reads_its_result():
    # GET {job}?api-version=2024-03-01 → {"properties": {"template": {"containers": [{"name": "sandbox", "image": "ghcr.io/x/sandbox:abc"}]}}}
    # POST {job}/start?api-version=2024-03-01 → 202
    assert start_body["containers"][0]["image"] == "ghcr.io/x/sandbox:abc"
    assert env["CI_TRIAGE_SCRIPT"] == REPRO_SCRIPT and env["SHA"] == "abc123"
    assert env["RESULT_URL"].startswith("https://acct.blob/")
    assert r.exit_code == 1 and r.ran and "FAILED" in r.output

def test_a_job_that_never_reports_is_a_timeout():
    assert r.timed_out and r.exit_code is None

def test_the_sas_outlives_the_job():
    assert seen_ttl >= timedelta(seconds=sandbox.timeout)

def test_a_refused_start_raises():
    # POST → 403
    with pytest.raises(httpx.HTTPStatusError): sandbox.run(...)

def test_a_patch_too_big_to_pass_is_refused_before_anything_runs():
    # patch whose base64 is MAX_PATCH_B64_CHARS + 1; no HTTP call made
    assert r.setup_failed == "patch-too-large"

def test_make_sandbox_aca_reads_its_env(monkeypatch):
    # set the four env vars; patch ManagedIdentityCredential/BlobServiceClient to fakes
    assert make_sandbox("aca").describe() == "aca-job:ci-triage-sandbox"
```

- [ ] **Step 2: Run** `uv run pytest tests/test_aca_sandbox.py -v` → FAIL (module missing).
- [ ] **Step 3: Implement** `aca_sandbox.py`. `run` reads the job (GET) to reuse its container name and current image, because the start API's template override requires both; then POSTs `/start` with `{"containers": [{"name", "image", "env": [...]}]}` carrying `REPO_URL, SHA, CI_COMMAND, HAS_PATCH, PATCH_B64, CI_TRIAGE_SCRIPT, RESULT_URL`; polls `read_result(blob)` every `poll` s until `timeout`. Blob name `uuid4().hex + ".json"`, SAS lifetime `timedelta(seconds=self.timeout + 600)`. ARM api-version constant `"2024-03-01"`. Module docstring mirrors the old Cloud Run one: why a separate job, what it can and cannot do.
- [ ] **Step 4: Run** `uv run pytest -q && uv run mypy && uv run ruff check src tests` → all pass; `grep -rn cloudrun src tests` → nothing.
- [ ] **Step 5: Commit** `git commit -m "Run reproductions as Container Apps Job executions"`

---

### Task 3: Terraform foundation (`infra/azure/`)

**Files:** create `infra/azure/versions.tf`, `variables.tf`, `main.tf`, `network.tf`, `storage.tf`, `keyvault.tf`, `identities.tf`, `monitoring.tf`, `outputs.tf`.

**Interfaces:**
- Produces (names later tasks reference): `azurerm_resource_group.main`; `azurerm_virtual_network.main` (`10.20.0.0/16`); subnets `azurerm_subnet.vm` (`10.20.1.0/24`) and `azurerm_subnet.api` (`10.20.2.0/27`, delegated to `Microsoft.App/environments`); `azurerm_network_security_group.vm`; `azurerm_storage_account.main` with containers `sandbox-results`, `corpus`, `backups`; `azurerm_key_vault.main` (RBAC mode) and `azurerm_key_vault_secret`-free secret names in `local.secrets`; user-assigned identities `azurerm_user_assigned_identity.{api,worker,deployer,gate}`; `azurerm_log_analytics_workspace.main`; `local.name = "ci-triage"`, `local.tags`.
- Variables: `subscription_id` (string), `location` (default `"francecentral"`), `github_repository` (default `"yosrkharrat/CI-triage-agent"`), `github_app_id` (string), `model` (default `"groq:openai/gpt-oss-120b"`), `post_comments` (default `false`), `vm_size` (default `"Standard_B2ats_v2"`, validation: `B2ats_v2` or `B1s`), `monthly_budget` (default `5`), `budget_email` (string), `image_owner` (default `"yosrkharrat"`, ghcr namespace), `ssh_public_key` (string; public key only, never a generated private key, which would land in state).

- [ ] **Step 1:** `versions.tf`: `required_version = ">= 1.9"`, `azurerm ~> 4.0`, `backend "azurerm" { use_azuread_auth = true; key = "ci-triage.tfstate" }` (account/container via `-backend-config`), provider `features {}`, `subscription_id = var.subscription_id`, `storage_use_azuread = true`.
- [ ] **Step 2:** `network.tf`: VNet, two subnets, NSG on `vm` subnet: allow TCP 7233 from `10.20.2.0/27` (priority 100); deny all other inbound (priority 4000, source `*`); public IP `azurerm_public_ip.vm` (Standard, Static) — egress only.
- [ ] **Step 3:** `storage.tf`: StorageV2, `Standard_LRS`, `min_tls_version = "TLS1_2"`, `shared_access_key_enabled = false`, `allow_nested_items_to_be_public = false`; three private containers; `azurerm_storage_management_policy` deleting `backups/` blobs older than 7 days and `sandbox-results/` older than 2 days.
- [ ] **Step 4:** `keyvault.tf`: `enable_rbac_authorization = true`, `purge_protection_enabled = false`, soft delete 7 days; `local.secrets = { "github-webhook-secret" = "api", "review-token" = "api", "github-app-private-key" = "worker", "model-api-key" = "worker", "langfuse-public-key" = "worker", "langfuse-secret-key" = "worker" }`; no secret resources (values set by hand). The applying user gets `Key Vault Secrets Officer` on the vault (`data.azurerm_client_config.current.object_id`).
- [ ] **Step 5:** `monitoring.tf`: workspace `PerGB2018`, retention 30, `daily_quota_gb = 0.15`, `local_authentication_enabled = false`; `azurerm_consumption_budget_subscription` for `var.monthly_budget` with notifications at 50, 90, 100 % to `var.budget_email`.
- [ ] **Step 6: Verify** `cd infra/azure && terraform fmt -check -recursive && terraform init -backend=false && terraform validate` → `Success! The configuration is valid.`
- [ ] **Step 7: Commit** `git commit -m "Lay the Azure foundation: network, storage, vault, identities, budget"`

---

### Task 4: The VM: Temporal, worker, updates, backups

**Files:** create `infra/azure/vm.tf`, `infra/azure/vm-cloud-init.yaml`, `infra/azure/roles.tf` (worker's roles; later tasks append).

**Interfaces:**
- Consumes: Task 3 names.
- Produces: `azurerm_linux_virtual_machine.temporal` (private IP output `temporal_private_ip`), `azurerm_managed_disk.data` (64 GB `Premium_LRS`, LUN 0, `lifecycle.prevent_destroy = true`).

- [ ] **Step 1:** `vm.tf`: NIC in `vm` subnet with the public IP; VM `var.vm_size`, Ubuntu 24.04 LTS Gen2 (`Canonical`, `ubuntu-24_04-lts`, `server`), OS disk `Premium_LRS` 30 GB, admin SSH key from `var.ssh_public_key` (no password; no inbound rule exists, so it is for `az vm run-command` / emergencies only), identity `UserAssigned = [worker]`, `custom_data = base64encode(templatefile("vm-cloud-init.yaml", {...}))` (template vars: `worker_client_id`, `vault`, `account`, `sandbox_job`, `image_owner`, `github_app_id`, `model`, `model_key_env`, `post_comments`); data disk attached at LUN 0. A cloud-init change recreates the VM; the data disk survives it.
- [ ] **Step 2:** `vm-cloud-init.yaml`, ported from `infra/terraform/free-cloud-init.yaml` with these changes only:
  - `packages: [docker.io, jq, sqlite3]`; `disk_setup`/`fs_setup`/`mounts` for `/dev/disk/azure/scsi1/lun0` → ext4 at `/var/lib/ci-triage-data`, with `temporal/` and `data/` under it.
  - `fetch-secrets.sh`: token from IMDS `http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01&resource=https://vault.azure.net&client_id=${worker_client_id}` (header `Metadata: true`); secret via `GET https://${vault}.vault.azure.net/secrets/<name>?api-version=7.4`, value with `jq -r .value`; missing secret (404) → empty, as before.
  - `worker.env` adds `CI_TRIAGE_SANDBOX=aca`, `CI_TRIAGE_SANDBOX_JOB`, `CI_TRIAGE_SANDBOX_ACCOUNT`, `AZURE_CLIENT_ID=${worker_client_id}`; drops the GCP vars.
  - No registry login (public ghcr). Images `ghcr.io/${image_owner}/ci-triage-{app,temporal}:latest`.
  - New `ci-triage-backup.service` + `.timer` (daily 03:00): `sqlite3 /var/lib/ci-triage-data/temporal/temporal.db ".backup /run/ci-triage/temporal-backup.db"`, then `PUT https://${account}.blob.core.windows.net/backups/temporal-$(date +%F).db` with an IMDS token for `https://storage.azure.com`, headers `x-ms-version: 2023-11-03`, `x-ms-blob-type: BlockBlob`; delete the local copy.
  - Memory limits, systemd units, 5-minute update timer: unchanged.
- [ ] **Step 3:** `roles.tf`: worker → `Key Vault Secrets User` on each of its four secrets' scope (`${vault_id}/secrets/<name>`; these scopes must exist, which the runbook guarantees by setting secret values before the full apply — the two Langfuse secrets are set to an empty placeholder if unused); `Storage Blob Data Contributor` on `sandbox-results` and `backups` containers; `Storage Blob Delegator` on the storage account.
- [ ] **Step 4: Verify** `terraform fmt -check -recursive && terraform validate` → valid; `cloud-init schema --config-file <(terraform console <<< 'templatefile("vm-cloud-init.yaml", {...dummy...})')` if `cloud-init` is available, otherwise a YAML parse via `uv run --with pyyaml python -c "import yaml,sys; yaml.safe_load(open(sys.argv[1]))"` on a rendered copy in the scratchpad.
- [ ] **Step 5: Commit** `git commit -m "Run Temporal and the worker on a free-hours VM, with nightly backups"`

---

### Task 5: Container Apps: intake and sandbox

**Files:** create `infra/azure/apps.tf`; append to `infra/azure/roles.tf`.

**Interfaces:**
- Consumes: Task 3 and 4 names; `temporal_private_ip`.
- Produces: `azurerm_container_app_environment.main` (VNet, `infrastructure_subnet_id = api subnet`, workload profile `Consumption`, `logs_destination = "azure-monitor"`), `azurerm_container_app_environment.box` (no VNet, no logs workspace), `azurerm_container_app.api` (name `ci-triage-api`), `azurerm_container_app_job.sandbox` (name `ci-triage-sandbox`); outputs `webhook_url`, `sandbox_job_id`.

- [ ] **Step 1:** `azurerm_monitor_diagnostic_setting` from env `main` to the workspace (console + system logs).
- [ ] **Step 2:** api app: identity `api`; image `ghcr.io/${var.image_owner}/ci-triage-app:latest`; command `["ci-triage"]`, args `["serve","--engine","temporal","--host","0.0.0.0","--port","8080"]`; 0.5 vCPU / 1 Gi; min 0 / max 3; external ingress, target port 8080, HTTPS only; env `TEMPORAL_ADDRESS = "${temporal_private_ip}:7233"`, `CI_TRIAGE_MODEL`, `CI_TRIAGE_POST_COMMENTS`; secrets `github-webhook-secret` and `review-token` as Key Vault references (`key_vault_secret_id = "${vault_uri}secrets/<name>"`, `identity = api.id`) mapped to `GITHUB_WEBHOOK_SECRET`, `CI_TRIAGE_REVIEW_TOKEN`; startup probe `/healthz`; `lifecycle.ignore_changes = [template[0].container[0].image]`.
- [ ] **Step 3:** sandbox job: environment `box`; **no identity block**; trigger `Manual`, parallelism 1, completion 1; `replica_timeout_in_seconds = 900`, `replica_retry_limit = 0`; container `sandbox`, image `ghcr.io/${var.image_owner}/ci-triage-sandbox:latest`, 2 vCPU / 4 Gi; `lifecycle.ignore_changes` on the image.
- [ ] **Step 4:** roles: api → `Key Vault Secrets User` on its two secrets; worker → custom role `ci-triage sandbox starter` (actions `Microsoft.App/jobs/read`, `Microsoft.App/jobs/start/action`, `Microsoft.App/jobs/executions/read`) assigned on the job only.
- [ ] **Step 5: Verify** `terraform fmt -check -recursive && terraform validate` → valid.
- [ ] **Step 6: Commit** `git commit -m "Run the intake and the sandbox on Container Apps"`

---

### Task 6: GitHub → Azure without keys

**Files:** create `infra/azure/github.tf`; append outputs.

**Interfaces:**
- Produces outputs for GitHub Actions variables: `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `AZURE_DEPLOYER_CLIENT_ID`, `AZURE_GATE_CLIENT_ID`, `AZURE_RESOURCE_GROUP`, `CI_TRIAGE_CORPUS_ACCOUNT`.

- [ ] **Step 1:** `azurerm_federated_identity_credential` on `deployer`: issuer `https://token.actions.githubusercontent.com`, audience `api://AzureADTokenExchange`, subject `repo:${var.github_repository}:environment:production`.
- [ ] **Step 2:** two on `gate`: subjects `repo:${var.github_repository}:ref:refs/heads/main` and `repo:${var.github_repository}:pull_request`.
- [ ] **Step 3:** roles: deployer → `Contributor` on the api app and on the sandbox job only, `Managed Identity Operator` on the `api` identity (an app update re-sends its identity); gate → `Storage Blob Data Reader` on the `corpus` container.
- [ ] **Step 4: Verify** `terraform validate` → valid. `grep -rn "client_secret\|access_key\|connection_string" infra/azure` → nothing.
- [ ] **Step 5: Commit** `git commit -m "Let main deploy and CI read the corpus, with no key anywhere"`

---

### Task 7: CI and deploy workflows on Azure; remove GCP infra

**Files:** modify `.github/workflows/ci.yml`, `.github/workflows/deploy.yml`; delete `infra/terraform/`.

**Interfaces:**
- Consumes: Task 6 outputs, as repository Actions variables of the same names.

- [ ] **Step 1:** `ci.yml` `terraform` job: `working-directory: infra/azure`, same three commands.
- [ ] **Step 2:** `ci.yml` `regression-gate`: condition becomes `vars.CI_TRIAGE_CORPUS_ACCOUNT != ''` (fork guard kept); replace the two Google steps with `azure/login@v2` (`client-id: vars.AZURE_GATE_CLIENT_ID`, tenant, subscription) and `az storage blob download --auth-mode login --account-name "$ACCOUNT" -c corpus -n corpus.tar.gz -f - | tar xz`. Cache, gate, tee and key fallback unchanged.
- [ ] **Step 3:** `deploy.yml`: keep triggers and the 30 Nov guards; condition `vars.AZURE_DEPLOYER_CLIENT_ID != ''`; permissions `contents: read, id-token: write, packages: write`; `docker/login-action@v3` to `ghcr.io` with `GITHUB_TOKEN`; build/push `ci-triage-app`, `ci-triage-sandbox`, `ci-triage-temporal` tagged `$TAG` and `latest`; `azure/login@v2` with the deployer; roll out: `az containerapp job update -n ci-triage-sandbox -g $RG --image …:$TAG`, `sleep 360` (VM pulls `:latest`), `az containerapp update -n ci-triage-api -g $RG --image …:$TAG`. Remove `CI_TRIAGE_SHAPE`.
- [ ] **Step 4:** `git rm -r infra/terraform`.
- [ ] **Step 5: Verify** `uv run --with pyyaml python -c "import yaml;[yaml.safe_load(open(f)) for f in ['.github/workflows/ci.yml','.github/workflows/deploy.yml']]"` → no error; `grep -rn "gcloud\|google-github-actions\|infra/terraform" .github` → nothing.
- [ ] **Step 6: Commit** `git commit -m "Deploy to Azure from CI, and remove the GCP Terraform"`

---

### Task 8: Docs: runbook, ADR 0011, superseded ADRs

**Files:** create `infra/azure/README.md`, `docs/adr/0011-azure-for-students.md`; modify `docs/adr/0006…`, `0007…`, `0009…`, `0010…` (status line only: `superseded by 0011`), `docs/adr/README.md`, `README.md` (Deployment bullet), `docs/system-design.md` (deployment section + line 157), `TEMPORAL.md` (where it names Cloud Run or GCP), `infra/README.md` → replace with a two-line pointer to `infra/azure/README.md`.

- [ ] **Step 1:** `infra/azure/README.md`: the design's diagram and cost table; first deploy, in order: `az login` (personal account), state storage account by hand (shared key off) + `terraform init -backend-config=…`; `dev.tfvars`; apply foundation with `-target` (resource group, vault, storage, identities, budget); `az keyvault secret set` for the four required secrets (values via stdin/file, never on the command line); first image push (`docker buildx` or a manual run of `deploy.yml` build steps); full apply; set Actions variables from `terraform output`; create the `production` environment and its branch rule with `gh api -X PUT repos/{owner}/{repo}/environments/production -f deployment_branch_policy[protected_branches]=false -F deployment_branch_policy[custom_branch_policies]=true` then `gh api -X POST …/deployment-branch-policies -f name=main`; point the GitHub App webhook at `webhook_url`. "What to check on the first apply": free hours apply to the VM size in the region (Cost Management after 24 h), worker memory (`az vm run-command invoke … journalctl -u ci-triage-worker`), budget creation accepted on a student subscription. The key-attribute exception from the spec's Decisions.
- [ ] **Step 2:** ADR 0011: context (no card; credits), decision (the spec's piece table), alternatives (B, C from the spec, GCP kept alongside), consequences (one shape; ~$4/month; region pinned by student policy).
- [ ] **Step 3: Verify** `grep -rn "gcloud\|Cloud Run\|infra/terraform" README.md infra docs/system-design.md` → only in superseded ADRs and history.
- [ ] **Step 4: Commit** `git commit -m "Document the Azure deployment, and supersede the GCP decisions"`

---

### Task 9: First apply (owner present)

Not a coding task. Runs only after the owner has an Azure for Students subscription, installed the Azure CLI, and run `az login` with the personal account.

- [ ] **Step 1:** `az account show --query "{name:name, offer:id}"` → the Azure for Students subscription; confirm with the owner.
- [ ] **Step 2:** follow `infra/azure/README.md` up to `terraform plan`; show the owner the plan summary and the expected monthly cost; apply only on their yes.
- [ ] **Step 3:** owner sets secret values; full apply; Actions variables; webhook URL.
- [ ] **Step 4: Verify** `curl -fsS "$(terraform output -raw webhook_url)/healthz"` → `ok`; `az vm run-command invoke … systemctl is-active temporal ci-triage-worker` → `active active`; one real failed run on `ci-triage-demo` reaches `dry_run` in the dashboard/`/runs`.
- [ ] **Step 5:** add a row to `docs/failure-log.md` ("first deploy") and commit.
