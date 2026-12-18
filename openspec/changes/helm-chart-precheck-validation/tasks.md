## 1. Helm chart validation

- [x] 1.1 Add `value-profiles/values-minimal.yaml`, `values-max.yaml` and `values-saas.yaml` for `rabbitmq`
- [x] 1.2 Add the Helm lint and per-profile render commands to `AGENTS.md`
- [x] 1.3 Run the Helm pre-check (lint, per-profile render, `kubeconform`) as part of the build

> Covers: Values Profiles, Pre-check on Build, Local Chart Checks

---

## 2. Rendered output

- [x] 2.1 Rewrite `cr.yaml`'s `defaultLabels` block to set `app.kubernetes.io/managed-by` on a map
- [x] 2.2 Rewrite the RabbitMQService `securityContext` to build one map, preserving the
      `INFRA_RABBITMQ_FS_GROUP` / `.Values.rabbitmq.fsGroup` / `.Values.rabbitmq.runAsUser` precedence
- [x] 2.3 Merge the global pod security context into the Telegraf sidecar's `securityContext`
- [x] 2.4 Merge the global pod security context into the backup-daemon deployment's `securityContext`
- [x] 2.5 Render all profiles before and after the change and confirm the output differs only by removed
      duplicate keys

> Covers: No Duplicate Keys in Rendered Output

---

## 3. Image build workflow

- [x] 3.1 Add `build.yml` calling the pinned `docker-buildx.yml` with `config-path` and dispatch inputs
- [x] 3.2 Add `.qubership/docker-build-config.cfg` with the existing components
- [x] 3.3 Remove `dev_build.yml`, `push.yml` and `.github/scripts/matrix.sh`
- [x] 3.4 Point `run_tests.yaml` at `build.yml`
- [x] 3.5 Add the root `.actrc`
- [x] 3.6 Run `act --list` and one local image build, and check the image with `docker image inspect`
- [x] 3.7 Add a `prechecks` job calling the pinned `prechecks.yml` with `skill-paths: agent-packages/troubleshoot-rabbitmq/.apm/skills` and `helm-template-extra-args`, and make `multiplatform_build` depend on it via `needs`
- [x] 3.8 Bump the `docker-buildx.yml` pin to the same commit as `prechecks.yml`
- [x] 3.9 Extend the `concurrency` group and `cancel-in-progress` so a repeated push to the same non-main branch cancels its own previous build

> Covers: Shared Build Workflow, Component Configuration, Manual Dispatch Inputs, Dependent Workflows, Local
> Build with act

---

## 4. Verification

- [x] 4.1 `helm lint` and `helm template` succeed for every profile
- [x] 4.2 The pre-check passes in CI for the pull request
- [x] 4.3 The `prechecks` job and the image build pass in CI with the new pin
