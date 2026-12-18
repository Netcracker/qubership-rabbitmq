# Specification: helm-chart-validation

## Overview

Defines how the `rabbitmq` Helm chart is validated automatically and the rendering guarantees the chart gives.

## ADDED Requirements

### Requirement: Values Profiles

The chart SHALL provide values profiles in `operator/charts/helm/rabbitmq/value-profiles/`:
`values-minimal.yaml`, `values-max.yaml` and `values-saas.yaml`. Each profile SHALL render with `helm template`
without errors.

`values-minimal.yaml` SHALL render the minimum set of chart resources: only the components the chart needs to
run, with every optional component disabled. `values-max.yaml` SHALL render the maximum set of chart resources:
every optional component the chart supports, enabled together. The minimal render SHALL be a subset of the max
render in resource kinds.

#### Scenario: Minimal profile renders the minimum

- **WHEN** `helm template` is run with `values-minimal.yaml`
- **THEN** the output contains only the required resources and none of the optional components

#### Scenario: Max profile renders the maximum

- **WHEN** `helm template` is run with `values-max.yaml`
- **THEN** the output contains the resources of every optional component, including those absent from the
  minimal render

#### Scenario: Every profile renders

- **WHEN** `helm template` is run for each file in `value-profiles/`
- **THEN** each run exits with status 0

### Requirement: Pre-check on Build

The build workflow SHALL run a Helm pre-check on every chart for branch pushes, pull requests and manual
dispatches. Releases, tag pushes and ref deletions SHALL skip it. The pre-check SHALL run `helm lint`, render the
chart with every profile in `value-profiles/`, and validate the rendered manifests with `kubeconform`. A
failure of any step SHALL fail the build.

#### Scenario: Invalid manifest fails the build

- **WHEN** a template renders a manifest that does not match its Kubernetes schema
- **THEN** the pre-check fails and the build is reported as failed

#### Scenario: Gateway and Ingress templates render

- **WHEN** the pre-check renders the chart
- **THEN** the API versions `gateway.networking.k8s.io/v1` and `networking.k8s.io/v1/Ingress` are available, so
  HTTPRoute and Ingress templates are rendered and validated

#### Scenario: PodDisruptionBudget renders as policy/v1

- **WHEN** the pre-check renders a profile that enables the PodDisruptionBudget
- **THEN** it renders with `apiVersion: policy/v1` and is validated

### Requirement: Local Chart Checks

`AGENTS.md` SHALL document the commands that lint the chart and render it for every profile, so the same checks
can be run locally before a pull request.

#### Scenario: Local check matches CI

- **WHEN** a contributor runs the documented commands
- **THEN** `helm lint` succeeds and every profile prints `PASS`

### Requirement: No Duplicate Keys in Rendered Output

The operator CR's `defaultLabels`, the RabbitMQService pod `securityContext`, the Telegraf sidecar
`securityContext`, and the backup-daemon deployment `securityContext` SHALL each contain every key at most
once.

For the RabbitMQService, when `.Values.rabbitmq.fsGroup` or `.Values.rabbitmq.runAsUser` is set,
`INFRA_RABBITMQ_FS_GROUP` SHALL take precedence over `.Values.rabbitmq.fsGroup` for `fsGroup` whenever
`global.cloudIntegrationEnabled` is true; otherwise `.Values.rabbitmq.securityContext` SHALL be used, with
`INFRA_RABBITMQ_FS_GROUP` applied afterward under the same condition.

#### Scenario: CR managed-by label

- **WHEN** `cr.yaml` is rendered
- **THEN** `app.kubernetes.io/managed-by` appears once in `spec.global.defaultLabels`, with value `operator`

#### Scenario: RabbitMQService fsGroup precedence

- **WHEN** both `.Values.rabbitmq.fsGroup` and `INFRA_RABBITMQ_FS_GROUP` are set and
  `global.cloudIntegrationEnabled` is true
- **THEN** the rendered `securityContext` contains `fsGroup` once, with the value of
  `INFRA_RABBITMQ_FS_GROUP`

#### Scenario: Telegraf and backup-daemon security context

- **WHEN** the Telegraf sidecar or the backup-daemon deployment is rendered with a component
  `securityContext` value that overlaps the global pod security context
- **THEN** the overlapping key appears once, with the component's value

#### Scenario: Output is unchanged apart from duplicates

- **WHEN** the chart is rendered with any profile before and after the change
- **THEN** every resolved label and security-context value is the same, and only repeated keys are removed
