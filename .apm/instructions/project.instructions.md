---
description: Project overview and coding rules for qubership-rabbitmq.
applyTo: "**/*"
---

### Project overview

Qubership RabbitMQ: Kubernetes deployment of RabbitMQ managed by a Python
(kopf) operator.

- `operator/` — operator code (`src/`), Helm chart (`charts/helm/rabbitmq`), Robot tests (`operator-robot-image/`).
- `rabbitmq-docker/` — RabbitMQ image.
- `rabbitmq-backup-daemon/` — backup daemon.
- `telegraf/` — monitoring.
- `performance-tests-image/` — performance tests.
- `docs/` — documentation.

### Build and test

- Unit tests: `cd operator && python -m unittest test_upgrade_path.py`
- Helm chart lint: `helm lint operator/charts/helm/rabbitmq`
- Deploy: `helm install rabbitmq ./operator/charts/helm/rabbitmq -f sample.yaml -n <namespace>`
- Integration tests are Robot Framework suites in `operator/operator-robot-image/robot`, run in CI (`.github/workflows`).
- Add or update tests for the code you change.

### Code rules

- Write minimalistic code, no overengineering.
- Always follow the KISS principle.
- Reuse existing functions/methods.
- Do not break backward compatibility.
- Do not change the CRD.

### PR instructions

- Use Conventional Commits for PR titles and commits (`feat:`, `fix:`, `docs:`).
- Fill in `.github/PULL_REQUEST_TEMPLATE.md`.
- Run unit tests and helm lint before committing.
- Edit `.apm/instructions/*.instructions.md`, not `AGENTS.md`; regenerate with `apm compile`.
