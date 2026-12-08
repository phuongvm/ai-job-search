"""Unit tests for tools/register_hermes_crons.py — safe idempotent Hermes cron registration."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "register_hermes_crons.py"


class RegisterHermesCronsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.hermes_home = self.tmp / "hermes"
        self.cron_dir = self.hermes_home / "cron"
        self.scripts_dir = self.hermes_home / "scripts"
        self.profiles_dir = self.hermes_home / "profiles" / "coder" / "cron"
        self.fake_repo = self.tmp / "fake_repo"
        self.fake_tools = self.fake_repo / "tools"
        self.cron_dir.mkdir(parents=True)
        self.profiles_dir.mkdir(parents=True)
        self.fake_tools.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

        # Fake runners for wrapper execution tests
        (self.fake_tools / "daily_job_hunt.py").write_text(
            "import sys\nprint('DAILY_DIGEST_OK')\nsys.exit(0)\n",
            encoding="utf-8",
        )
        (self.fake_tools / "weekly_upskill_report.py").write_text(
            "import sys\nprint('UPSKILL_ERR_DETAIL', file=sys.stderr)\nsys.exit(2)\n",
            encoding="utf-8",
        )

        self.jobs_file = self.cron_dir / "jobs.json"
        self.profile_jobs_file = self.profiles_dir / "jobs.json"
        # Synthetic test-only channel token (zero real channel IDs)
        self.synthetic_deliver = "buzz:test_channel_fixture_001,local"

        self.jobs_file.write_text(
            json.dumps(
                {
                    "jobs": [
                        {
                            "id": "briefing0001",
                            "name": "Daily briefing",
                            "enabled": True,
                            "state": "scheduled",
                            "schedule": {"kind": "cron", "expr": "0 8 * * *", "display": "0 8 * * *"},
                            "schedule_display": "0 8 * * *",
                            "deliver": self.synthetic_deliver,
                        }
                    ],
                    "updated_at": "2026-12-08T00:00:00+07:00",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        self.profile_jobs_file.write_text(
            json.dumps(
                {
                    "jobs": [
                        {
                            "id": "profjob0001",
                            "name": "Profile Check",
                            "enabled": True,
                            "state": "scheduled",
                            "schedule": {"kind": "cron", "expr": "15 7 * * *", "display": "15 7 * * *"},
                            "deliver": "local",
                        }
                    ]
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def run_reg(self, *extra_args, env_override=None, expect=0):
        env = os.environ.copy()
        env.pop("HERMES_CRON_DELIVER_TARGET", None)
        if env_override:
            env.update(env_override)
        proc = subprocess.run(
            [
                sys.executable,
                str(TOOL),
                "--jobs-file",
                str(self.jobs_file),
                "--scripts-dir",
                str(self.scripts_dir),
                "--profile-jobs-glob",
                str(self.hermes_home / "profiles" / "*" / "cron" / "jobs.json"),
                "--repo-root",
                str(self.fake_repo),
                "--interpreter",
                sys.executable,
                *extra_args,
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, expect, proc.stderr + "\n" + proc.stdout)
        return proc

    def test_missing_runners_prevents_all_writes(self):
        (self.fake_tools / "weekly_upskill_report.py").unlink()
        before = self.jobs_file.read_bytes()
        proc = self.run_reg("--apply", "--json", expect=1)
        self.assertEqual(json.loads(proc.stdout)["code"], "MISSING_RUNNER")
        self.assertEqual(self.jobs_file.read_bytes(), before)
        self.assertFalse(self.scripts_dir.exists())

    def test_defaults_follow_hermes_home_without_fixed_paths(self):
        env = os.environ.copy()
        env.pop("HERMES_CRON_DELIVER_TARGET", None)
        env["HERMES_HOME"] = str(self.hermes_home)
        before = self.jobs_file.read_bytes()
        proc = subprocess.run(
            [sys.executable, str(TOOL), "--repo-root", str(self.fake_repo), "--json"],
            env=env, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        plan = json.loads(proc.stdout)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(Path(plan["jobs_file"]), self.jobs_file)
        self.assertEqual(Path(plan["scripts_dir"]), self.scripts_dir)
        self.assertEqual({Path(path) for path in plan["audited_files"]}, {self.jobs_file, self.profile_jobs_file})
        self.assertEqual(self.jobs_file.read_bytes(), before)
        self.assertFalse(self.scripts_dir.exists())

    def test_default_dry_run_never_mutates_files_and_redacts_stdout_channel_id(self):
        before = self.jobs_file.read_bytes()
        proc = self.run_reg("--json")
        self.assertEqual(self.jobs_file.read_bytes(), before)
        self.assertFalse(self.scripts_dir.exists(), "default --dry-run must not create scripts-dir")
        # Channel token must not leak into stdout plan output
        self.assertNotIn("test_channel_fixture_001", proc.stdout)

        plan = json.loads(proc.stdout)
        self.assertTrue(plan["dry_run"])
        self.assertTrue(plan["deliver_resolved"])
        self.assertEqual(plan["collisions"], [])
        actions = {item["name"]: item["action"] for item in plan["jobs"]}
        self.assertEqual(
            actions,
            {
                "AI Job Search — Daily Hunt": "create",
                "AI Job Search — Weekly Upskill": "create",
            },
        )

    def test_registration_uses_reference_buzz_route_without_copying_inbox(self):
        doc = json.loads(self.jobs_file.read_text(encoding="utf-8"))
        reference = doc["jobs"][0]
        for deliver in (
            "buzz:test_channel_fixture_001,local,inbox",
            "inbox, buzz:test_channel_fixture_001, local",
        ):
            with self.subTest(deliver=deliver):
                reference["deliver"] = deliver
                doc["jobs"] = [
                    {"name": "Unrelated fallback", "enabled": True, "deliver": "buzz:wrong_channel"},
                    reference,
                ]
                self.jobs_file.write_text(json.dumps(doc), encoding="utf-8")
                plan = json.loads(self.run_reg("--apply", "--json").stdout)
                self.assertEqual(plan["deliver_source"], "job:Daily briefing")
                jobs = json.loads(self.jobs_file.read_text(encoding="utf-8"))["jobs"]
                managed = [j for j in jobs if j["name"].startswith("AI Job Search")]
                self.assertEqual(len(managed), 2)
                for job in managed:
                    self.assertEqual(job["deliver"], self.synthetic_deliver)
                    self.assertEqual(job["failure_deliver"], "local")
                    self.assertTrue(job["no_agent"])

    def test_ambiguous_or_extra_reference_delivery_fails_closed(self):
        for deliver in (
            "buzz:first,inbox,buzz:second",
            "buzz:first,inbox,telegram:other",
            "buzz:first,,inbox",
        ):
            with self.subTest(deliver=deliver):
                before = json.dumps({"jobs": [{"name": "Daily briefing", "deliver": deliver}]})
                self.jobs_file.write_text(before, encoding="utf-8")
                proc = self.run_reg("--apply", "--json", expect=1)
                self.assertIn("NO_BUZZ_TARGET_FOUND", proc.stdout)
                self.assertEqual(self.jobs_file.read_text(encoding="utf-8"), before)
                self.assertFalse(self.scripts_dir.exists())

    def test_missing_buzz_target_fails_closed_and_cli_deliver_arg_is_rejected(self):
        self.jobs_file.write_text(
            json.dumps({"jobs": [{"id": "a", "name": "Local only", "enabled": True, "deliver": "local"}]}),
            encoding="utf-8",
        )
        before = self.jobs_file.read_bytes()
        proc = self.run_reg("--apply", "--json", expect=1)
        self.assertIn("NO_BUZZ_TARGET_FOUND", proc.stdout + proc.stderr)
        self.assertEqual(self.jobs_file.read_bytes(), before)
        self.assertFalse(self.scripts_dir.exists())

        # Env override works when valid
        ok_env = self.run_reg(
            "--dry-run",
            "--json",
            env_override={"HERMES_CRON_DELIVER_TARGET": "buzz:env_synthetic_target"},
            expect=0,
        )
        self.assertTrue(json.loads(ok_env.stdout)["deliver_resolved"])

        # Passing --deliver on CLI argv must be rejected by argparse (exit 2)
        bad_argv = self.run_reg("--deliver", "buzz:should_not_be_accepted", expect=2)
        self.assertIn("unrecognized arguments", bad_argv.stderr)

    def test_cross_profile_step_and_sunday_schedule_collisions_fail_closed(self):
        # Put */5 7 * * * in sibling profile jobs.json -> collides with 35 7 * * *!
        self.profile_jobs_file.write_text(
            json.dumps(
                {
                    "jobs": [
                        {
                            "id": "step_collider",
                            "name": "Every 5m at 7am",
                            "enabled": True,
                            "state": "scheduled",
                            "schedule": {"kind": "cron", "expr": "*/5 7 * * *"},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        before = self.jobs_file.read_bytes()
        proc = self.run_reg("--apply", "--json", expect=1)
        self.assertIn("SCHEDULE_COLLISION", proc.stdout + proc.stderr)
        self.assertIn("step_collider", proc.stdout + proc.stderr)
        self.assertEqual(self.jobs_file.read_bytes(), before)
        self.assertFalse(self.scripts_dir.exists())

        # Sunday=7 in cron also collides with 0 20 * * 0
        self.profile_jobs_file.write_text(
            json.dumps(
                {
                    "jobs": [
                        {
                            "id": "sun7_collider",
                            "name": "Sunday 20:00 via dow 7",
                            "enabled": True,
                            "state": "scheduled",
                            "schedule": {"kind": "cron", "expr": "0 20 * * 7"},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        proc2 = self.run_reg("--apply", "--json", expect=1)
        self.assertIn("sun7_collider", proc2.stdout + proc2.stderr)

    def test_apply_is_idempotent_preserves_runtime_fields_and_wrappers_enforce_line1_cron_failure(self):
        # First --apply creates jobs + wrappers
        first = json.loads(self.run_reg("--apply", "--json").stdout)
        self.assertFalse(first["dry_run"])
        self.assertTrue((self.scripts_dir / "ai_job_hunt_daily.py").is_file())
        self.assertTrue((self.scripts_dir / "ai_job_upskill_weekly.py").is_file())

        doc = json.loads(self.jobs_file.read_text(encoding="utf-8"))
        by_name = {j["name"]: j for j in doc["jobs"]}
        daily = by_name["AI Job Search — Daily Hunt"]
        weekly = by_name["AI Job Search — Weekly Upskill"]

        for job, expected_script, expected_expr in (
            (daily, "ai_job_hunt_daily.py", "35 7 * * *"),
            (weekly, "ai_job_upskill_weekly.py", "0 20 * * 0"),
        ):
            self.assertTrue(job["no_agent"])
            self.assertEqual(job["script"], expected_script)
            self.assertNotIn("/", job["script"])
            self.assertNotIn("\\", job["script"])
            self.assertEqual(job["schedule"]["expr"], expected_expr)
            self.assertEqual(job["timezone"], "Asia/Ho_Chi_Minh")
            self.assertEqual(job["deliver"], self.synthetic_deliver)
            self.assertEqual(job["failure_deliver"], "local")

        # Populate live runtime churn fields on daily job, then re-run --apply
        daily["id"] = "fixed_live_id"
        daily["created_at"] = "2026-11-01T07:35:00+07:00"
        daily["last_run_at"] = "2026-12-08T07:35:04+07:00"
        daily["next_run_at"] = "2026-12-09T07:35:00+07:00"
        daily["repeat"] = {"times": None, "completed": 42}
        daily["last_dispatch"] = {"kind": "on_time", "lateness_seconds": 1.2}
        daily["failure_streak"] = 2
        daily["fire_claim"] = {"owner": "pid-99"}
        daily["pending_slot"] = "2026-12-08T07:35:00+07:00"
        # Force one declarative drift (prompt="stale") to test in-place update preserving runtime fields
        daily["prompt"] = "stale"
        self.jobs_file.write_text(json.dumps(doc, indent=2), encoding="utf-8")

        second = json.loads(self.run_reg("--apply", "--json").stdout)
        actions2 = {item["name"]: item["action"] for item in second["jobs"]}
        self.assertEqual(actions2["AI Job Search — Daily Hunt"], "update")
        self.assertEqual(actions2["AI Job Search — Weekly Upskill"], "unchanged")

        doc2 = json.loads(self.jobs_file.read_text(encoding="utf-8"))
        self.assertEqual(len(doc2["jobs"]), 3, "repeated --apply must never duplicate jobs")
        daily2 = next(j for j in doc2["jobs"] if j["name"] == "AI Job Search — Daily Hunt")
        self.assertEqual(daily2["prompt"], "")
        self.assertEqual(daily2["id"], "fixed_live_id")
        self.assertEqual(daily2["created_at"], "2026-11-01T07:35:00+07:00")
        self.assertEqual(daily2["last_run_at"], "2026-12-08T07:35:04+07:00")
        self.assertEqual(daily2["next_run_at"], "2026-12-09T07:35:00+07:00")
        self.assertEqual(daily2["repeat"], {"times": None, "completed": 42})
        self.assertEqual(daily2["last_dispatch"], {"kind": "on_time", "lateness_seconds": 1.2})
        self.assertEqual(daily2["failure_streak"], 2)
        self.assertEqual(daily2["fire_claim"], {"owner": "pid-99"})
        self.assertEqual(daily2["pending_slot"], "2026-12-08T07:35:00+07:00")

        # Execute generated daily wrapper (success -> verbatim stdout, exit 0)
        ok_wrap = subprocess.run(
            [sys.executable, str(self.scripts_dir / "ai_job_hunt_daily.py")],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(ok_wrap.returncode, 0)
        self.assertEqual(ok_wrap.stdout.strip(), "DAILY_DIGEST_OK")

        # Execute generated weekly wrapper (runner exits 2 -> line 1 MUST be exact '[CRON_FAILURE]')
        fail_wrap = subprocess.run(
            [sys.executable, str(self.scripts_dir / "ai_job_upskill_weekly.py")],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertNotEqual(fail_wrap.returncode, 0)
        out_lines = fail_wrap.stdout.splitlines()
        self.assertGreaterEqual(len(out_lines), 2)
        self.assertEqual(out_lines[0], "[CRON_FAILURE]")
        self.assertIn("UPSKILL_ERR_DETAIL", "\n".join(out_lines[1:]))


if __name__ == "__main__":
    unittest.main()
