# Design: Helm chart pre-check and shared image build

## Context

The chart `operator/charts/helm/rabbitmq` is rendered from Go templates. Helm treats helper output as text, so
a helper that emits a pod security context and a template that appends `.Values.<component>.securityContext` or
a literal `fsGroup`/`runAsUser` line afterward produce a map with duplicate keys once the component value
overlaps the helper's. The CR template had the same problem for `app.kubernetes.io/managed-by`. Helm does not
report it. Kubernetes keeps the last value. `kubeconform` parses the output strictly and fails with
`key "..." already set in map`.

Image builds were split between `dev_build.yml` (selective builds for pushes and pull requests) and `push.yml`
(release and manual dispatch, static matrix) with a `matrix.sh` helper. Both are replaced by the shared
workflow.

## Decisions

### Run the pre-check inside the shared build workflow

The reusable `docker-buildx.yml` already runs the `helm-precheck` action on every chart. Calling it from
`build.yml` with `helm-template-extra-args: "--api-versions gateway.networking.k8s.io/v1 --api-versions
networking.k8s.io/v1/Ingress"` avoids a separate `helm-precheck.yaml` and keeps one definition of the check
across repositories.

### Three values profiles

`values-minimal.yaml` covers the smallest valid install, `values-max.yaml` enables every optional component
the chart supports, and `values-saas.yaml` covers the SaaS shape. Every profile is rendered and validated, so a
template defect behind a feature flag is caught by at least one of them. Rendering both profiles confirmed the
minimal set of resource kinds is a strict subset of the max set.

### Build labels and security contexts as one map instead of concatenating text

Old behaviour concatenated the global pod security context, then an `if/else` over `.Values.rabbitmq.fsGroup`
and `.Values.rabbitmq.runAsUser` with literal `fsGroup`/`runAsUser` lines, or `.Values.rabbitmq.securityContext`
plus a literal `fsGroup` line from `INFRA_RABBITMQ_FS_GROUP`, as text. The Telegraf sidecar and the
backup-daemon deployment concatenated the global context and their own `securityContext` value the same way.

New behaviour parses the global pod security context with `fromYaml` into a map. For the RabbitMQService, if
`.Values.rabbitmq.fsGroup` or `.Values.rabbitmq.runAsUser` is set, those are `set` on the map, with
`INFRA_RABBITMQ_FS_GROUP` taking precedence over `.Values.rabbitmq.fsGroup` when cloud integration is enabled,
exactly as before (a `ternary` expression makes this precedence explicit instead of branching through
`if`/`else` blocks); otherwise `.Values.rabbitmq.securityContext` is merged in with `mergeOverwrite`, and
`INFRA_RABBITMQ_FS_GROUP` is set afterward if cloud integration is enabled. The Telegraf and backup-daemon
contexts merge their component value with `mergeOverwrite`. Every map is rendered once with `toYaml`.
Precedence is unchanged in all cases, so resolved values are the same. Only the duplicate keys disappear.

### Pin the reusable workflow to a commit SHA

The caller pins `docker-buildx.yml` to a full SHA, so that a change in the toolkit cannot alter this
repository's build unnoticed. The caller grants only `contents: read` and `packages: write`.

### Local execution with `act`

`.actrc` selects `build.yml`, the `multiplatform_build` job, `linux/amd64` and a runner image. The shared
workflow detects `env.ACT`, builds changed components for AMD64, loads images locally and skips registry login
and push.

## Risks and trade-offs

- The pre-check now runs on every build, including builds that do not touch the chart, so a chart defect can
  fail an unrelated change.
- Image selection moves from repository scripts to the toolkit. Component `changeset` entries in
  `.qubership/docker-build-config.cfg` must list every path that influences an image, otherwise it is not
  rebuilt.
- The `kubeconform` schemas are those bundled in the pre-check image. Custom resources without a schema are
  skipped, so they are not validated.

## Migration

No action is needed for deployments. Anything outside this repository that referenced `dev_build.yml` or
`push.yml` by name must be updated to `build.yml`.
