# Proposal

## Why

Ticket: CPCAP-17944

Deployment roles in production need explicit permissions. The RBAC wildcard check flags two Roles in
`operator/charts/helm/rabbitmq` that grant `resources: ["*"]` under `apiGroups: netcracker.com`: `rabbitmq-operator` and
`rabbitmq-status-provisioner`. The only resource of that group their service accounts work with is `RabbitMQService`
(plural `rabbitmqservices`, see `crds/crd.yaml`), so the wildcard grants more than they need and can be narrowed without
losing access they use.

## What Changes

- **Operator Role** (`templates/role.yaml`, Role `rabbitmq-operator`): replace the `netcracker.com` / `*` rule with two
  explicit rules:
  - `rabbitmqservices`: create, get, list, patch, update, watch, delete
  - `rabbitmqservices/status`: get, patch, update
- **Status provisioner Role** (`templates/status-provisioner/status-provisioner-role.yaml`): replace the `netcracker.com`
  / `*` rule with one explicit rule:
  - `rabbitmqservices/status`: get, patch

  The job gets no rule on `rabbitmqservices` itself, because it only works with the status.
- **Installation guide** (`docs/public/installation.md`, "Deployment Permissions"): replace the `netcracker.com` / `*`
  rule in the deployment user's Role with the same two rules as the operator Role, plus `sitemanagers`, which the chart
  creates when Site Manager integration is enabled.
- No new Helm values, no CRD or API change, no change to rendered resources other than the two Roles.

## Capabilities

### New Capabilities

- `rbac-least-privilege`: the Roles and ClusterRoles that the chart renders, and the deployment-user permissions
  documented in the installation guide, grant only explicit resources, with no `*` wildcards.

### Modified Capabilities

None. `openspec/specs/` has no RBAC capability to modify.

## Impact

- Files: `templates/role.yaml` and `templates/status-provisioner/status-provisioner-role.yaml` in the chart,
  `docs/public/installation.md`.
- Backward compatibility: the operator, the disaster recovery sidecar and the status provisioner keep every permission
  they use today, so install and upgrade behaviour is unchanged. For the status provisioner this holds for the default
  image; it follows the `main` tag, or whatever `statusProvisioner.dockerImage` points to.
- Risk: a missing verb or subresource shows up as a `forbidden` error in the logs. Install, upgrade
  and the integration tests must be run on a cluster; this cannot be verified locally.
- Out of scope: rules that have no wildcard, and the plain manifests in `operator/deploy/`. A separate RBAC reference
  document is not part of this change.
