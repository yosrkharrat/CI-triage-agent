# 0009. CI reaches GCP through workload identity federation only

Date: 2026-11-29 · Status: superseded by [0011](0011-azure-for-students.md):
the same principle (no key anywhere) on Azure, through federated credentials.

## Context

GitHub Actions has to push images, roll out services, and (for the eval
gate) read the corpus bucket. A service account key stored as a GitHub secret
would work, would never expire, and would work from anywhere it leaked to.

## Decision

GitHub's per-job OIDC token is exchanged for short-lived GCP credentials
(`infra/terraform/github_oidc.tf`).

- The provider refuses any token not from this repository.
- A mapped attribute `can_deploy` is `yes` only for the deploy ref
  (`refs/heads/main`) on a `workflow_run` or `workflow_dispatch` event, never
  `pull_request`. Only that principal set may impersonate the deployer
  service account. (Computing one flag avoids slashes from the ref in a
  principal-set value.)
- The deployer can push to one registry and roll forward two services and one
  job, and act as their three runtime identities. Nothing else.
- The eval gate reads the corpus bucket directly as the federated identity
  of any workflow in the repository, with no service account. Fork pull
  requests get no OIDC token, so never reach it.
- Deploy runs only after CI has passed on main, and rolls out the worker
  before the intake.

## Alternatives

- **A service account key in GitHub secrets.** Long-lived, unscoped by
  branch, revocable only by hand.

## Consequences

- No credential to rotate or leak in the repository.
- Terraform itself is applied by a person, not by CI, so the deployer needs
  no rights over IAM or networking. The design doc's `plan` on PR and `apply`
  on main would need a second, more powerful identity; not built.
