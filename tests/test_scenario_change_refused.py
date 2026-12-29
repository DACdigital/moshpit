"""What cannot be ordered at all."""

import pytest

from tests.scenario_change_env import NEW, code_of, order
from tests.scenario_change_env import f  # noqa: F401 - the fixture
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture it needs


@pytest.mark.parametrize("kw,code", [
    ({"tid": "T-99"}, "TASK_NOT_FOUND"),
    ({"tid": "T-2"}, "NOT_A_CODE_TASK"),
    ({"tid": "T-90"}, "TASK_CLOSED"),
    ({"item": "R-1"}, "NOT_AN_EARLIER_ITEM"),
    ({"item": "R-7"}, "NOT_AN_EARLIER_ITEM"),
    ({"scenarios": []}, "BAD_CHANGE"),
    ({"scenarios": [NEW | {"id": "S9"}]}, "BAD_CHANGE"),
    ({"scenarios": [NEW, NEW]}, "BAD_CHANGE"),
    ({"scenarios": [{"id": "S1", "given": "a", "when": "b"}]}, "BAD_CHANGE"),
    ({"scenarios": [NEW | {"then": "x" * 5000}]}, "BAD_CHANGE"),
    ({"scenarios": [NEW | {"removed": True}]}, "BAD_CHANGE"),
    ({"scenarios": ["S1"]}, "BAD_CHANGE"),
    ({"reason": "  "}, "REASON_REQUIRED"),
    ({"source": "A" * 41}, "BAD_SOURCE"),
    ({"quote": "word " * 500}, "BAD_SOURCE"),
])
def test_what_cannot_be_ordered(f, kw, code):
    assert code_of(lambda: order(f, **kw)) == code
    assert not f.sql("SELECT 1 FROM scenario_change")


def test_one_open_change_for_a_task_and_item(f):
    order(f)
    assert code_of(lambda: order(f)) == "CHANGE_OPEN"
