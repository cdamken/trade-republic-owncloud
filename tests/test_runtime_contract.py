"""
The library contract of python/fetch_wrapper.py, checked against a real
tr-trade-api checkout (no network).

`python/check_runtime.py` lists every library name, parameter and field the
wrapper uses. Here it runs against the library source next to this repo
(`../tr-trade-api/src`, or `TR_LIB_SRC`). If no checkout is found the test is
skipped, not passed: the deploy runs the same check against the server runtime.

It also reads fetch_wrapper.py for the calls that the first port got wrong, so
they cannot come back unnoticed.

Run with:  python3 -m unittest discover -s tests/
"""
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK = REPO_ROOT / 'python' / 'check_runtime.py'
WRAPPER = REPO_ROOT / 'python' / 'fetch_wrapper.py'


def _lib_src():
    cand = os.environ.get('TR_LIB_SRC') or str(REPO_ROOT.parent / 'tr-trade-api' / 'src')
    return cand if (Path(cand) / 'tr_trade' / '__init__.py').is_file() else None


def _lib_deps_available() -> bool:
    try:
        import certifi  # noqa: F401
        import requests  # noqa: F401
        import websockets  # noqa: F401
    except ImportError:
        return False
    return True


class RuntimeContract(unittest.TestCase):
    @unittest.skipUnless(_lib_src(), 'no tr-trade-api checkout next to this repo (set TR_LIB_SRC)')
    @unittest.skipUnless(_lib_deps_available(), 'requests/websockets/certifi not installed in this Python')
    def test_library_has_everything_the_wrapper_uses(self):
        env = dict(os.environ, PYTHONPATH=_lib_src())
        r = subprocess.run([sys.executable, str(CHECK)], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
        self.assertIn('OK: tr_trade', r.stdout)

    def test_check_fails_cleanly_without_the_library(self):
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'PYTHONPATH': '', 'PYTHONNOUSERSITE': '1'}
        r = subprocess.run([sys.executable, '-S', str(CHECK)], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 1, msg=r.stdout + r.stderr)
        self.assertIn('MISSING: tr_trade is not importable', r.stdout)


class WrapperCallSites(unittest.TestCase):
    """The five calls of the first port that do not exist in tr-trade-api."""

    def setUp(self):
        self.src = WRAPPER.read_text(encoding='utf-8')

    def test_no_default_pair_helper(self):
        self.assertNotIn('.default_pair()', self.src)
        self.assertNotIn('securities_account_number', self.src)

    def test_cookies_are_loaded_through_transport(self):
        self.assertNotRegex(self.src, r'cookies\.load_cookies\(')
        self.assertIn('from tr_trade.transport import TrWebSocket, load_cookies', self.src)

    def test_fetch_one_is_a_function_not_a_websocket_method(self):
        self.assertNotIn('ws.fetch_one(', self.src)

    def test_savings_plans_are_read_as_dataclasses(self):
        body = self.src[self.src.index('plans = sp.list_plans(prof)'):]
        body = body[body.index('    for p in plans:'):]
        body = body[:body.index('rows.sort(')]
        self.assertNotRegex(body, r'\bp\.get\(')

    def test_login_returns_the_profile(self):
        self.assertNotRegex(self.src, r'return (tr\["TrClient"\]|TrClient)\(prof\)')

    def test_no_rotating_ping_on_the_shared_session(self):
        # account.ping() hits the session endpoint (rotates cookies) without
        # saving the jar; on a session shared with tr_trade that leaves stale
        # cookies on disk for the other app.
        self.assertNotRegex(self.src, r'\.ping\(')

    def test_active_profile_is_only_set_when_created(self):
        m = re.search(r'except tr\["ProfileNotFound"\]:\n(\s+)prof = profiles\.create\([^\n]*\n\1profiles\.set_active\(phone\)', self.src)
        self.assertIsNotNone(m)
        self.assertEqual(self.src.count('profiles.set_active('), 1)


if __name__ == '__main__':
    unittest.main()
