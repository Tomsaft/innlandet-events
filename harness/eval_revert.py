"""Before/after evidence for the four repairs: the mock evaluation with one
repair at a time swapped back to the code from before it (in-process; no file
is changed). `python -m harness.eval_revert` writes out/eval/eval_mock_reverted.txt
(the old one archived first). Each reverted run must fail on that defect's cases,
which shows the test set pins the repair.

The "before" code below is copied from commit 6e9d885 (harness/pii.py,
harness/stages/enrich.py is_past and _event) and reduced to the behaviour that
changed.
"""
import contextlib
import io
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

from harness import evaluation as ev
from harness.archive import keep, run_stamp
from harness.stages import enrich as enrich_mod

OUT = Path("out/eval/eval_mock_reverted.txt")

_OLD_PHONE = re.compile(
    r"(?<!\d)(?!\d{4}-\d{2}-\d{2})(?:\+47|0047)?[\s-]?(?:\d{2}[\s-]?){4}(?!\d)"
    r"|(?<!\d)(?:\+47|0047)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{3}(?!\d)")
_OLD_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def old_redact(text):
    return _OLD_PHONE.sub("[telefon fjernet]", _OLD_EMAIL.sub("[epost fjernet]", text))


def old_is_past(item, now):
    start = enrich_mod._parse(item.start)
    if start is None:
        return False
    end = enrich_mod._parse(item.end) if item.end else None
    return (end or start) < now                      # naive vs aware: TypeError


def old_municipality(item):
    return (item.municipality or ("Hamar" if item.source_id == "hamar_kommune" else ""), "old")


def old_cancelled(item):
    return bool(enrich_mod.CANCELLED.search(item.title))


REVERTS = {
    "fix 1 (naive/date-only times)": [(ev, "normalise_dates", lambda it: it),
                                      (enrich_mod, "is_past", old_is_past),
                                      (ev, "is_past", old_is_past)],
    "fix 2 (phone rule and year ranges)": [(ev, "redact", old_redact)],
    "fix 3 (municipality = kommune)": [(enrich_mod, "resolve_municipality", old_municipality)],
    "fix 4 (cancelled in the description)": [(enrich_mod, "is_cancelled", old_cancelled)],
}


def run() -> int:
    cfg = yaml.safe_load(Path("config/pipeline.yaml").read_text(encoding="utf-8"))
    doc = ev.load()
    lines = [f"Mock evaluation with one repair reverted at a time ({ev.FIXTURE.as_posix()}, "
             f"{len(doc['cases'])} cases), run {datetime.now():%Y-%m-%d %H:%M}", ""]
    pinned = 0
    for name, patches in [("none (current code)", [])] + list(REVERTS.items()):
        saved = [(m, a, getattr(m, a)) for m, a, _ in patches]
        try:
            for m, a, f in patches:
                setattr(m, a, f)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rep = ev.evaluate(cfg, mock=True, doc=doc)
        finally:
            for m, a, f in saved:
                setattr(m, a, f)
        fails = [(r["id"], k, f["detail"]) for r in rep["results"]
                 for k, f in r["fields"].items() if f["status"] == "FAIL"]
        groups = [g["id"] for g in rep["dedupe_match"]["groups"] if g["status"] != "PASS"]
        lines.append(f"reverted: {name}: {len(fails)} field failures, "
                     f"{rep['totals']['mechanical_fail']} mechanical failures"
                     + (f", groups failing {groups}" if groups else ""))
        for cid, k, detail in fails:
            lines.append(f"  FAIL {cid}.{k}: {detail}")
        if patches and rep["totals"]["mechanical_fail"]:
            pinned += 1
        lines.append("")
    lines.append(f"RESULT: {pinned}/{len(REVERTS)} reverted repairs are caught by the evaluation")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    moved = keep([OUT], run_stamp("eval_revert"))
    if moved:
        print(f"archived previous output to archive/{moved[0].parts[1]}")
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0 if pinned == len(REVERTS) else 1


if __name__ == "__main__":
    sys.exit(run())
