from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.response import addinfourl

import cowork
from cowork import cli, config, update_check as updates


class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = self.root / "update_check.json"
        for context in (
            patch.object(config, "STATE_DIR", self.root),
            patch.dict(os.environ, CI="", COWORK_NO_UPDATE_CHECK="", COWORK_MCP_PID_FILE=str(self.root / "pid")),
        ):
            context.start()
            self.addCleanup(context.stop)
        self.url = "https://github.com/stilljade/cowork-compendium/releases/tag/v3.10.0"
        self.opener = Mock(side_effect=self.redirect(self.url))

    def redirect(self, url, code=302):
        headers = {} if url is None else {"Location": url}
        return HTTPError(updates.RELEASES_PAGE_URL, code, "redirect", headers, io.BytesIO())

    def response(self):
        return addinfourl(io.BytesIO(), {}, self.url + "#notes", 200)

    def check(self, now=100, version="v3.9.0"):
        return updates.check_for_update(current_version=version, now=now, opener=self.opener)

    def test_semver(self):
        self.assertEqual(updates.parse_semver("v0.12.3"), (0, 12, 3))
        self.assertEqual(updates.parse_semver("1.0.0"), (1, 0, 0))
        for invalid in (None, 1, "", "V1.2.3", "01.2.3", "-1.2.3", "1.2", "1.2.3.4",
                        " 1.2.3", "1.2.3\n", "1.2.3-rc1", "1.2.3+build", "１.2.3"):
            self.assertIsNone(updates.parse_semver(invalid), invalid)
            self.assertIsNone(self.check(version=invalid))
        self.opener.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_update_and_cache_expiry(self):
        redirect = self.redirect(self.url + "?source=latest#notes")
        response = self.response()
        self.opener.side_effect = [redirect, response]
        info = self.check()
        self.assertTrue(redirect.closed)
        self.assertEqual(info, {
            "current_version": "3.9.0", "latest_version": "3.10.0", "release_url": self.url,
            "upgrade_command": "git pull && python3 -B manage.py doctor",
        })
        request, = self.opener.call_args.args
        self.assertEqual(request.full_url, "https://github.com/stilljade/cowork-compendium/releases/latest")
        self.assertEqual(request.get_method(), "HEAD")
        self.assertEqual(request.get_header("User-agent"), "cowork-compendium/v3.9.0")
        self.assertEqual(self.opener.call_args.kwargs, {"timeout": 2.5})
        self.assertEqual(self.check(100 + 86399), info)
        self.assertIsNone(self.check(101, "3.10.0"))
        self.opener.assert_called_once()
        self.assertEqual(self.check(100 + 86400), info)
        self.assertTrue(response.closed)
        self.assertEqual(self.opener.call_count, 2)

    def test_same_or_older(self):
        for version in ("3.10.0", "4.0.0"):
            self.assertIsNone(self.check(version=version))

    def test_failure_cache_and_retry(self):
        for failure in (TimeoutError(), URLError("offline"), self.redirect(self.url, 403),
                        self.redirect(self.url, 500), self.redirect(None),
                        self.redirect(self.url.replace("v3.10.0", "v4.0.0-beta"))):
            self.cache.unlink(missing_ok=True)
            self.opener = Mock(side_effect=[failure, self.response()])
            self.assertIsNone(self.check())
            if isinstance(failure, HTTPError):
                self.assertTrue(failure.closed)
            self.assertEqual(json.loads(self.cache.read_text()), {
                "checked_at": 100, "latest_version": None, "release_url": None,
            })
            self.assertIsNone(self.check(3699))
            self.opener.assert_called_once()
            self.assertEqual(self.check(3700)["latest_version"], "3.10.0")
            self.assertEqual(self.opener.call_count, 2)

    def test_disabled(self):
        for name in ("COWORK_NO_UPDATE_CHECK", "CI"):
            for value in ("1", " True ", "YES", "On"):
                with patch.dict(os.environ, {name: value}):
                    self.assertIsNone(self.check())
        self.opener.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_untrusted_url(self):
        for url in (self.url.replace("compendium/", "compendium-fake/"), self.url + "?bad\n",
                    self.url.replace("/tag/", "/download/"), self.url + "/extra"):
            self.cache.unlink(missing_ok=True)
            self.opener.side_effect = self.redirect(url)
            self.assertIsNone(self.check())
            self.assertIsNone(json.loads(self.cache.read_text())["latest_version"])

    def test_symlink_is_neither_read_nor_replaced(self):
        target = self.root / "other"
        original = '{"checked_at":100,"latest_version":"9.0.0"}'
        target.write_text(original)
        self.cache.symlink_to(target)
        self.assertEqual(self.check()["latest_version"], "3.10.0")
        self.opener.assert_called_once()
        self.assertTrue(self.cache.is_symlink())
        self.assertEqual(target.read_text(), original)

    def test_corrupt_and_unwritable_cache(self):
        self.cache.write_text("bad")
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.assertEqual(self.check()["latest_version"], "3.10.0")
        self.assertEqual(list(self.root.iterdir()), [self.cache])
        self.assertEqual(self.cache.read_text(), "bad")

    def test_version(self):
        project = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
        version = re.search(r'^version = "([^"]+)"$', project, re.MULTILINE)[1]
        self.assertEqual(version, cowork.__version__)
        with patch.object(updates, "check_for_update") as check:
            self.assertEqual(cli.doctor()["version"], version)
            check.assert_not_called()

    def run_doctor(self, tty, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        stderr.isatty = lambda: tty
        with redirect_stdout(stdout), redirect_stderr(stderr):
            cli.main(["doctor", *args])
        self.assertEqual(json.loads(stdout.getvalue())["version"], cowork.__version__)
        return stderr.getvalue()

    def test_json_and_non_tty(self):
        with patch.object(updates, "check_for_update") as check:
            self.assertEqual(self.run_doctor(True, "--json"), "")
            self.assertEqual(self.run_doctor(False), "")
            check.assert_not_called()

    def test_interactive_doctor(self):
        info = self.check()
        with patch.object(updates, "check_for_update", return_value=info) as check:
            notice = self.run_doctor(True)
            check.assert_called_once_with()
        self.assertEqual(len(notice.splitlines()), 2)
        for part in (*info.values(), "COWORK_NO_UPDATE_CHECK=1"):
            self.assertIn(part, notice)
