---
description: Project overview and coding rules for qubership-rabbitmq.
applyTo: "**/*"
---
### Project overview

Qubership RabbitMQ is an enterprise RabbitMQ distribution for
Kubernetes/OpenShift. It bundles a Python (kopf) operator, a Helm chart,
RabbitMQ container images, a backup daemon, Telegraf-based monitoring,
performance tests and a Robot Framework integration test suite.

Monorepo layout:

- `operator/` — operator code (`src/`), Helm chart (`charts/helm/rabbitmq`), Robot tests (`operator-robot-image/`).
  - `operator/src/` — kopf operator managing the `RabbitMQService` CR
    (`netcracker.com`, versions `v2`, `v1alpha`, `v1`).
  - `operator/charts/helm/rabbitmq/` — Helm chart that installs the operator,
    the CRD (`crds/crd.yaml`), the `RabbitMQService` CR (`templates/cr.yaml`),
    backup daemon, monitoring (dashboards, alerts, ServiceMonitors), TLS,
    pre-deploy upgrade job, restart scheduler, status provisioner and
    integration tests. Parameters are validated by `values.schema.json`;
    sizing presets live in `resource-profiles/`.
  - `operator/rabbitmq.properties` — supported RabbitMQ 3.x/4.x versions and
    intermediate upgrade versions.
  - `operator/test_upgrade_path.py` — unit tests for `upgrade_path.py`.
  - `operator/deploy/` — plain manifests for deployment without Helm.
  - `operator/operator-robot-image/` — integration tests image; Robot suites
    in `robot/tests/` (`smoke`, `ha`, `backup`, `alerts`, `persistence`,
    `image_tests`, `security_hardening`), shared keywords in
    `robot/tests/keywords.robot`, Python libraries in `robot/tests/lib/`.
- `rabbitmq-docker/` — RabbitMQ image. Subdirs `3.13/` and `4.0/` build
  RabbitMQ 3.x and 4.x; `intermediate-versions/` holds images used during
  upgrades; `scripts/` contains user/password helpers.
- `rabbitmq-backup-daemon/` — backup daemon for definitions backup/restore
  (`scripts/create_backup.py`, `scripts/restore_from_backup.py`). Image is
  built on `qubership-backup-daemon-go`.
- `telegraf/` — monitoring: Telegraf image with Python exec scripts
  (`exec-scripts/`) that collect node, queue, channel and connection metrics.
- `performance-tests-image/` — performance tests (`rabbitmq-perf-test`).
- `docker-transfer/` — `FROM scratch` image used to ship charts.
- `docs/` — documentation. User-facing docs in `docs/public/` (architecture,
  installation, TLS, security, monitoring, disaster recovery, maintenance,
  troubleshooting).
- `agent-packages/` — APM packages (e.g. `troubleshoot-rabbitmq` skill).

### Operator Code Organization

- `operator/src/handler.py` — kopf entrypoint and main reconciliation logic:
  - kopf handlers for `rabbitmqservices`: `on_create`, `on_update`,
    `on_resume`, `on_delete`, disaster recovery (`set_disaster_recovery_state`)
    and timers (`cluster_monitoring`, `shovel_monitoring`).
  - handlers for RabbitMQ ConfigMap and Secret updates
    (`on_update_configmap`, `on_update_secret`).
  - `KubernetesHelper` — builds and applies Kubernetes objects
    (StatefulSets, Services, PVCs, Telegraf deployment), version upgrade
    chain, feature flags, CR status updates.
- `operator/src/rabbit_helper.py` — `RabbitHelper`, RabbitMQ management HTTP
  API client (cluster state, shovels, vhosts, queues).
- `operator/src/backup_helper.py` — `BackupHelper`, backup daemon REST client.
- `operator/src/rabbitconstants.py` — constants and env-derived settings.
- `operator/src/upgrade_path.py` — upgrade plan calculation from
  `rabbitmq.properties`.
- `operator/src/upgrade_gate.py` — pre-deploy job (`templates/pre-deploy`)
  that rejects unsafe major upgrades.
- `operator/src/velero_delete_pods_rmqlocal.py` — Velero restore helper.
- `operator/src/exceptions.py` — custom exceptions.
- New Python files in `operator/src/` must be added to `operator/Dockerfile`.

### Build and test

- Unit tests: `cd operator && python -m unittest test_upgrade_path.py`
- Helm chart lint: `helm lint operator/charts/helm/rabbitmq`
- Add or update tests for the code you change, using Robot framework.

### Mandatory – every change must be tested

- Any change in folders with a Dockerfile must be tested with `docker build`.
- Any code change must be covered with unit tests.
- Any change in the Helm chart must be tested with `helm lint` and
  `helm template operator/charts/helm/rabbitmq`.
- Any functional feature that can be tested without redeploy must be
  covered with Robot Framework tests in
  `operator/operator-robot-image/robot/tests/`.
- Integration tests run in the cluster with `tests.runTests: true`; select
  suites with `tests.tags` (default `smoke`).

### Code rules

- Write minimalistic code, no overengineering.
- Always follow the KISS principle.
- Reuse existing functions/methods.
- Do not break backward compatibility.
- Only add to the existing code, do not remove or replace it.
- Only add new changes to CRD, do not remove or replace existing fields.

### Compatibility rules

All changes MUST be backward compatible.

- CRD: add new functionality through new optional fields. Do not change the
  semantics or shape of existing fields. If a breaking change is
  unavoidable, stop and ask for explicit approval.
- Helm chart: every new parameter MUST have a sensible default and be added
  to `values.schema.json`; never break existing values files.
- Reuse shared templates in `templates/_helpers.tpl` for labels,
  annotations, images and security contexts.

### PR instructions

- Use Conventional Commits for PR titles and commits (`feat:`, `fix:`, `docs:`).
- Fill in `.github/PULL_REQUEST_TEMPLATE.md`.
- helm lint before committing.
- Edit `.apm/instructions/*.instructions.md`, not `AGENTS.md`; regenerate with `apm compile`.
