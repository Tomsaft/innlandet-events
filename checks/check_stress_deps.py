"""Repeatable check that the dependency-failure repair holds (exam 3.3, class 2).
Exit 0 = PASS, exit 1 = FAIL. Offline (fake Entur/MET sessions, network
blocked), deterministic (the fixture's fixed "now"), writes nothing.

1. Every case of fixtures/stress/dependency.json, run with the repair through
   the HTTP handler and the MCP tools (harness.stress_deps), must PASS.
2. HTTP and MCP give the same answer: per step the same outcome.
3. Every "unavailable" answer is clear: it starts with "Weather unavailable:",
   "Travel info unavailable:" or "Place search unavailable:" and holds no URL.
4. The baseline (--no-repair, harness/stress_deps_baseline.py) still
   reproduces the run against the original code (docs/stress/deps_original_code_4.json,
   the c0c90fe files run on the same fixture) step by step, for exactly the
   same set of case ids, so the before/after comparison is real.
5. The repair is needed: at least one case fails without it, every case that
   fails without it passes with it, and every control passes in both.
6. The Breaker itself: Retry-After 0 or in the past falls back to the
   fails-in-a-row rule; after the pause exactly one trial call gets through
   (half-open), and any failed trial reopens it for at least the cooldown, also
   after a Retry-After pause; our own errors (neutral) never open it.
7. Only NSR:(StopPlace|Quay):<ASCII digits> ids are sent to Entur as a place
   (not Arabic-Indic or fullwidth digits), and an HTTP date in -0000 form is UTC.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from harness import stress_deps  # noqa: E402
from harness.web import services  # noqa: E402

ORIGINAL = ROOT / "docs" / "stress" / "deps_original_code_4.json"
PREFIXES = ("Weather unavailable:", "Travel info unavailable:", "Place search unavailable:")


def steps(result, via):
    run = result[via]
    return [(s["at_s"], s["call"], s["observed"], s["network_calls"]) for s in run["steps"]] if run else None


after, _ = stress_deps.evaluate(repair=True)
before, _ = stress_deps.evaluate(repair=False)

# 1. the repair holds
bad = [f"{r['id']} (failed as {r['failed_as']})" for r in after["results"] if r["verdict"] != "PASS"]
assert not bad, f"repair does not hold for: {bad}"

# 2. HTTP and MCP agree
for r in after["results"]:
    if r["mcp"]:
        http = [s["observed"] for s in r["http"]["steps"] if not s.get("http_only")]
        mcp = [s["observed"] for s in r["mcp"]["steps"]]
        assert http == mcp, f"{r['id']}: HTTP says {http}, MCP says {mcp}"

# 3. clear messages
n_unavail = 0
for r in after["results"]:
    for via in ("http", "mcp"):
        for s in (r[via] or {}).get("steps", []):
            if s["observed"] != "unavailable":
                continue
            n_unavail += 1
            msg = s["detail"].split(" ", 2)[-1].strip("'\"")
            assert msg.startswith(PREFIXES), f"{r['id']} {via}: unclear message {s['detail']!r}"
            assert "http://" not in msg and "https://" not in msg, f"{r['id']} {via}: URL in {msg!r}"

# 4. the baseline copies reproduce the original code
assert ORIGINAL.is_file(), f"missing {ORIGINAL.relative_to(ROOT)}"
orig = {r["id"]: r for r in json.loads(ORIGINAL.read_text(encoding="utf-8"))["results"]}
now = {r["id"]: r for r in before["results"]}
assert set(orig) == set(now), (f"case ids differ from the original-code run: only there "
                                f"{sorted(set(orig) - set(now))}, only in the fixture "
                                f"{sorted(set(now) - set(orig))}")
compared = list(orig)
assert compared, "no cases to compare with the original code"
for i in compared:
    assert now[i]["verdict"] == orig[i]["verdict"], \
        f"{i}: baseline verdict {now[i]['verdict']}, original code {orig[i]['verdict']}"
    for via in ("http", "mcp"):
        assert steps(now[i], via) == steps(orig[i], via), f"{i} {via}: baseline differs from original code"

# 5. the repair is needed, and controls pass either way
failed_before = [r["id"] for r in before["results"] if r["verdict"] != "PASS"]
assert failed_before, "nothing fails without the repair: the test set lost its teeth"
for r in before["results"]:
    if r["class"] == "control":
        assert r["verdict"] == "PASS", f"control {r['id']} fails without the repair"
# 6. the Breaker on its own (fixed clock)
def paused(b) -> bool:
    try:
        b.check()
        return False
    except services.ServiceError:
        return True


clock = stress_deps.Clock()
with stress_deps.patched(clock):
    clock.reset(1000.0)
    for wait in (0, -3600.0):                    # Retry-After: 0, or a date in the past
        b = services.Breaker("X", "Test")
        b.failure(wait)
        assert not paused(b), f"Retry-After {wait} paused the breaker at once"
        b.failure(wait)
        b.failure(wait)
        assert paused(b), f"Retry-After {wait}: 3 faults in a row did not open the breaker"
    b = services.Breaker("X", "Test")
    for _ in range(services.BREAKER_FAILS):
        b.failure()
    assert paused(b) and b.state()["state"] == "open"
    clock.t += services.BREAKER_COOLDOWN_S + 1
    assert b.state()["state"] == "half_open"
    assert not paused(b), "half-open: the trial call was refused"
    assert paused(b), "half-open: a second request got through while the trial call runs"
    b.failure()
    assert paused(b) and b.state()["state"] == "open", "a failed trial call did not reopen"
    clock.t += services.BREAKER_COOLDOWN_S + 1
    assert not paused(b)
    b.neutral()                                  # our own error: frees the slot, no verdict
    assert not paused(b), "neutral did not free the trial slot"
    b.success()
    assert b.state() == {"name": "X", "state": "closed", "fails_in_a_row": 0,
                         "times_opened": 2, "open_for_s": 0}
    b = services.Breaker("X", "Test")              # Retry-After pause, then a failed trial
    b.failure(30)
    assert paused(b) and b.fails < services.BREAKER_FAILS
    clock.t += 31
    assert not paused(b)                         # the trial call
    b.failure()                                  # fails is 2, below the limit
    assert paused(b), "a failed trial after a Retry-After pause did not reopen the breaker"
    assert b.state()["open_for_s"] >= services.BREAKER_COOLDOWN_S
    clock.t += services.BREAKER_COOLDOWN_S + 1
    assert not paused(b)
    b.failure(600)                               # a longer new Retry-After wins
    assert b.state()["open_for_s"] >= 600
    b = services.Breaker("X", "Test")
    for _ in range(10):
        b.neutral()
    assert not paused(b), "neutral answers opened the breaker"
    clock.t += services.PROBE_S                  # a trial call that never reports back
    b2 = services.Breaker("X", "Test")
    for _ in range(services.BREAKER_FAILS):
        b2.failure()
    clock.t += services.BREAKER_COOLDOWN_S + 1
    assert not paused(b2) and paused(b2)
    clock.t += services.PROBE_S + 1
    assert not paused(b2), "a lost trial call blocks the breaker for ever"

# 7. origin ids passed to Entur: ASCII digits only; HTTP dates in -0000 form are UTC
for good in ("NSR:StopPlace:60045", "NSR:Quay:7"):
    assert services.NSR_ID.fullmatch(good), f"{good} rejected"
for bad in ("NSR:StopPlace:\u0661\u0662", "NSR:StopPlace:\uff11\uff12", "NSR:StopPlace:1x",
            "NSR:StopPlace:", "NSR:Other:1", "NSR:StopPlace:1\n"):
    assert not services.NSR_ID.fullmatch(bad), f"{bad!r} would be sent to Entur as a place"
assert services._http_date("Wed, 02 Dec 2026 12:00:00 -0000") == \
    services._http_date("Wed, 02 Dec 2026 12:00:00 GMT"), "a -0000 HTTP date is not read as UTC"

absorbed = [r["id"] for r in before["results"] if r["verdict"] == "PASS" and r["class"] != "control"]

t, tb = after["totals"], before["totals"]
print(f"with repair {t['PASS']}/{t['cases']} PASS; without {tb['PASS']}/{tb['cases']} PASS "
      f"(failed as {tb['failed_as']})")
print(f"repair needed for {len(failed_before)}: {', '.join(failed_before)}")
print(f"absorbed by the old code too ({len(absorbed)}): {', '.join(absorbed)}")
print("breaker: Retry-After <= 0 falls back to 3-in-a-row; half-open lets one trial call "
      "through; a failed trial reopens it, also after a Retry-After pause; neutral never "
      "opens it; a lost trial call frees the slot after PROBE_S")
print("origin ids: only NSR:(StopPlace|Quay):<ASCII digits> go to Entur; -0000 dates are UTC")
print(f"HTTP and MCP agree; {n_unavail} unavailable answers, all clear; baseline matches the "
      f"original code in {len(compared)} cases")
print("PASS")
