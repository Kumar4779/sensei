"""Slice 2 (#36): the grounder resolves an intent to exactly one element, from the DOM/AX structure."""

import pytest

from macpilot.coords import NormPoint
from macpilot.grounder import GroundingError, centre, ground

ELEMENTS = [
    {"ref": "e1", "role": "link", "name": "Home", "box": [10, 10, 60, 40]},
    {"ref": "e2", "role": "link", "name": "Contact us", "box": [100, 200, 300, 240]},
    {"ref": "e3", "role": "textbox", "name": "Email", "box": [100, 300, 500, 340]},
    {"ref": "e4", "role": "link", "name": "Download PDF", "box": [600, 400, 700, 430]},
    {"ref": "e5", "role": "link", "name": "Download PDF", "box": [600, 450, 700, 480]},
    {"ref": "e6", "role": "button", "name": "Send", "box": [100, 1100, 200, 1140]},
    {"ref": "e7", "role": "button", "name": "Archive", "box": [0, 0, 10, 10], "disabled": True},
]


def test_a_ref_resolves_to_its_element_with_a_normalised_centre():
    g = ground(ELEMENTS, "e3")
    assert (g.ref, g.how, g.point) == ("e3", "ref", NormPoint(300, 320))


def test_a_name_resolves_exactly_then_by_a_unique_partial_match():
    assert ground(ELEMENTS, "contact us").ref == "e2"  # exact, case-insensitive
    assert ground(ELEMENTS, "Contact").ref == "e2"  # the only partial match
    assert ground(ELEMENTS, None, "Email").ref == "e3"  # a description when no target is given


def test_an_ambiguous_or_missing_target_is_an_error_never_a_guess():
    with pytest.raises(GroundingError, match="more than one"):
        ground(ELEMENTS, "Download PDF")
    with pytest.raises(GroundingError, match="no element"):
        ground(ELEMENTS, "Checkout")


def test_a_disabled_element_and_the_wrong_role_are_refused():
    with pytest.raises(GroundingError, match="disabled"):
        ground(ELEMENTS, "e7")
    with pytest.raises(GroundingError, match="not one of"):
        ground(ELEMENTS, "e2", roles={"textbox"})


def test_an_element_out_of_view_has_no_point_until_scrolled():
    g = ground(ELEMENTS, "Send")
    assert g.point is None and not g.in_view
    assert centre([0, 0, 1000, 1000]) == NormPoint(500, 500)
