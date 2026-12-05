"""Precision cannot admit invalid raw values or manufacture nonfinite output."""

from provider_core.container_guard import require_container

require_container()

import unittest
from dataclasses import replace

from tests.unit.result_fakes import precision_documents

from nmrnet_provider.prepared_input import MAX_SHIFT_SIGNIFICANT_DIGITS, MIN_SHIFT_SIGNIFICANT_DIGITS
from nmrnet_provider.result import ResultPlan, ResultRejected


class ResultPrecisionRejectionTests(unittest.TestCase):
    def test_precision_requires_an_integer_from_declared_range(self):
        (prepared, facts, _outcomes) = precision_documents((1.0,) * 5)

        for (digits, error) in (
            (MIN_SHIFT_SIGNIFICANT_DIGITS - 1, ValueError),
            (MAX_SHIFT_SIGNIFICANT_DIGITS + 1, ValueError),
            (True, TypeError),
            (4.0, TypeError),
            ("4", TypeError),
            (None, TypeError),
        ):
            with self.subTest(digits=digits), self.assertRaises(error):
                ResultPlan(replace(prepared, output=replace(prepared.output, shift_significant_digits=digits)), **facts)

    def test_raw_exact_binary64_admission_precedes_rounding(self):
        (prepared, facts, outcomes) = precision_documents((2**53 + 1, 1.0, 1.0, 1.0, 1.0))
        plan = ResultPlan(replace(prepared, output=replace(prepared.output, shift_significant_digits=1)), **facts)

        with self.assertRaisesRegex(ResultRejected, "exactly representable"):
            plan.finish(outcomes)

    def test_rounding_a_finite_input_beyond_binary64_capacity_is_rejected(self):
        (prepared, facts, outcomes) = precision_documents((1.7976931348623157e308, 1.0, 1.0, 1.0, 1.0))

        for digits in (MIN_SHIFT_SIGNIFICANT_DIGITS, MAX_SHIFT_SIGNIFICANT_DIGITS):
            with self.subTest(digits=digits):
                plan = ResultPlan(
                    replace(prepared, output=replace(prepared.output, shift_significant_digits=digits)),
                    **facts
                )

                with self.assertRaisesRegex(ResultRejected, "round.*finite"):
                    plan.finish(outcomes)
