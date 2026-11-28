import logging

# Actions logs are public. These libraries log every request URL at INFO, and TfL URLs carry a profile's
# commute coordinates (and app_key, if set), so keep them at WARNING.
_QUIET = ("httpx", "httpcore", "urllib3")


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for name in _QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)
