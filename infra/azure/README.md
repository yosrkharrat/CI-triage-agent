# Deploying ci-triage on Azure for Students

Everything is in this folder ([ADR 0011](../../docs/adr/0011-azure-for-students.md)).
CI checks it on every change (`fmt`, `validate`); it has not been applied to a
real subscription yet, so expect the first `apply` to surface a mistake or two.

**About $4 a month**, inside Azure for Students' $100 a year. No card: when the
credit runs out, services stop rather than bill.

```
GitHub ──webhook──▶ Container App  api        env "ci-triage" (VNet, consumption)
                        │ gRPC 7233, private IP
                        ▼
                    VM B2ats v2 (public IP for egress only; inbound closed)
                      ├─ Temporal dev server, SQLite on a data disk
                      └─ worker ──▶ GitHub, model provider (direct, via the VM's IP)
                           └──▶ Container Apps Job  sandbox   env "ci-triage-box" (no VNet)
                                   writes its result to one blob through a SAS URL
```

| piece | why it is shaped this way |
| --- | --- |
| **api** | Holds no work, so it can restart, scale or die without touching a triage. Public because GitHub delivers from the internet; every request is authenticated by its signature. Reads its two secrets as Key Vault references. |
| **VM** | Temporal and the worker, one triage at a time, in 1 GB. Runs as the worker's managed identity. Inbound closed except 7233 from the api subnet; admin access through `az vm run-command`, never SSH. Its data disk is Temporal's database and outlives it. |
| **sandbox** | A stranger's code never runs in the process holding the keys. Its environment is in no VNet and it has no identity: the only credential it ever holds is a SAS for one blob, create-only, minted per run. 15 minutes, no retries. |
| **secrets** | Key Vault in RBAC mode. Values set by hand, so none is in a `.tf` file, a plan or the state. Each secret is readable by one identity. |
| **storage** | One account, shared keys off: everyone authenticates with Entra ID. Containers `sandbox-results` (2 days), `backups` (7 days), `corpus`. |
| **CI → Azure** | Federated credentials on managed identities: no client secret exists. The deployer trusts only the `production` environment, whose branch rule allows `main` alone. |
| **budget** | $5 a month, alerts at 50%, 90% and 100%. It stops nothing; the student credit does. |

## Cost, roughly (list prices)

| | monthly |
| --- | --- |
| VM `Standard_B2ats_v2` | $0 (750 free hours a month on Azure for Students) |
| OS + data disks (2 × 64 GB P6) | $0 (free disk allowance) |
| public IP (Standard, static) | ~$3.65 |
| Container Apps (api, sandbox) | $0 (monthly free grant; ~100 sandbox runs of 15 min) |
| Key Vault, storage, logs (capped 0.15 GB/day) | pennies |
| images on ghcr.io | $0 |
| **total, before model tokens** | **~$4** |

What would break the budget, and is therefore absent: a NAT gateway (~$32),
Azure Container Registry (~$5), Bastion, private endpoints, any VM size
without free hours.

## First deploy

You need: an Azure for Students subscription on your personal account, the
Azure CLI (`brew install azure-cli`), Terraform ≥ 1.9, and `gh` logged in.

