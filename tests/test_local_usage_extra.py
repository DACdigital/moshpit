"""MOSH-95 extra cases for local_call_usage: a field that is not a number gives None, not an error.

The docstring promises None for text that does not parse. A usage field such as
{"usage": {"input_tokens": "x"}} used to raise ValueError. These tests pin the fix.
"""

import json

from moshpit.models import local_call_usage


def test_non_numeric_usage_fields_return_none():
    assert local_call_usage(json.dumps({"usage": {"input_tokens": "x"}})) is None
    assert local_call_usage(json.dumps({"usage": {"output_tokens": "x"}})) is None
    assert local_call_usage(json.dumps(
        {"usage": {"input_tokens": 10, "cache_read_input_tokens": "12x"}})) is None
    assert local_call_usage(json.dumps({"usage": {"input_tokens": [100]}})) is None


def test_non_numeric_timings_return_none():
    body = json.dumps({"usage": {"input_tokens": 10, "output_tokens": 5},
                       "timings": {"predicted_per_second": "fast"}})
    assert local_call_usage(body) is None
    # a valid body still parses
    c = local_call_usage(json.dumps({"usage": {"input_tokens": 10, "output_tokens": 5}}))
    assert c is not None and c["tokens_in"] == 10 and c["tokens_out"] == 5 and c["tok_s"] is None