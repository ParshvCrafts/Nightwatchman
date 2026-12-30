from .ratings import average


def label(tea):
    """What the page shows next to a tea: its rating, or "New" while it has none."""
    rating = average(tea["reviews"])
    return "New" if rating is None else f"{rating} stars"


def best_first(teas):
    """Highest rating first."""
    return sorted(teas, key=lambda tea: average(tea["reviews"]), reverse=True)


def render(teas):
    return "\n".join(f"{tea['name']}: {label(tea)}" for tea in best_first(teas))
