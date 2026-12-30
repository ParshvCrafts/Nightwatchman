import pytest
from shop.page import best_first, label, render
from shop.ratings import average

SENCHA = {"name": "Sencha", "reviews": [{"stars": 5}, {"stars": 4}]}
EARL_GREY = {"name": "Earl Grey", "reviews": [{"stars": 3}]}


def test_average_is_rounded_to_one_decimal():
    assert average([{"stars": 5}, {"stars": 4}, {"stars": 4}]) == 4.3


def test_a_review_without_stars_is_an_error():
    with pytest.raises(KeyError):
        average([{"text": "lovely"}])


def test_label_shows_the_rating():
    assert label(SENCHA) == "4.5 stars"


def test_best_tea_comes_first():
    assert best_first([EARL_GREY, SENCHA]) == [SENCHA, EARL_GREY]


def test_page_lists_every_tea():
    assert render([EARL_GREY, SENCHA]) == "Sencha: 4.5 stars\nEarl Grey: 3.0 stars"
