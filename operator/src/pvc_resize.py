# Copyright 2024-2026 NetCracker Technology Corporation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pure helpers for RabbitMQ PVC resize. No kopf/kubernetes imports, so unit-testable."""

import math
import re
from decimal import Decimal

UNCHANGED = 'unchanged'
GROW = 'grow'
SHRINK = 'shrink'

RESIZE_FINALIZER = 'netcracker.com/pvc-resize'
RESIZE_TIMEOUT_SECONDS = 600

HOSTPATH_UNSUPPORTED_MESSAGE = ('storage expansion is not supported for local persistent volumes '
                                '(rabbitmq.hostpath_configuration)')

_SUFFIXES = {
    '': 1,
    'Ki': 1024, 'Mi': 1024 ** 2, 'Gi': 1024 ** 3, 'Ti': 1024 ** 4, 'Pi': 1024 ** 5, 'Ei': 1024 ** 6,
    'k': 1000, 'K': 1000, 'M': 1000 ** 2, 'G': 1000 ** 3, 'T': 1000 ** 4, 'P': 1000 ** 5, 'E': 1000 ** 6,
}
_QUANTITY = re.compile(r'^\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)\s*$')


def parse_quantity(quantity) -> int:
    """Converts a Kubernetes storage quantity (e.g. 1024Mi, 1Gi, 10G, 512) to bytes."""
    match = _QUANTITY.match(str(quantity))
    if not match or match.group(2) not in _SUFFIXES:
        raise ValueError(f'invalid storage quantity: {quantity}')
    return math.ceil(Decimal(match.group(1)) * _SUFFIXES[match.group(2)])


def classify_size(current, desired) -> str:
    """Returns UNCHANGED, GROW or SHRINK for desired size compared to current size."""
    current_bytes, desired_bytes = parse_quantity(current), parse_quantity(desired)
    if desired_bytes == current_bytes:
        return UNCHANGED
    return GROW if desired_bytes > current_bytes else SHRINK


def size_reached(actual, desired) -> bool:
    return actual is not None and parse_quantity(actual) >= parse_quantity(desired)


def shrink_message(current, desired) -> str:
    return f'PVC shrinking is forbidden, current PVC size is {current}, desired is {desired}'


def timeout_message(ordinal) -> str:
    return f'timeout waiting for server {ordinal} PVC resize'


def not_ready_message(pod_name) -> str:
    return f'pod {pod_name} is not running and ready, its PVC is not resized'


def descending_ordinals(replicas: int) -> list:
    return list(range(replicas - 1, -1, -1))