```bash
az login                                   # the personal (student) account
az account set --subscription "<Azure for Students subscription id>"
export SUB=$(az account show --query id -o tsv) LOC=francecentral
export ME=$(az ad signed-in-user show --query id -o tsv)

# 0. State: a storage account created once by hand, shared keys off.
az group create -n ci-triage-tfstate -l $LOC
az storage account create -n citriagetf${SUB:0:8} -g ci-triage-tfstate -l $LOC \
  --sku Standard_LRS --min-tls-version TLS1_2 --allow-shared-key-access false \
  --allow-blob-public-access false
az role assignment create --assignee $ME --role "Storage Blob Data Contributor" \
  --scope $(az storage account show -n citriagetf${SUB:0:8} -g ci-triage-tfstate --query id -o tsv)
az storage container create --auth-mode login --account-name citriagetf${SUB:0:8} -n tfstate

cd infra/azure
terraform init -backend-config="resource_group_name=ci-triage-tfstate" \
  -backend-config="storage_account_name=citriagetf${SUB:0:8}" \
  -backend-config="container_name=tfstate"

cat > dev.tfvars <<EOF
subscription_id = "$SUB"
location        = "$LOC"
github_app_id   = "<the GitHub App's id>"
budget_email    = "<where budget alerts go>"
ssh_public_key  = "$(cat ~/.ssh/id_ed25519.pub)"
EOF

# 1. The budget and the empty vault first.
terraform apply -var-file=dev.tfvars -target=azurerm_consumption_budget_subscription.monthly \
  -target=azurerm_key_vault.main -target=azurerm_role_assignment.operator_sets_secrets

# 2. Secret values, by hand, from files or stdin: never on the command line.
VAULT=$(terraform output -raw key_vault)
az keyvault secret set --vault-name $VAULT -n github-webhook-secret --file webhook-secret.txt -o none
az keyvault secret set --vault-name $VAULT -n review-token          --file review-token.txt   -o none
az keyvault secret set --vault-name $VAULT -n github-app-private-key --file app.pem           -o none
az keyvault secret set --vault-name $VAULT -n model-api-key         --file model-key.txt      -o none
# Unused Langfuse keys still need to exist (each secret gets its own role);
# "-" means unset.
az keyvault secret set --vault-name $VAULT -n langfuse-public-key --value - -o none
az keyvault secret set --vault-name $VAULT -n langfuse-secret-key --value - -o none
rm webhook-secret.txt review-token.txt model-key.txt

# 3. First images. Create the `production` environment with its branch rule
#    (step 2 under "Then", below), set only the Actions variable
#    CI_TRIAGE_IMAGE_OWNER=yosrkharrat, and run the Deploy workflow: its
#    `images` job pushes the three images; `roll-out` is skipped until the
#    Azure variables exist.
gh variable set CI_TRIAGE_IMAGE_OWNER --body yosrkharrat
gh workflow run deploy.yml --ref main
#    Then make the three packages public: GitHub → your profile → Packages →
#    ci-triage-{app,sandbox,temporal} → Package settings → Change visibility
#    → Public. The VM and Container Apps pull without credentials.

# 4. Everything else.
terraform apply -var-file=dev.tfvars
```

Then:

1. **Actions variables**: set each entry of `terraform output github_actions_variables`
   under Settings → Secrets and variables → Actions → Variables. Leave
   `CI_TRIAGE_CORPUS_ACCOUNT` unset: it switches the regression gate on,
   which is a separate decision (quota, a `GATE_GROQ_API_KEY`).
2. **The `production` environment, `main` only.** The deployer's federated
   credential trusts this environment, and only this rule ties it to `main`:
   ```bash
   gh api -X PUT repos/yosrkharrat/CI-triage-agent/environments/production \
     -F "deployment_branch_policy[protected_branches]=false" \
     -F "deployment_branch_policy[custom_branch_policies]=true"
   gh api -X POST repos/yosrkharrat/CI-triage-agent/environments/production/deployment-branch-policies \
     -f name=main
   ```
3. **Webhook**: point the GitHub App's webhook at `terraform output -raw webhook_url`.
   Comments stay off (`post_comments = false`) until the deployment has been
   watched in dry run.

## What to check on the first apply

- **Region.** Student subscriptions can restrict regions and resource types.
  If the plan is refused, try `westeurope` or `swedencentral`.
- **Free hours.** After a day, Cost Management should show the VM at $0. If
  B2ats v2 is billed in your region, set `vm_size = "Standard_B1s"`.
- **Budget.** If Azure refuses the budget on a sponsored subscription, drop it
  with `-target` exclusions; the credit's hard stop still holds.
- **Custom role.** If the subscription refuses `ci-triage sandbox starter`,
  assign the built-in "Container Apps Jobs Operator" on the job instead.
- **The VM.** `az vm run-command invoke -g ci-triage -n ci-triage-temporal
  --command-id RunShellScript --scripts "systemctl is-active temporal ci-triage-worker; journalctl -u ci-triage-worker -n 50"`.
  An OOM restart loop means 480 MB is too low for one triage. "data disk
  never appeared" means Azure exposed the disk under another path than
  `/dev/disk/azure/scsi1/lun0`.
- **The intake.** `curl -fsS "$(terraform output -raw webhook_url | sed 's#/webhook$##')/healthz"`.

## Keys Azure records in state

The provider records some attributes Azure generates itself, such as the
storage account's access keys and the Log Analytics workspace's shared key.
They are unusable: shared-key access is off on the account and local auth is
off on the workspace, so nothing accepts them. They are the one exception to
"no secret in the state".

## Teardown

The data disk has `prevent_destroy`, because it is Temporal's database. To
remove everything, delete that `lifecycle` block first, then
`terraform destroy -var-file=dev.tfvars`. The state account in
`ci-triage-tfstate` is removed by hand.
