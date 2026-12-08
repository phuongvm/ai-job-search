#!/usr/bin/env python3
"""Safe, idempotent Hermes Cron registration & scripts/ wrapper installer.

Defaults strictly to non-mutating `--dry-run`. On `--apply`, deploys thin
confinement-compliant `no_agent: true` wrapper scripts inside `--scripts-dir`
(`${HERMES_HOME}/scripts/`) and atomically upserts:
  1. `AI Job Search — Daily Hunt` (`35 7 * * *`, `ai_job_hunt_daily.py`)
  2. `AI Job Search — Weekly Upskill` (`0 20 * * 0`, `ai_job_upskill_weekly.py`)

Safety invariants:
  - Dynamic Buzz `deliver` resolution from existing `jobs.json` (or
    `HERMES_CRON_DELIVER_TARGET` env var) with zero hardcoded channel IDs and
    zero CLI argv secret acceptance; fails closed with `NO_BUZZ_TARGET_FOUND`.
  - Redacts `buzz:<id>` tokens on stdout/plan previews so channel IDs never
    leak into logs or review transcripts.
  - Full 5-field cron expression expansion (`*`, `a,b`, `a-b`, `*/n`, `a-b/n`,
    Sunday `7 -> 0`) across `--jobs-file` and `--profile-jobs-glob`.
  - Preserves all live runtime churn fields (`id`, `created_at`, `last_run_at`,
    `next_run_at`, `repeat`, `last_dispatch`, `failure_streak`, `fire_claim`,
    `pending_slot`, etc.) in place on repeated `--apply`.
  - Wrapper scripts print standalone `[CRON_FAILURE]` on physical line 1 on any
    runner failure.

Set HERMES_HOME or pass explicit store paths. Use --repo-root to point at a
checkout containing both runners; they are not supplied by this tool. Use
--apply only with an offline cron store: atomic file replacement does not
serialize against a running Hermes scheduler. Use Hermes' locked job updater
for live changes.

Stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import glob
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
import uuid

DEFAULT_DELIVER_FROM_JOB = "Daily briefing"
DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]

TIMEZONE_ICT = "Asia/Ho_Chi_Minh"
BUZZ_DELIVER_RE = re.compile(r"^buzz:[^,\s]+(?:,local)?$")

MANAGED_SPECS: tuple[dict[str, str], ...] = (
    {
        "name": "AI Job Search — Daily Hunt",
        "expr": "35 7 * * *",
        "script": "ai_job_hunt_daily.py",
        "runner_rel": "tools/daily_job_hunt.py",
    },
    {
        "name": "AI Job Search — Weekly Upskill",
        "expr": "0 20 * * 0",
        "script": "ai_job_upskill_weekly.py",
        "runner_rel": "tools/weekly_upskill_report.py",
    },
)
MANAGED_NAMES = frozenset(spec["name"] for spec in MANAGED_SPECS)

_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DOW_NAMES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}


class RegistrationError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def redact_buzz_target(value: str) -> str:
    return re.sub(r"buzz:[^,\s]+", "buzz:<REDACTED>", value)


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _parse_cron_atom(raw: str, names: dict[str, int] | None) -> int:
    token = raw.strip().lower()
    if names and token in names:
        return names[token]
    return int(token)


def expand_cron_field(
    expr_field: str,
    min_val: int,
    max_val: int,
    *,
    is_dow: bool = False,
    names: dict[str, int] | None = None,
) -> set[int]:
    """Expand a single cron field supporting `*`, `a,b`, `a-b`, `*/n`, `a-b/n`."""
    values: set[int] = set()
    parse_max = 7 if is_dow else max_val
    for part in expr_field.strip().split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"empty cron list item in {expr_field!r}")
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"non-positive cron step in {expr_field!r}")
        else:
            base = part

        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            lo = _parse_cron_atom(lo_s, names)
            hi = _parse_cron_atom(hi_s, names)
        else:
            val = _parse_cron_atom(base, names)
            if "/" in part:
                lo, hi = val, max_val
            else:
                lo = hi = val

        if lo < min_val or hi > parse_max or lo > hi:
            raise ValueError(f"cron value out of bounds [{min_val}..{parse_max}] in {expr_field!r}")

        for v in range(lo, hi + 1, step):
            values.add(0 if (is_dow and v == 7) else v)
    return values


def expand_cron_5field(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"expected 5-field cron expression, got {expr!r}")
    minutes = expand_cron_field(parts[0], 0, 59)
    hours = expand_cron_field(parts[1], 0, 23)
    doms = expand_cron_field(parts[2], 1, 31)
    months = expand_cron_field(parts[3], 1, 12, names=_MONTH_NAMES)
    dows = expand_cron_field(parts[4], 0, 6, is_dow=True, names=_DOW_NAMES)
    return minutes, hours, doms, months, dows


def cron_expressions_collide(expr_a: str, expr_b: str) -> bool:
    ma, ha, doma, mona, dowa = expand_cron_5field(expr_a)
    mb, hb, domb, monb, dowb = expand_cron_5field(expr_b)
    return bool((ma & mb) and (ha & hb) and (mona & monb) and (doma & domb) and (dowa & dowb))


def extract_job_cron_expr(job: dict[str, Any]) -> str | None:
    sched = job.get("schedule")
    if isinstance(sched, dict):
        if sched.get("kind") and sched.get("kind") != "cron":
            return None
        raw = sched.get("expr") or job.get("schedule_display")
    elif isinstance(sched, str):
        raw = sched
    else:
        raw = job.get("schedule_display")
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    return trimmed if len(trimmed.split()) == 5 else None


def load_jobs_document(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not path.is_file():
        raise RegistrationError("JOBS_FILE_NOT_FOUND", f"Hermes jobs.json not found: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RegistrationError("INVALID_JOBS_JSON", f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), list):
        raise RegistrationError("INVALID_JOBS_JSON", f"{path}: expected top-level object with 'jobs' list")
    return doc, doc["jobs"]


def _script_buzz_target(deliver: str) -> str | None:
    """Project a stored job's route onto one Buzz channel and optional local storage."""
    targets = [part.strip() for part in deliver.split(",")]
    if len(targets) != len(set(targets)):
        return None
    buzz = [part for part in targets if BUZZ_DELIVER_RE.fullmatch(part)]
    if len(buzz) != 1 or any(part not in (buzz[0], "local", "inbox") for part in targets):
        return None
    return buzz[0] + (",local" if "local" in targets else "")


