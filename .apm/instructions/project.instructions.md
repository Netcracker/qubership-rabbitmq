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
- Add or update tests for the code you change, using Robot framework.

### Code rules

- Write minimalistic code, no overengineering.
- Always follow the KISS principle.
- Reuse existing functions/methods.
- Do not break backward compatibility.
- Only add to the existing code, do not remove or replace it.
- Only add new changes to CRD, do not remove or replace existing fields.

### PR instructions

- Use Conventional Commits for PR titles and commits (`feat:`, `fix:`, `docs:`).
- Fill in `.github/PULL_REQUEST_TEMPLATE.md`.
- helm lint before committing.
- Edit `.apm/instructions/*.instructions.md`, not `AGENTS.md`; regenerate with `apm compile`.
