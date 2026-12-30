def average(reviews):
    """The average number of stars, to one decimal."""
    return round(sum(r["stars"] for r in reviews) / len(reviews), 1)
