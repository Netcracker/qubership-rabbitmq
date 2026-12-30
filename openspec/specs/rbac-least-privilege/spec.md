# rbac-least-privilege Specification

## Purpose

The rabbitmq Helm chart grants Kubernetes permissions only through explicit resource lists. Roles and the deployment-user
permissions in the installation guide stay at least privilege, with no `*` wildcards.

## Requirements

### Requirement: Chart roles contain no wildcard resources

Every `Role` and `ClusterRole` that the `rabbitmq` chart renders SHALL list resources explicitly. No rule SHALL use `*`
in `resources`, in `apiGroups` or in `verbs`, for any combination of chart values.

#### Scenario: Default values

- **WHEN** the chart is rendered with `helm template` using default values
- **THEN** no rendered `Role` or `ClusterRole` rule contains `*` in `apiGroups`, `resources` or `verbs`

#### Scenario: Optional components enabled

- **WHEN** the chart is rendered with external RabbitMQ, disaster recovery, restart scheduler and integration tests
  enabled, including the install and upgrade hooks
- **THEN** no rendered `Role` or `ClusterRole` rule contains `*` in `apiGroups`, `resources` or `verbs`

### Requirement: Operator role grants only explicit RabbitMQService permissions

The `rabbitmq-operator` Role SHALL grant access to the `netcracker.com` group only through two rules:
`rabbitmqservices` with create, get, list, patch, update, watch and delete, and `rabbitmqservices/status` with get,
patch and update.

#### Scenario: Operator role rules

- **WHEN** the chart is rendered
- **THEN** the `rabbitmq-operator` Role contains exactly those two rules for `netcracker.com`, and no other rule for that
  group

#### Scenario: Operator keeps working after install or upgrade

- **WHEN** the chart is installed or upgraded with the narrowed Role
- **THEN** the operator reconciles the `RabbitMQService` resource and updates its status without a `forbidden` error on
  `netcracker.com`

#### Scenario: Disaster recovery switchover

- **WHEN** disaster recovery is enabled and the site mode is switched
- **THEN** the switchover completes without a `forbidden` error on `netcracker.com`

#### Scenario: Integration tests pass

- **WHEN** the integration tests run on a cluster installed with the narrowed Role
- **THEN** the suites pass

### Requirement: Status provisioner role grants only explicit RabbitMQService permissions

The `rabbitmq-status-provisioner` Role SHALL grant access to the `netcracker.com` group only through one rule:
`rabbitmqservices/status` with get and patch.

#### Scenario: Status provisioner role rules

- **WHEN** the chart is rendered with an external RabbitMQ and the status provisioner enabled
- **THEN** the `rabbitmq-status-provisioner` Role contains exactly that rule for `netcracker.com`, and no other rule for
  that group

#### Scenario: External RabbitMQ

- **WHEN** the chart is installed or upgraded with an external RabbitMQ and the status provisioner enabled
- **THEN** the status provisioner job sets the status of the `RabbitMQService` resource without a `forbidden` error on
  `netcracker.com`

### Requirement: Installation guide matches the narrowed permissions

The "Deployment Permissions" section of `docs/public/installation.md` SHALL list the `netcracker.com` permissions as the
same two rules that the operator Role grants, plus `sitemanagers` for Site Manager integration.

#### Scenario: No wildcard in the documented deployment Role

- **WHEN** a reader checks the deployment-user Role in the "Deployment Permissions" section
- **THEN** it has no `*` in `apiGroups`, `resources` or `verbs`

#### Scenario: Deployment user can grant the role permissions

- **WHEN** a deployment user holding the documented permissions installs the chart
- **THEN** no escalation error names a `netcracker.com` resource
