"""Run: python -m unittest discover -s tests   (stdlib only)"""

import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
from access import AccessList, parse_ip  # noqa: E402

logging.getLogger("uvicorn.error").setLevel(logging.CRITICAL)

FILE = """
# YTSucks access list
token  secret-one          # TogetherTunes
token  secret-two
allow  192.168.1.0/24      # home LAN
allow  10.0.0.5
allow  2001:db8::/32
proxy  172.18.0.2          # reverse proxy
"""


class AccessListTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "access.txt"
        self.path.write_text(FILE)
        self.acl = AccessList(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def ok(self, peer, token=None, xff=None):
        return self.acl.allows(self.acl.client_ip(peer, xff), token)

    # --- IP ranges

    def test_allowed_range_needs_no_token(self):
        self.assertTrue(self.ok("192.168.1.42"))
        self.assertTrue(self.ok("10.0.0.5"))
        self.assertTrue(self.ok("2001:db8::1"))

    def test_ipv4_mapped_ipv6_peer_counts_as_ipv4(self):
        self.assertTrue(self.ok("::ffff:192.168.1.42"))

    def test_outside_range_needs_token(self):
        self.assertFalse(self.ok("192.168.2.1"))
        self.assertFalse(self.ok("10.0.0.6"))
        self.assertFalse(self.ok("2001:db9::1"))

    # --- tokens

    def test_any_listed_token_works_from_outside(self):
        self.assertTrue(self.ok("203.0.113.9", "secret-one"))
        self.assertTrue(self.ok("203.0.113.9", "secret-two"))

    def test_wrong_or_missing_token_rejected(self):
        self.assertFalse(self.ok("203.0.113.9", "secret"))
        self.assertFalse(self.ok("203.0.113.9", ""))
        self.assertFalse(self.ok("203.0.113.9", None))

    def test_env_token_still_accepted(self):
        acl = AccessList(self.path, env_token="from-env")
        self.assertTrue(acl.allows(parse_ip("203.0.113.9"), "from-env"))
        self.assertTrue(acl.allows(parse_ip("203.0.113.9"), "secret-one"))

    # --- X-Forwarded-For

    def test_xff_ignored_from_untrusted_peer(self):
        # A client can't claim to be on the LAN by sending the header itself.
        self.assertFalse(self.ok("203.0.113.9", xff="192.168.1.42"))

    def test_xff_used_from_trusted_proxy(self):
        self.assertTrue(self.ok("172.18.0.2", xff="192.168.1.42"))
        self.assertFalse(self.ok("172.18.0.2", xff="203.0.113.9"))

    def test_xff_spoofed_left_entries_ignored(self):
        # Client sent "X-Forwarded-For: 192.168.1.42"; the proxy appended the
        # real address. Only the rightmost non-proxy hop counts.
        self.assertFalse(self.ok("172.18.0.2", xff="192.168.1.42, 203.0.113.9"))

    def test_xff_chain_of_proxies(self):
        self.acl.path.write_text(FILE + "proxy 172.18.0.3\n")
        bump(self.acl.path)
        self.assertTrue(self.ok("172.18.0.2", xff="192.168.1.42, 172.18.0.3"))

    def test_proxy_star_trusts_any_peer_and_takes_rightmost(self):
        self.path.write_text("token t\nallow 192.168.1.0/24\nproxy *\n")
        bump(self.path)
        self.assertTrue(self.ok("172.17.0.1", xff="192.168.1.42"))
        self.assertFalse(self.ok("172.17.0.1", xff="203.0.113.9"))
        # A client-supplied entry on the left is still ignored.
        self.assertFalse(self.ok("172.17.0.1", xff="192.168.1.42, 203.0.113.9"))
        # No header: the peer itself is the caller.
        self.assertFalse(self.ok("172.17.0.1"))

    def test_proxy_star_still_skips_listed_proxies(self):
        self.path.write_text("allow 192.168.1.0/24\nproxy *\nproxy 10.9.0.0/16\n")
        bump(self.path)
        self.assertTrue(self.ok("172.17.0.1", xff="192.168.1.42, 10.9.0.3"))

    def test_malformed_xff_falls_back_to_proxy_address(self):
        self.assertFalse(self.ok("172.18.0.2", xff="not-an-ip"))

    # --- open / closed

    def test_no_file_and_no_env_token_is_open(self):
        acl = AccessList(Path(self.tmp.name) / "missing.txt")
        self.assertTrue(acl.allows(parse_ip("203.0.113.9"), None))

    def test_only_ranges_means_outsiders_rejected(self):
        self.path.write_text("allow 192.168.1.0/24\n")
        bump(self.path)
        self.assertFalse(self.ok("203.0.113.9", "anything"))
        self.assertTrue(self.ok("192.168.1.1"))

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_unreadable_file_fails_closed(self):
        self.path.chmod(0)
        try:
            acl = AccessList(self.path)
            self.assertFalse(acl.allows(parse_ip("192.168.1.42"), None))
            self.assertFalse(acl.allows(parse_ip("203.0.113.9"), None))
        finally:
            self.path.chmod(0o600)

    def test_bad_lines_are_skipped_not_fatal(self):
        self.path.write_text("allow not-a-network\nbogus line here\ntoken\ntoken good\n")
        bump(self.path)
        self.assertTrue(self.ok("203.0.113.9", "good"))
        self.assertFalse(self.ok("203.0.113.9", None))

    # --- reload

    def test_changes_are_picked_up_without_restart(self):
        self.assertFalse(self.ok("203.0.113.9", "new-token"))
        self.path.write_text(FILE + "token new-token\n")
        bump(self.path)
        self.assertTrue(self.ok("203.0.113.9", "new-token"))
        self.path.write_text("token only-this\n")
        bump(self.path)
        self.assertFalse(self.ok("192.168.1.42"))  # range removed


def bump(path: Path) -> None:
    """Make sure the mtime visibly changes even on coarse-grained filesystems."""
    t = time.time() + 5
    os.utime(path, (t, t))


if __name__ == "__main__":
    unittest.main()
