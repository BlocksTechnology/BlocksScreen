"""MoonRest makes a rejected Moonraker login visible in the log."""

import logging
from unittest.mock import patch

import pytest
import requests

from BlocksScreen.lib.moonrest import MoonRest


def _response(status: int) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp.url = "http://h:7125/access/oneshot_token"
    return resp


@pytest.mark.parametrize(
    ("status", "level"),
    [(401, logging.WARNING), (403, logging.WARNING), (500, logging.INFO)],
)
def test_rejected_login_is_logged_as_warning(status, level, caplog):
    rest = MoonRest(host="h", port=7125)
    caplog.set_level(logging.INFO, logger="BlocksScreen.lib.moonrest")
    with patch(
        "BlocksScreen.lib.moonrest.requests.get", return_value=_response(status)
    ):
        assert rest.get_oneshot_token() is None
    assert [r.levelno for r in caplog.records] == [level]