def resolve_buzz_deliver_target(jobs: list[dict[str, Any]], deliver_from_job: str) -> tuple[str, str]:
    if deliver_from_job.strip().lower().startswith("buzz:"):
        raise RegistrationError(
            "FORBIDDEN_ARGV_SECRET",
            "--deliver-from-job accepts a job name only; raw 'buzz:*' targets on CLI argv are forbidden.",
        )
    env_override = os.environ.get("HERMES_CRON_DELIVER_TARGET", "").strip()
    if env_override:
        if not BUZZ_DELIVER_RE.match(env_override):
            raise RegistrationError(
                "INVALID_BUZZ_TARGET",
                "HERMES_CRON_DELIVER_TARGET must match 'buzz:<channel>' or 'buzz:<channel>,local'",
            )
        return env_override, "env:HERMES_CRON_DELIVER_TARGET"

    # Prefer named reference job first (default: "Daily briefing")
    for job in jobs:
        if not isinstance(job, dict) or job.get("enabled") is False:
            continue
        if job.get("name") == deliver_from_job:
            deliver = _script_buzz_target(str(job.get("deliver") or ""))
            if deliver is not None:
                return deliver, f"job:{deliver_from_job}"

    # Fallback: first enabled job carrying a valid buzz:* delivery target
    for job in jobs:
        if not isinstance(job, dict) or job.get("enabled") is False:
            continue
        deliver = _script_buzz_target(str(job.get("deliver") or ""))
        if deliver is not None:
            return deliver, f"job:{job.get('name') or job.get('id') or 'first_enabled'}"

    raise RegistrationError(
        "NO_BUZZ_TARGET_FOUND",
        f"No enabled job with a 'buzz:*' deliver target found (checked '{deliver_from_job}' and all enabled jobs) and HERMES_CRON_DELIVER_TARGET is unset.",
    )


