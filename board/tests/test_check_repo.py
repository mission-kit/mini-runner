"""check-repo.sh and the start refusal in the control scripts, against fake `gh` and `glab` binaries.

The fakes answer `api <path>` from JSON files in a fixture directory, so no test touches the network.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
CHECK = REPO / "scripts" / "check-repo.sh"
FAKE_API = """#!/bin/sh
# fake gh/glab: `api [--hostname H] <path>` prints $FIXTURES/<path with / as _>.json or fails
[ "$1" = api ] || exit 2
shift
[ "$1" = --hostname ] && shift 2
f="$FIXTURES/$(printf %s "$1" | sed 's|[/?=&%]|_|g').json"
[ -f "$f" ] && cat "$f" || exit 1
"""
FAKE_PROOT = "#!/bin/sh\nsleep 300\n"
# fake curl: records its arguments, one call per line, and fails like curl -f on an HTTP error
FAKE_CURL = """#!/bin/sh
printf '%s\\n' "$*" >>"$CURL_LOG"
exit 22
"""
FAKE_TOKEN = "fake-gitlab-token"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mr-check-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fix = self.tmp / "fixtures"
        self.fix.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name in ("gh", "glab"):
            (self.bin / name).write_text(FAKE_API)
            (self.bin / name).chmod(0o755)
        self.env = {**os.environ, "FIXTURES": str(self.fix), "MINIRUNNER_GH": str(self.bin / "gh"),
                    "MINIRUNNER_GLAB": str(self.bin / "glab"), "GH_TOKEN": "", "GITLAB_TOKEN": ""}
        self.env.pop("GITLAB_HOST", None)

    def put(self, path, body):
        name = path
        for ch in "/?=&%":
            name = name.replace(ch, "_")
        (self.fix / f"{name}.json").write_text(json.dumps(body))

    def github(self, repo, visibility, policy=None):
        self.put(f"repos/{repo}", {"visibility": visibility, "parent": {"visibility": "public"}})
        if policy:
            self.put(f"repos/{repo}/actions/permissions/fork-pr-contributor-approval", {"approval_policy": policy})

    def gitlab(self, project, visibility, parent=True, runners=()):
        pid = project.replace("/", "%2F")
        self.put(f"projects/{pid}", {"visibility": visibility,
                                     "ci_allow_fork_pipelines_to_run_in_parent_project": parent})
        self.put(f"projects/{pid}/runners?per_page=100", list(runners))

    def check(self, *targets, env=None):
        return subprocess.run(["sh", str(CHECK), *targets], capture_output=True, text=True, env=env or self.env)

    def token_without_glab(self):
        """GITLAB_TOKEN set, `glab` absent and a recording fake curl first on PATH: the curl path."""
        (self.bin / "curl").write_text(FAKE_CURL)
        (self.bin / "curl").chmod(0o755)
        self.curl_log = self.tmp / "curl.log"
        self.env.update(GITLAB_TOKEN=FAKE_TOKEN, MINIRUNNER_GLAB=str(self.bin / "absent"),
                        CURL_LOG=str(self.curl_log), PATH=f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}")

    def curl_calls(self):
        return self.curl_log.read_text().splitlines() if self.curl_log.exists() else []


class CheckRepo(Base):
    def test_private_github_repo_passes(self):
        self.github("acme/app", "private")
        r = self.check("acme/app")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("ok acme/app: private", r.stdout)

    def test_public_repo_needs_approval_for_all_external_contributors(self):
        self.github("acme/web", "public", "all_external_contributors")
        self.github("acme/open", "public", "first_time_contributors")
        self.assertEqual(self.check("acme/web").returncode, 0)
        r = self.check("acme/open")
        self.assertEqual(r.returncode, 1)
        self.assertIn("UNSAFE acme/open", r.stdout)
        self.assertIn("gh api -X PUT repos/acme/open/actions/permissions/fork-pr-contributor-approval "
                      "-f approval_policy=all_external_contributors", r.stdout)

    def test_one_unsafe_repo_fails_the_whole_call(self):
        self.github("acme/app", "private")
        self.github("acme/open", "public", "first_time_contributors_new_to_github")
        self.assertEqual(self.check("acme/app", "acme/open").returncode, 1)

    def test_unreadable_is_unverified_not_safe(self):
        r = self.check("acme/missing")
        self.assertEqual(r.returncode, 3)
        self.assertIn("UNVERIFIED acme/missing", r.stdout)
        self.github("acme/web", "public")  # policy endpoint unreadable (no admin read)
        self.assertEqual(self.check("acme/web").returncode, 3)

    def test_no_client_and_no_token_is_unverified(self):
        env = {**self.env, "MINIRUNNER_GH": str(self.bin / "absent")}
        self.assertEqual(self.check("acme/app", env=env).returncode, 3)

    def test_bad_targets_are_usage_errors(self):
        for bad in ("acme", "acme/app/extra", "acme/app;id", "gitlab:solo", "gitlab:/x/y"):
            self.assertEqual(self.check(bad).returncode, 2, bad)
        self.assertEqual(self.check().returncode, 2)

    def test_gitlab_private_passes_and_reports_an_instance_runner(self):
        self.gitlab("acme/tools/api", "private", runners=[{"runner_type": "instance_type"}])
        r = self.check("gitlab:acme/tools/api")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("ok gitlab:acme/tools/api: private", r.stdout)
        self.assertIn("instance runner", r.stdout)

    def test_gitlab_public_passes_with_the_member_gate_and_prints_the_stricter_setting(self):
        self.gitlab("acme/site", "public", parent=True, runners=[{"runner_type": "project_type"}])
        r = self.check("gitlab:acme/site")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("only when a project member starts it", r.stdout)
        self.assertIn("ci_allow_fork_pipelines_to_run_in_parent_project=false", r.stdout)
        self.assertNotIn("instance runner", r.stdout)
        self.gitlab("acme/site", "public", parent=False)
        self.assertIn("never run in this project", self.check("gitlab:acme/site").stdout)

    def test_gitlab_unreadable_is_unverified(self):
        self.assertEqual(self.check("gitlab:acme/none").returncode, 3)

    def test_gitlab_token_without_a_named_host_is_never_sent(self):
        self.token_without_glab()
        r = self.check("gitlab:acme/api")
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn("UNVERIFIED gitlab:acme/api", r.stdout)
        self.assertIn("GITLAB_HOST", r.stdout)
        self.assertEqual(self.curl_calls(), [])

    def test_gitlab_token_goes_to_the_named_host_only(self):
        self.token_without_glab()
        for host in ("gitlab.example.com", "gitlab.com"):
            self.curl_log.unlink(missing_ok=True)
            self.check("gitlab:acme/api", env={**self.env, "GITLAB_HOST": host})
            calls = self.curl_calls()
            self.assertTrue(calls, host)
            for call in calls:
                self.assertIn(f"https://{host}/api/v4/projects/acme%2Fapi", call)


@unittest.skipUnless(shutil.which("setsid"), "needs setsid")
class StartRefusal(Base):
    def setUp(self):
        super().setUp()
        (self.bin / "proot-distro").write_text(FAKE_PROOT)
        (self.bin / "proot-distro").chmod(0o755)
        self.run_dir = self.tmp / "run"
        self.env.update(HOME=str(self.tmp), MINIRUNNER_HOME=str(self.tmp), MINIRUNNER_RUN=str(self.run_dir),
                        PATH=f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}")
        self.addCleanup(self.stop_all)

    def ctl(self, script, verb, **extra):
        return subprocess.run(["sh", str(REPO / "scripts" / script), verb], capture_output=True, text=True,
                              env={**self.env, **extra}, timeout=60)

    def stop_all(self):
        for f in self.run_dir.glob("*.pid") if self.run_dir.exists() else ():
            try:
                os.killpg(int(f.read_text()), 9)
            except (OSError, ValueError):
                pass

    def test_github_runner_for_an_unsafe_public_repo_is_not_started(self):
        self.github("acme/open", "public", "first_time_contributors")
        self.github("acme/app", "private")
        r = self.ctl("gh-runners-ctl.sh", "start", GH_RUNNER_IDS="open app",
                     GH_RUNNER_REPOS="open=acme/open app=acme/app")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("gh-open not started", r.stdout)
        self.assertIn("gh-app started", r.stdout)
        self.assertFalse((self.run_dir / "gh-open.pid").exists())
        self.assertTrue((self.run_dir / "gh-app.pid").exists())

    def test_a_repo_that_passed_before_starts_without_network_and_a_new_one_does_not(self):
        self.github("acme/app", "private")
        env = dict(GH_RUNNER_IDS="app", GH_RUNNER_REPOS="app=acme/app")
        self.assertEqual(self.ctl("gh-runners-ctl.sh", "start", **env).returncode, 0)
        self.ctl("gh-runners-ctl.sh", "stop", **env)
        offline = dict(env, MINIRUNNER_GH=str(self.bin / "absent"))
        r = self.ctl("gh-runners-ctl.sh", "start", **offline)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("passed before", r.stdout)
        self.ctl("gh-runners-ctl.sh", "stop", **env)
        r = self.ctl("gh-runners-ctl.sh", "start", GH_RUNNER_IDS="new", GH_RUNNER_REPOS="new=acme/new",
                     MINIRUNNER_GH=str(self.bin / "absent"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("never verified", r.stdout)

    def test_gitlab_runner_checks_its_projects(self):
        self.gitlab("acme/api", "private")
        r = self.ctl("runner-ctl.sh", "start", GITLAB_RUNNER_PROJECTS="acme/api")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.run_dir / "runner.checked").exists())
        self.ctl("runner-ctl.sh", "stop")
        r = self.ctl("runner-ctl.sh", "start", GITLAB_RUNNER_PROJECTS="acme/unknown")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("never verified", r.stdout)

    def test_gitlab_host_from_the_env_file_reaches_the_check(self):
        # set in mini-runner.env without export, as the example does
        (self.tmp / "mini-runner.env").write_text('GITLAB_RUNNER_PROJECTS="acme/api"\nGITLAB_HOST=gitlab.example.com\n')
        self.token_without_glab()
        r = self.ctl("runner-ctl.sh", "start")
        self.assertNotEqual(r.returncode, 0, r.stdout)  # the fake curl reads nothing: never verified
        calls = self.curl_calls()
        self.assertTrue(calls, r.stdout)
        for call in calls:
            self.assertIn("https://gitlab.example.com/api/v4/", call)
            self.assertNotIn("https://gitlab.com/", call)

    def test_glab_is_asked_about_the_host_from_the_env_file(self):
        (self.tmp / "mini-runner.env").write_text('GITLAB_RUNNER_PROJECTS="acme/api"\nGITLAB_HOST=gitlab.example.com\n')
        hosts = self.tmp / "glab-hosts"
        (self.bin / "glab").write_text(f'#!/bin/sh\nprintf "%s\\n" "$3" >>"{hosts}"\n' + FAKE_API.split("\n", 1)[1])
        self.gitlab("acme/api", "private")
        r = self.ctl("runner-ctl.sh", "start")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(set(hosts.read_text().split()), {"gitlab.example.com"})


if __name__ == "__main__":
    unittest.main()
