"""
The consumables' check of what is left (`UseAndCheckConsumable`), on a Bot's
data with its Providers, through the stand-in perception (`serving`).
"""

import numpy as np
import pytest
from pytest_mock import MockerFixture

from botting.screen import Frame, Reading
from maple.decision_makers import PetFood

from . import serving
from .serving import assemble, serve

FRAME = Frame(np.zeros((4, 6, 3), np.uint8), (6, 4), 0.0, True, True)


def test_the_check_reads_the_latest_frame_and_captures_nothing(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    """
    A refresh of the frame would block the loop for a pass or two (#721): the
    quick slots are read on the latest Observation's frame. The stand-in's
    frame is kept for an hour, so only a refresh would capture.
    """
    monkeypatch.setattr(serving, "FRAME_REFRESH", 3600.0)
    reader = mocker.Mock()
    reader.read.return_value = Reading.unsure(0.0, "a stand-in")
    served = serve(
        monkeypatch, pipe=mocker.Mock(), frames=lambda: FRAME, quick_slots=reader
    )
    assemble(served, PetFood)
    food = PetFood({}, served.data, mocker.Mock())  # pyright: ignore[reportArgumentType] - no Manager needed
    food.read(serving.FRAME)  # the latest Observation's frame, as the task keeps one
    grabs = served.client.grabs
    reads = reader.read.call_count

    food._check_remaining_consumables()  # pyright: ignore[reportPrivateUsage]
    food._check_remaining_consumables()  # pyright: ignore[reportPrivateUsage]

    assert served.client.grabs == grabs
    assert reader.read.call_count == reads + 2
