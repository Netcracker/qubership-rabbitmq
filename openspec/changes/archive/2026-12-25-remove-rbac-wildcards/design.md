# Design

## Context

- The chart ships one kind in the `netcracker.com` group, `RabbitMQService`. A `*` in `resources` also matches
  subresources. The plural name does not, so `/status` needs its own entry.
- The operator is written with kopf, so there are no generated RBAC markers to copy. Its needs come from the calls in
  `operator/src/handler.py` (get, watch and patch, on the resource and its status).
- The disaster recovery sidecar runs under the same service account and also lists and updates the resource and its
  status. This comes from the public sources of `qubership-disaster-recovery-daemon`, not from this repository.
- The status provisioner gets and patches only the status of the resource, according to the public sources of
  `qubership-deployment-status-provisioner`. It reads the resource itself only when `TREAT_STATUS_AS_FIELD` or
  `MONITORED_CUSTOM_RESOURCES` is set, and the chart sets neither.
- The hook, restart scheduler and integration-tests Roles have no wildcard.
- The deployment user creates both Roles, so Kubernetes escalation prevention requires that user to hold at least the
  same permissions. The installation guide's "Deployment Permissions" Role must therefore list the same resources.
- The `netcracker.com` group in the templates comes from `operator.apiGroup`.

## Goals / Non-Goals

**Goals:**

- No `*` in any rendered Role or ClusterRole rule.
- Permissions that cover everything the components use today.

**Non-Goals:**

- Changing any rule that has no wildcard, in the chart Roles or in the installation guide.
- A new RBAC reference document, or new tests.
- Changing the CRD, the operator code or `operator/deploy/`.

## Decisions

1. **Operator Role: replace only the wildcard, keep the verbs on `rabbitmqservices`.** The verbs on the resource stay as
   they are today; `/status` gets only the verbs its callers use. Alternative: also drop `create` and `delete`, which no
   component calls. Rejected to keep the change to what the check reports.
2. **No `finalizers` rule.** The operator edits finalizers by patching the resource itself and sets no owner references,
   so nothing needs `rabbitmqservices/finalizers`.
3. **Docs: list the same rules in the deployment-user Role.** The documented `netcracker.com` rules then match the
   operator Role, which also covers the status provisioner Role. `sitemanagers` is added with the deployer's current
   verbs, because the wildcard covers it today and Helm creates that resource. Its group follows
   `global.disasterRecovery.siteManagerApiGroup`.
4. **Keep the templated API group.** Both Roles keep `{{ .Values.operator.apiGroup }}`.
5. **Status provisioner Role: no rule on `rabbitmqservices` itself.** The job only gets and patches the status, so the
   wildcard is replaced with `rabbitmqservices/status` alone.

## Risks / Trade-offs

- [A component needs a verb or subresource not listed here] → A `forbidden` error in the logs during install, upgrade,
  switchover or the tests means a rule is missing. Add the verb or subresource.
- [The status provisioner image changes or is overridden and needs more] → The default image follows the `main` tag, so
  its calls can change without a chart change. The job then fails with a `forbidden` error. Add the missing rule.

## Migration Plan

1. Merge the chart change. A normal `helm upgrade` replaces both Roles; no data migration is needed.
2. Run install and upgrade on a cluster and watch the logs for `forbidden` errors.
3. Rollback: revert the commit, which restores the previous rules in both Roles.
