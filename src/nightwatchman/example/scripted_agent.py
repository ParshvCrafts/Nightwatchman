"""A stand-in for a coding agent: no model, always the same answer. It lets `nightwatchman demo --scripted` and the
tests run the whole path without a key."""
import json
import pathlib
import sys

task = sys.stdin.read()
out = pathlib.Path("/work/out")
if "review.json" in task:
    (out / "review.json").write_text(json.dumps({"verdict": "approve", "problems": []}))
    sys.exit()

ratings = pathlib.Path("shop/ratings.py")
ratings.write_text(ratings.read_text().replace(
    '''    """The average number of stars, to one decimal."""
''', '''    """The average number of stars, to one decimal, or None without reviews."""
    if not reviews:
        return None
'''))
page = pathlib.Path("shop/page.py")
page.write_text(page.read_text().replace(
    '''    """Highest rating first."""
    return sorted(teas, key=lambda tea: average(tea["reviews"]), reverse=True)''',
    '''    """Highest rating first, teas without a rating last."""
    return sorted(teas, key=lambda tea: average(tea["reviews"]) or 0, reverse=True)'''))
tests = pathlib.Path("tests/test_page.py")
tests.write_text(tests.read_text() + '''

def test_a_tea_without_reviews_is_new_and_comes_last():
    fresh = {"name": "Matcha", "reviews": []}
    assert render([fresh, EARL_GREY]) == "Earl Grey: 3.0 stars\\nMatcha: New"
''')
(out / "report.json").write_text(json.dumps({
    "status": "fixed",
    "cause": "average() divides by the number of reviews, which is zero for a tea nobody has reviewed yet.",
    "summary": "Show a tea without reviews as New instead of failing the page",
    "test": "tests/test_page.py::test_a_tea_without_reviews_is_new_and_comes_last"}))