def audit_cross_profile_collisions(
    primary_jobs_file: Path,
    profile_jobs_glob: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    files_to_scan: list[Path] = [primary_jobs_file]
    seen_resolved = {primary_jobs_file.resolve()}
    for matched in sorted(glob.glob(profile_jobs_glob)):
        p = Path(matched)
        if p.is_file() and p.resolve() not in seen_resolved:
            files_to_scan.append(p)
            seen_resolved.add(p.resolve())

    collisions: list[dict[str, Any]] = []
    for file_path in files_to_scan:
        _, jobs = load_jobs_document(file_path)
        for job in jobs:
            if not isinstance(job, dict):
                continue
            name = str(job.get("name") or "")
            if name in MANAGED_NAMES:
                continue
            if job.get("enabled") is False or job.get("state") == "paused":
                continue
            expr = extract_job_cron_expr(job)
            if not expr:
                continue
            for spec in MANAGED_SPECS:
                try:
                    collides = cron_expressions_collide(spec["expr"], expr)
                except ValueError:
                    continue
                if collides:
                    collisions.append(
                        {
                            "managed_job": spec["name"],
                            "managed_schedule": spec["expr"],
                            "colliding_job_id": job.get("id"),
                            "colliding_job_name": name,
                            "colliding_schedule": expr,
                            "source_file": str(file_path),
                        }
                    )
    return collisions, [str(p) for p in files_to_scan]


def build_wrapper_source(repo_root: Path, runner_rel: str, label: str) -> str:
    runner_abs = (repo_root / runner_rel).resolve().as_posix()
    repo_abs = repo_root.resolve().as_posix()
    return f'''#!/usr/bin/env python3
"""Auto-generated Hermes no-agent cron wrapper for {label}.

Confinement-compliant entrypoint inside ${{HERMES_HOME}}/scripts/.
Prints runner stdout verbatim on exit 0; emits standalone `[CRON_FAILURE]`
on physical line 1 on any error or timeout.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path({repo_abs!r})
RUNNER = Path({runner_abs!r})
TIMEOUT_SECONDS = 300
DIAG_MAX_CHARS = 1200


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if reconf:
            reconf(encoding="utf-8")


def _fail(detail: str, code: int = 1) -> int:
    clean = " ".join(detail.strip().split()) or "unknown error"
    if len(clean) > DIAG_MAX_CHARS:
        clean = clean[-DIAG_MAX_CHARS:]
    sys.stdout.write("[CRON_FAILURE]\\n" + clean + "\\n")
    sys.stdout.flush()
    return code if code != 0 else 1


def main() -> int:
    _force_utf8()
    if not RUNNER.is_file():
        return _fail(f"Missing runner script at {{RUNNER}}", 1)
    if not REPO_ROOT.is_dir():
        return _fail(f"Missing repository workdir at {{REPO_ROOT}}", 1)

    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-E", str(RUNNER)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _fail(f"Runner timed out after {{TIMEOUT_SECONDS}}s: {{RUNNER.name}}", 124)
    except OSError as exc:
        return _fail(f"OS error launching {{RUNNER.name}}: {{exc}}", 1)

    if proc.returncode != 0:
        diag = (proc.stderr or proc.stdout or f"exit {{proc.returncode}}").strip()
        return _fail(f"{{RUNNER.name}} exited {{proc.returncode}}: {{diag}}", proc.returncode)

    digest = (proc.stdout or "").strip()
    if digest:
        sys.stdout.write(digest + "\\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def validate_inputs(repo_root: Path, interpreter: Path) -> None:
    if not repo_root.is_dir():
        raise RegistrationError("INVALID_WORKDIR", f"Repository workdir does not exist: {repo_root}")
    if not interpreter.is_absolute():
        raise RegistrationError("INVALID_INTERPRETER", f"Interpreter path must be absolute: {interpreter}")
    if interpreter.name.lower().startswith("pythonw"):
        raise RegistrationError("INVALID_INTERPRETER", f"pythonw is forbidden for Hermes cron jobs: {interpreter}")
    for spec in MANAGED_SPECS:
        script_name = spec["script"]
        if "/" in script_name or "\\" in script_name or ".." in script_name or Path(script_name).name != script_name:
            raise RegistrationError("UNSAFE_SCRIPT_NAME", f"Script must be a bare filename: {script_name}")
        if not (repo_root / spec["runner_rel"]).is_file():
            raise RegistrationError("MISSING_RUNNER", f"Missing {spec['runner_rel']}; pass --repo-root for a checkout containing both runners.")


def build_declarative_fields(
    spec: dict[str, str],
    *,
    deliver: str,
    repo_root: Path,
    interpreter: Path,
) -> dict[str, Any]:
    expr = spec["expr"]
    return {
        "name": spec["name"],
        "prompt": "",
        "skills": [],
        "skill": None,
        "model": None,
        "provider": None,
        "base_url": None,
        "script": spec["script"],
        "no_agent": True,
        "schedule": {"kind": "cron", "expr": expr, "display": expr},
        "schedule_display": expr,
        "timezone": TIMEZONE_ICT,
        "workdir": str(repo_root.resolve()),
        "interpreter": str(interpreter),
        "deliver": deliver,
        "failure_deliver": "local",
    }


def make_new_job_record(declarative: dict[str, Any], now_iso: str) -> dict[str, Any]:
    return {
        "id": uuid.uuid4().hex[:12],
        "name": declarative["name"],
        "prompt": declarative["prompt"],
        "skills": declarative["skills"],
        "skill": declarative["skill"],
        "model": declarative["model"],
        "provider": declarative["provider"],
        "base_url": declarative["base_url"],
        "script": declarative["script"],
        "no_agent": declarative["no_agent"],
        "monitor_script": None,
        "monitor_url": None,
        "monitor_state": None,
        "context_from": None,
        "schedule": declarative["schedule"],
        "schedule_display": declarative["schedule_display"],
        "repeat": {"times": None, "completed": 0},
        "enabled": True,
        "state": "scheduled",
        "paused_at": None,
        "paused_reason": None,
        "created_at": now_iso,
        "next_run_at": None,
        "last_run_at": None,
        "last_status": None,
        "last_error": None,
        "last_delivery_error": None,
        "last_delivery_unverified": None,
        "last_failure": None,
        "failure_streak": 0,
        "deliver": declarative["deliver"],
        "origin": None,
        "enabled_toolsets": None,
        "workdir": declarative["workdir"],
        "fire_claim": None,
        "last_run_silent": False,
        "failure_deliver": declarative["failure_deliver"],
        "interpreter": declarative["interpreter"],
        "timezone": declarative["timezone"],
    }


def run_registration(args: argparse.Namespace) -> int:
    dry_run = not bool(args.apply)
    validate_inputs(args.repo_root, args.interpreter)

    doc, jobs = load_jobs_document(args.jobs_file)
    deliver_target, deliver_source = resolve_buzz_deliver_target(jobs, args.deliver_from_job)
    collisions, audited_files = audit_cross_profile_collisions(args.jobs_file, args.profile_jobs_glob)
    if collisions:
        first = collisions[0]
        raise RegistrationError(
            "SCHEDULE_COLLISION",
            f"Schedule collision for '{first['managed_job']}' ({first['managed_schedule']}) with "
            f"job '{first['colliding_job_name']}' (id={first['colliding_job_id']}, expr={first['colliding_schedule']}) "
            f"in {first['source_file']}",
        )

    now_iso = datetime.now(timezone.utc).astimezone().isoformat()
    updated_jobs = [dict(j) if isinstance(j, dict) else j for j in jobs]
    plan_items: list[dict[str, Any]] = []
    any_job_changed = False

    for spec in MANAGED_SPECS:
        decl = build_declarative_fields(
            spec,
            deliver=deliver_target,
            repo_root=args.repo_root,
            interpreter=args.interpreter,
        )
        wrapper_path = args.scripts_dir / spec["script"]
        wrapper_src = build_wrapper_source(args.repo_root, spec["runner_rel"], spec["name"])
        wrapper_matches = wrapper_path.is_file() and wrapper_path.read_text(encoding="utf-8") == wrapper_src

        existing_idx = next(
            (idx for idx, j in enumerate(updated_jobs) if isinstance(j, dict) and j.get("name") == spec["name"]),
            None,
        )
        if existing_idx is None:
            action = "create"
            new_rec = make_new_job_record(decl, now_iso)
            updated_jobs.append(new_rec)
            any_job_changed = True
        else:
            existing = updated_jobs[existing_idx]
            decl_matches = all(existing.get(k) == v for k, v in decl.items())
            if decl_matches and wrapper_matches:
                action = "unchanged"
            else:
                action = "update"
                merged = dict(existing)  # Preserves every runtime churn key untouched!
                merged.update(decl)
                updated_jobs[existing_idx] = merged
                if not decl_matches:
                    any_job_changed = True

        if not dry_run and not wrapper_matches:
            atomic_write_text(wrapper_path, wrapper_src)

        plan_items.append(
            {
                "name": spec["name"],
                "action": action,
                "schedule": spec["expr"],
                "timezone": TIMEZONE_ICT,
                "script": spec["script"],
                "wrapper_path": str(wrapper_path),
                "no_agent": True,
                "failure_deliver": "local",
            }
        )

    if not dry_run and any_job_changed:
        new_doc = dict(doc)
        new_doc["jobs"] = updated_jobs
        new_doc["updated_at"] = now_iso
        atomic_write_text(args.jobs_file, json.dumps(new_doc, indent=2, ensure_ascii=False) + "\n")

    output = {
        "ok": True,
        "dry_run": dry_run,
        "applied": not dry_run,
        "jobs_file": str(args.jobs_file),
        "scripts_dir": str(args.scripts_dir),
        "audited_files": audited_files,
        "collisions": [],
        "deliver_resolved": True,
        "deliver_source": deliver_source,
        "deliver_preview": redact_buzz_target(deliver_target),
        "jobs": plan_items,
    }

    if args.as_json:
        print(json.dumps(output, indent=2, ensure_ascii=False))
    else:
        mode_str = "DRY-RUN (no files modified)" if dry_run else "APPLIED"
        print(f"[register_hermes_crons] {mode_str} | deliver={output['deliver_preview']} ({deliver_source}) | collisions=0")
        for item in plan_items:
            print(f"  - {item['action'].upper()}: {item['name']} [{item['schedule']} {item['timezone']}] -> {item['script']}")
    return 0


def _force_utf8_output() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _force_utf8_output()
    ap = argparse.ArgumentParser(
        description="Safe idempotent Hermes cron registration for AI Job Search.",
        allow_abbrev=False,
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="validate and print plan without mutating files (default)")
    mode.add_argument("--apply", action="store_true", help="write scripts/ wrappers and atomically upsert jobs.json")
    hermes_home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser().resolve()
    ap.add_argument("--jobs-file", type=Path, default=hermes_home / "cron" / "jobs.json", help="path to Hermes cron/jobs.json")
    ap.add_argument("--scripts-dir", type=Path, default=hermes_home / "scripts", help="path to Hermes scripts/ directory")
    ap.add_argument("--profile-jobs-glob", default=str(hermes_home / "profiles" / "*" / "cron" / "jobs.json"), help="glob for sibling profile cron/jobs.json files")
    ap.add_argument("--deliver-from-job", default=DEFAULT_DELIVER_FROM_JOB, help="reference job name to inherit Buzz deliver target from")
    ap.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT, help="path to ai-job-search repository workdir")
    ap.add_argument("--interpreter", type=Path, default=Path(sys.executable), help="absolute Python interpreter path (defaults to the current interpreter)")
    ap.add_argument("--json", dest="as_json", action="store_true", help="emit structured JSON output")
    args = ap.parse_args(argv)

    try:
        return run_registration(args)
    except RegistrationError as exc:
        err_obj = {"ok": False, "code": exc.code, "error": exc.message}
        if args.as_json:
            print(json.dumps(err_obj, indent=2, ensure_ascii=False))
        else:
            print(f"[{exc.code}] {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
