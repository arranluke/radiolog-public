"""Runs each script in tests/checks/ in its own Python process.

Those scripts replace parts of the app with fakes (no database, no Redis, no
recorders) and assert on what happens, so they must not share a process with
each other or with the database-backed smoke tests. Each one is given the
folder it tests: recorder/, web/ or the repository root.
"""

import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECKS = os.path.join(ROOT, "tests", "checks")

# script -> the folder it is pointed at
WHERE = {
    "check_no_freeze.py":   "web",        # slow actions don't block others; sign-in links; recorder connections
    "check_pinning.py":      "recorder",   # stations pinned to a recorder; quick-restart resume
    "check_status_read.py":  "recorder",   # /status reads Redis in one round trip
    "check_l12.py":          "recorder",   # hand-over isn't reported as off air
    "check_backoff.py":      "recorder",   # stream retry back-off
    "check_continuous.py":   "recorder",   # one connection, files cut on the hour (real ffmpeg)
    "check_dropouts.py":    "recorder",   # drop-outs split files, uneven streams don't
    "check_finalise.py":    "recorder",   # a recording that can't be measured is kept
    "check_offair.py":       "web",        # off-air email watcher and its settings
    "check_pin_form.py":     "web",        # station form: pin to a recorder
    "check_node_health.py":  "web",        # Stations page: recorder health and grouping
    "check_batch2_local.py": "web",        # CSP/HSTS, Test stream, clip links
    "check_day_clips.py":   "web",        # midnight files, clips across gaps, off air, compression
    "check_version.py":      "web",        # /version and the recorders' versions
    "check_smtp.py":         ".",          # SMTP certificate checks (web and recorder)
}


def test_every_check_is_listed():
    found = {f for f in os.listdir(CHECKS) if f.startswith("check_") and f.endswith(".py")}
    assert found == set(WHERE), f"add new checks to WHERE: {sorted(found ^ set(WHERE))}"


@pytest.mark.parametrize("script", sorted(WHERE))
def test_check(script, tmp_path):
    target = os.path.normpath(os.path.join(ROOT, WHERE[script]))
    r = subprocess.run([sys.executable, "-X", "utf8", os.path.join(CHECKS, script), target],
                       cwd=tmp_path, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, f"{script} failed:\n{r.stdout[-4000:]}\n{r.stderr[-4000:]}"
