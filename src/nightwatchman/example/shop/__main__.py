import json
import logging
import sys

from .page import render

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")

with open(sys.argv[1], encoding="utf-8") as f:
    teas = json.load(f)
logging.info("rendering the shop page with %d teas", len(teas))
try:
    print(render(teas))
except Exception:
    logging.exception("the shop page failed")
