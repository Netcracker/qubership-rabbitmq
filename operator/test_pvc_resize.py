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

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

import pvc_resize


class ParseQuantityTest(unittest.TestCase):
    def test_binary_suffixes(self):
        self.assertEqual(pvc_resize.parse_quantity('1Ki'), 1024)
        self.assertEqual(pvc_resize.parse_quantity('1Mi'), 1024 ** 2)
        self.assertEqual(pvc_resize.parse_quantity('1Gi'), 1024 ** 3)
        self.assertEqual(pvc_resize.parse_quantity('2Ti'), 2 * 1024 ** 4)

    def test_decimal_suffixes(self):
        self.assertEqual(pvc_resize.parse_quantity('1k'), 1000)
        self.assertEqual(pvc_resize.parse_quantity('1K'), 1000)
        self.assertEqual(pvc_resize.parse_quantity('1M'), 1000 ** 2)
        self.assertEqual(pvc_resize.parse_quantity('10G'), 10 * 1000 ** 3)
        self.assertEqual(pvc_resize.parse_quantity('1T'), 1000 ** 4)

    def test_bare_bytes(self):
        self.assertEqual(pvc_resize.parse_quantity('512'), 512)
        self.assertEqual(pvc_resize.parse_quantity(512), 512)

    def test_fractional_value(self):
        self.assertEqual(pvc_resize.parse_quantity('1.5Gi'), 3 * 512 * 1024 ** 2)

    def test_equivalent_sizes_are_equal(self):
        self.assertEqual(pvc_resize.parse_quantity('1024Mi'), pvc_resize.parse_quantity('1Gi'))
        self.assertEqual(pvc_resize.parse_quantity('1000M'), pvc_resize.parse_quantity('1G'))

    def test_invalid_quantity_is_rejected(self):
        for value in ('', 'Gi', '1Xi', '-1Gi', 'abc'):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    pvc_resize.parse_quantity(value)


class ClassifySizeTest(unittest.TestCase):
    def test_grow(self):
        self.assertEqual(pvc_resize.classify_size('1Gi', '2Gi'), pvc_resize.GROW)

    def test_shrink(self):
        self.assertEqual(pvc_resize.classify_size('2Gi', '1Gi'), pvc_resize.SHRINK)

    def test_unchanged(self):
        self.assertEqual(pvc_resize.classify_size('1Gi', '1Gi'), pvc_resize.UNCHANGED)

    def test_differently_written_equal_sizes_are_unchanged(self):
        self.assertEqual(pvc_resize.classify_size('1024Mi', '1Gi'), pvc_resize.UNCHANGED)

    def test_binary_and_decimal_compare_by_bytes(self):
        self.assertEqual(pvc_resize.classify_size('1G', '1Gi'), pvc_resize.GROW)
        self.assertEqual(pvc_resize.classify_size('1Gi', '1G'), pvc_resize.SHRINK)

    def test_size_reached(self):
        self.assertTrue(pvc_resize.size_reached('2Gi', '2Gi'))
        self.assertTrue(pvc_resize.size_reached('3Gi', '2Gi'))
        self.assertFalse(pvc_resize.size_reached('1Gi', '2Gi'))
        self.assertFalse(pvc_resize.size_reached(None, '2Gi'))


class MessagesTest(unittest.TestCase):
    def test_shrink_message(self):
        self.assertEqual(pvc_resize.shrink_message('2Gi', '1Gi'),
                         'PVC shrinking is forbidden, current PVC size is 2Gi, desired is 1Gi')

    def test_timeout_message(self):
        self.assertEqual(pvc_resize.timeout_message(2), 'timeout waiting for server 2 PVC resize')

    def test_not_ready_message(self):
        self.assertEqual(pvc_resize.not_ready_message('rmqlocal-2'),
                         'pod rmqlocal-2 is not running and ready, its PVC is not resized')

    def test_hostpath_message(self):
        self.assertEqual(pvc_resize.HOSTPATH_UNSUPPORTED_MESSAGE,
                         'storage expansion is not supported for local persistent volumes '
                         '(rabbitmq.hostpath_configuration)')

    def test_constants(self):
        self.assertEqual(pvc_resize.RESIZE_FINALIZER, 'netcracker.com/pvc-resize')
        self.assertEqual(pvc_resize.RESIZE_TIMEOUT_SECONDS, 600)


class OrdinalOrderTest(unittest.TestCase):
    def test_three_replicas_descending(self):
        self.assertEqual(pvc_resize.descending_ordinals(3), [2, 1, 0])

    def test_one_replica(self):
        self.assertEqual(pvc_resize.descending_ordinals(1), [0])


if __name__ == '__main__':
    unittest.main()
