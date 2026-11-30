"""actions-usage.sh against a fake `gh` that answers `api <path>` from JSON fixtures.

Every account, repository and amount here is invented; no test touches the network.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO / "scripts" / "actions-usage.sh"
FAKE_GH = """#!/bin/sh
# fake gh: `api <path>` prints $FIXTURES/<path with / ? = & as _>.json or fails
[ "$1" = api ] || exit 2
f="$FIXTURES/$(printf %s "$2" | sed 's|[/?=&%]|_|g').json"
[ -f "$f" ] && cat "$f" || exit 1
"""


def item(repo, sku, minutes, price, discount=None, product="Actions", unit="minutes", day="2026-10-01"):
    gross = round(minutes * price, 6)
    discount = gross if discount is None else discount
    row = {"date": day, "product": product, "sku": sku, "quantity": minutes, "unitType": unit,
           "pricePerUnit": price, "grossAmount": gross, "discountAmount": discount,
           "netAmount": round(gross - discount, 6)}
    if repo:
        row["repositoryName"] = repo
    return row


class ActionsUsage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mr-usage-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fix = self.tmp / "fixtures"
        self.fix.mkdir()
        gh = self.tmp / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.env = {**os.environ, "FIXTURES": str(self.fix), "MINIRUNNER_GH": str(gh), "GH_TOKEN": ""}
        self.env.pop("MINIRUNNER_LINUX_RATE", None)

    def put(self, path, body):
        name = path
        for ch in "/?=&%":
            name = name.replace(ch, "_")
        (self.fix / f"{name}.json").write_text(json.dumps(body))

    def usage(self, items, account="users/example-user", year=2026, month=10):
        self.put(f"{account}/settings/billing/usage?year={year}&month={month}", {"usageItems": items})

    def artifacts(self, repo, rows, page=1):
        self.put(f"repos/{repo}/actions/artifacts?per_page=100&page={page}",
                 {"total_count": len(rows), "artifacts": rows})

    def run_script(self, *args):
        return subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, env=self.env, timeout=60)

    def line(self, out, repo, sku):
        hits = [ln for ln in out.splitlines() if ln.split()[:2] == [repo, sku]]
        self.assertEqual(len(hits), 1, out)
        return hits[0]

    def test_billed_and_included_lines_are_marked(self):
        self.usage([
            item("example/app", "Actions Linux", 600, 0.006),
            item("example/app", "Actions Linux", 400, 0.006, day="2026-10-02"),
            item("example/web", "actions_windows", 300, 0.010, discount=1.0),
        ])
        self.artifacts("example/app", [])
        self.artifacts("example/web", [])
        r = self.run_script("user:example-user", "2026-10")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        app = self.line(r.stdout, "example/app", "actions_linux")
        self.assertIn(" 1000 ", app)
        self.assertTrue(app.rstrip().endswith("included"), app)
        web = self.line(r.stdout, "example/web", "actions_windows")
        self.assertIn("BILLED (part included)", web)
        self.assertIn("2.000", web)  # net: 3.000 gross minus 1.000 discount
        self.assertIn("Billed lines (NET above zero): 1, 2.000 USD. Included lines (discount covers gross): 1.",
                      r.stdout)

    def test_nothing_billed_exits_zero(self):
        self.usage([item("example/app", "actions_linux", 50, 0.006)])
        self.artifacts("example/app", [])
        self.assertEqual(self.run_script("user:example-user", "2026-10").returncode, 0)

    def test_macos_rate_is_shown_against_the_linux_rate(self):
        self.usage([
            item("example/app", "actions_linux", 100, 0.006),
            item("example/app", "Actions macOS", 100, 0.062, discount=0),
        ], account="organizations/example-org")
        self.artifacts("example/app", [])
        r = self.run_script("org:example-org", "2026-10")
        mac = self.line(r.stdout, "example/app", "actions_macos")
        self.assertIn(" macOS ", mac)
        self.assertIn("10.3x", mac)
        self.assertTrue(mac.rstrip().endswith("BILLED"), mac)
        self.assertIn("1.0x", self.line(r.stdout, "example/app", "actions_linux"))

    def test_ratio_falls_back_to_the_configured_linux_rate_or_a_dash(self):
        self.usage([item("example/app", "actions_macos", 10, 0.062)])
        self.artifacts("example/app", [])
        self.assertIn(" - ", self.line(self.run_script("user:example-user", "2026-10").stdout,
                                       "example/app", "actions_macos"))
        self.env["MINIRUNNER_LINUX_RATE"] = "0.006"
        self.assertIn("10.3x", self.line(self.run_script("user:example-user", "2026-10").stdout,
                                         "example/app", "actions_macos"))

    def test_storage_rows_are_not_minutes(self):
        self.usage([
            item("example/app", "actions_linux", 10, 0.006),
            item("example/app", "Actions Storage", 5, 0.0003, unit="GigabyteHours"),
            item("example/app", "Copilot", 1, 1.0, product="Copilot"),
        ])
        self.artifacts("example/app", [])
        r = self.run_script("user:example-user", "2026-10")
        self.assertNotIn("actions_storage", r.stdout)
        self.assertIn("Other Actions rows in the report (not minutes, e.g. storage): 1,", r.stdout)

    def test_artifact_sum_skips_expired_ones(self):
        self.usage([item("example/app", "actions_linux", 10, 0.006)])
        self.artifacts("example/app", [
            {"size_in_bytes": 1048576, "expired": False},
            {"size_in_bytes": 524288, "expired": False},
            {"size_in_bytes": 999999999, "expired": True},
        ])
        r = self.run_script("user:example-user", "2026-10")
        art = [ln for ln in r.stdout.splitlines() if ln.startswith("example/app ") and "MiB" in ln]
        self.assertEqual(len(art), 1, r.stdout)
        self.assertEqual(art[0].split()[1:4], ["2", "1572864", "1.5"])

    def test_artifacts_are_read_across_pages_and_for_extra_repos(self):
        self.usage([])
        self.artifacts("example/lib", [{"size_in_bytes": 10, "expired": False}] * 100, page=1)
        self.artifacts("example/lib", [{"size_in_bytes": 10, "expired": False}] * 5, page=2)
        r = self.run_script("user:example-user", "2026-10", "example/lib")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("No Actions minutes in this report.", r.stdout)
        art = [ln for ln in r.stdout.splitlines() if ln.startswith("example/lib ")]
        self.assertEqual(art[0].split()[1:3], ["105", "1050"])

    def test_unreadable_report_or_artifacts_is_unverified(self):
        r = self.run_script("org:example-org", "2026-10")
        self.assertEqual(r.returncode, 3)
        self.assertIn("UNVERIFIED org:example-org", r.stdout)
        self.usage([item("example/app", "actions_linux", 10, 0.006)])
        r = self.run_script("user:example-user", "2026-10")
        self.assertEqual(r.returncode, 3)
        self.assertIn("UNVERIFIED example/app", r.stdout)

    def test_usage_errors(self):
        for args in ((), ("example-user",), ("user:",), ("user:bad/name",), ("user:example-user", "2026-13"),
                     ("user:example-user", "2026-10", "example"), ("org:example-org", "example/app;id")):
            r = self.run_script(*args)
            self.assertEqual(r.returncode, 2, args)
        self.assertIn("usage:", self.run_script().stderr)

    def test_help(self):
        r = self.run_script("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("user:NAME for a personal account", r.stdout)
        self.assertNotIn("set -u", r.stdout)


if __name__ == "__main__":
    unittest.main()
