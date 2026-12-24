"""Result-fingerprint numeric identity and material-field completeness."""
from __future__ import annotations

import math

from deborex.portfolio_fixture import (
    MATERIAL_RESULT_FIELD_CLASSIFICATION,
    RESULT_FINGERPRINT_NUMERIC_ENCODING,
    RESULT_FINGERPRINT_SCHEMA,
    RESULT_FINGERPRINT_SCHEMA_V1,
    RESULT_FINGERPRINT_V1_NUMERIC_FORMAT,
    _canonical_float,
    _canonical_float_v1,
    _canonical_value,
    assert_result_identity_matches_classification,
    material_result_field_classes,
)


def test_v2_hex_distinguishes_floats_that_collapse_under_v1_12g():
    a = 1.0
    b = math.nextafter(1.0, 2.0)
    assert a != b
    assert _canonical_float_v1(a) == _canonical_float_v1(b)
    assert format(a, RESULT_FINGERPRINT_V1_NUMERIC_FORMAT) == format(b, RESULT_FINGERPRINT_V1_NUMERIC_FORMAT)
    assert _canonical_float(a) != _canonical_float(b)
    assert _canonical_float(a) == a.hex()
    assert _canonical_float(b) == b.hex()
    assert RESULT_FINGERPRINT_SCHEMA == "deborex_result_fingerprint_v2"
    assert RESULT_FINGERPRINT_SCHEMA != RESULT_FINGERPRINT_SCHEMA_V1
    assert RESULT_FINGERPRINT_NUMERIC_ENCODING == "float.hex"


def test_canonical_float_zero_null_and_nonfinite_policy():
    assert _canonical_float(0.0) == "0x0.0p+0"
    assert _canonical_float(-0.0) == "-0x0.0p+0"
    assert _canonical_float(0.0) != _canonical_float(-0.0)
    assert _canonical_value(None) is None
    assert _canonical_value(None) != _canonical_value(0.0)
    assert _canonical_float(float("nan")) == "NaN"
    assert _canonical_float(float("inf")) == "Infinity"
    assert _canonical_float(float("-inf")) == "-Infinity"
    # Identical binary64 values serialize identically.
    x = 123.456789012345
    assert _canonical_float(x) == _canonical_float(float.fromhex(x.hex()))


def test_material_result_field_classification_is_complete_and_enforced():
    classes = material_result_field_classes()
    assert classes
    for name, row in MATERIAL_RESULT_FIELD_CLASSIFICATION.items():
        assert row["class"] in {"included", "derived", "excluded"}
        assert row["reason"]
    # Synthetic identity containing every included field must validate.
    identity = {name: None for name, cls in classes.items() if cls == "included"}
    assert_result_identity_matches_classification(identity)
    # Dropping a material included field must fail.
    broken = dict(identity)
    broken.pop("ending_equity")
    try:
        assert_result_identity_matches_classification(broken)
        raised = False
    except AssertionError:
        raised = True
    assert raised
    # A newly introduced unclassified material key must fail.
    polluted = dict(identity)
    polluted["brand_new_material_metric"] = 1.0
    try:
        assert_result_identity_matches_classification(polluted)
        raised = False
    except AssertionError:
        raised = True
    assert raised
