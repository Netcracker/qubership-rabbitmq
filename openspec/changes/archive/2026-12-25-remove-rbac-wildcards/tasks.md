# Tasks

## 1. Chart Roles

- [x] 1.1 In `operator/charts/helm/rabbitmq/templates/role.yaml`, replace the `netcracker.com` / `"*"` rule with two
  rules: `rabbitmqservices` (create, get, list, patch, update, watch, delete) and `rabbitmqservices/status` (get, patch,
  update). Verify with `helm template` that the `rabbitmq-operator` Role has exactly these two `netcracker.com` rules.
- [x] 1.2 In `templates/status-provisioner/status-provisioner-role.yaml`, replace the `netcracker.com` / `"*"` rule with
  one rule: `rabbitmqservices/status` (get, patch). Verify with `helm template` using `externalRabbitmq.enabled=true` and
  `statusProvisioner.enabled=true`.

## 2. Installation guide

- [x] 2.1 In `docs/public/installation.md`, "Deployment Permissions", replace the `netcracker.com` / `"*"` rule with the
  same two rules as the operator Role in 1.1, plus `sitemanagers` with the current deployer verbs. Verify that the
  section has no `*` and that its rules cover the `netcracker.com` rules of both rendered Roles.

## 3. Chart verification

- [x] 3.1 Run `helm lint operator/charts/helm/rabbitmq`, and verify that it succeeds.
- [x] 3.2 Render the chart with default values, and with external RabbitMQ, disaster recovery, restart scheduler and
  integration tests enabled, and verify that no `Role` or `ClusterRole` rule contains `*`.
- [x] 3.3 Search the chart's `templates/` for `*` in RBAC rules, and verify there is none.
- [x] 3.4 Run `py -m unittest test_upgrade_path.py` from `operator/`, `docker build operator` and `act` from the
  repository root, and verify they succeed, or report what could not run. No code changes, so this only confirms nothing
  else regressed.

## 4. Cluster verification (manual)

The user runs these on a cluster.

- [x] 4.1 Install and upgrade with the narrowed Roles and
  verify there are no `forbidden` errors.
- [x] 4.2 Run the integration tests and verify they pass.
