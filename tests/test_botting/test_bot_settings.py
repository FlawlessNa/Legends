"""`check_settings`: a DecisionMaker's required setting missing refuses the start."""

from typing import Any

import pytest

from botting.core.bot import check_settings
from botting.core.errors import StartupRefused


class Needs:
    def __init__(
        self,
        metadata: object,
        data: object,
        pipe: object,
        alert_timer: float,
        alert_threshold: int,
        **kwargs: Any,  # noqa: ANN401
    ) -> None: ...


class Optional:
    def __init__(
        self,
        metadata: object,
        data: object,
        pipe: object,
        num_pets: int = 0,
        **kwargs: Any,  # noqa: ANN401
    ) -> None: ...


class KeywordOnly:
    def __init__(
        self, metadata: object, data: object, pipe: object, *, ign: str
    ) -> None: ...


def test_every_required_setting_given_starts() -> None:
    check_settings(
        [Needs, Optional, KeywordOnly],
        {"alert_timer": 15, "alert_threshold": 1, "ign": "x"},
    )


def test_a_setting_with_a_default_may_be_left_out() -> None:
    check_settings([Optional], {})


def test_a_missing_setting_refuses_naming_it_and_who_needs_it() -> None:
    with pytest.raises(StartupRefused) as refused:
        check_settings([Needs, KeywordOnly], {"alert_timer": 15})

    message = str(refused.value)
    assert "`alert_threshold`" in message
    assert "`ign`" in message
    assert "Needs" in message
    assert "KeywordOnly" in message
    assert "`alert_timer`" not in message
