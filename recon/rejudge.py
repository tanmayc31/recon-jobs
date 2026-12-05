"""Re-apply the description rules to current matches from their stored descriptions, without
fetching anything (Workday jobs can't be fetched again while Workday blocks Recon, and --recheck
re-reads every board). For New, Backlog and Later matches:

    eligibility gates   a match a new gate catches becomes a skip with its reason
    flags               new flags (PERM posting, conversion role, ...) join the job's reason
    AI judge gaps       a required language list or stack the judge now counts (judge.language_gaps,
                        judge.stack_gaps) caps a scored job's fit like a fresh judgment would

Jobs you added or kept yourself, applied jobs and Workday alert jobs (no description) are left alone.

    python -m recon.rejudge            what would move, by company (nothing written)
    python -m recon.rejudge --apply    write it
"""
import argparse
import os
from collections import defaultdict

from recon import eligibility, judge
from recon.env import load_env
from recon.linkcheck import BEST
from recon.main import quiet
from recon.store import Store

COLS = ["job_id", "company", "title", "status", "reason", "description", "fit_score", "ai_skills", "ai_level",
        "ai_domain", "ai_missing", "ai_scored_at", "in_best"]


def current(store: Store) -> list[dict]:
    return [dict(zip(COLS, r)) for r in store.execute(
        "SELECT j.job_id, j.company, j.title, j.status, j.reason, j.description, j.fit_score, j.ai_skills, j.ai_level,"
        f" j.ai_domain, j.ai_missing, j.ai_scored_at, CASE WHEN {BEST} THEN 1 ELSE 0 END"
        " FROM jobs j LEFT JOIN sponsors sp ON sp.company = j.company"
        " WHERE j.decision = 'match' AND j.closed_at IS NULL AND j.status IN ('new', 'backlog', 'later')"
        " AND COALESCE(j.via, '') NOT IN ('you', 'alert') AND COALESCE(j.description, '') <> ''").fetchall()]


def rejudge(job: dict) -> dict | None:
    """What changes for one match, or None. Keys: skip (reason), flags (new ones), gaps (new ones),
    fit (new score)."""
    ok, reason, yrs, flags = eligibility.check(job["description"], job["title"])
    if not ok:
        return {"skip": reason, "min_years": yrs}
    have = {f.strip() for f in (job["reason"] or "").split(",") if f.strip()}
    out = {}
    if new := [f for f in flags if f not in have]:
        out["flags"] = new
    if job["ai_scored_at"] and job["fit_score"] is not None:
        missing = job["ai_missing"] or ""
        gaps = [g for g in judge.language_gaps(job["description"]) + judge.stack_gaps(job["description"])
                if g.lower()[:40] not in missing.lower()]
        if gaps:
            skills = min(job["ai_skills"] or 0, judge.SKILLS_GAP_CAP)
            fit = min(round(skills * judge.WEIGHTS["skills_match"] + (job["ai_level"] or 0) * judge.WEIGHTS["level_fit"]
                            + (job["ai_domain"] or 0) * judge.WEIGHTS["domain_fit"]), judge.GAP_CAP, job["fit_score"])
            if fit < job["fit_score"]:   # already at or below the cap: nothing moves
                out |= {"gaps": gaps, "skills": skills, "fit": fit,
                        "missing": ", ".join(list(dict.fromkeys(gaps + [m.strip() for m in missing.split(",") if m.strip()]))[:5])}
    return out or None


def leaves_best(job: dict, ch: dict) -> bool:
    """In Best bets for its score (New jobs are there whatever the score) and now under its 70."""
    return bool(job["in_best"]) and job["status"] != "new" and job["fit_score"] >= 70 > ch.get("fit", 100)


def report(moves: list[tuple[dict, dict]]) -> list[str]:
    """Moves grouped by company: newly skipped, newly flagged, scores capped (and out of Best bets)."""
    by = defaultdict(list)
    for job, ch in moves:
        by[job["company"]].append((job, ch))
    lines = []
    for company in sorted(by, key=lambda c: (-len(by[c]), c)):
        lines.append(f"{company} ({len(by[company])})")
        for job, ch in by[company]:
            if "skip" in ch:
                what = f"match -> skip ({ch['skip']})"
            else:
                parts = []
                if "flags" in ch:
                    parts.append("flag " + ", ".join(ch["flags"]))
                if "fit" in ch:
                    parts.append(f"fit {job['fit_score']} -> {ch['fit']}" + (" (leaves Best bets)" if leaves_best(job, ch) else "")
                                 + f": {ch['gaps'][0][:90]}")
                what = "; ".join(parts)
            lines.append(f"  [{job['status']}] {job['title'][:60]}: {what}")
    return lines


def apply(store: Store, moves: list[tuple[dict, dict]]):
    for job, ch in moves:
        if "skip" in ch:
            store.execute("UPDATE jobs SET decision = 'skip', reason = ?, min_years = ? WHERE job_id = ?",
                          (ch["skip"], ch["min_years"], job["job_id"]))
            continue
        if "flags" in ch:
            reason = ", ".join([f for f in (job["reason"] or "").split(", ") if f] + ch["flags"])
            store.execute("UPDATE jobs SET reason = ? WHERE job_id = ?", (reason, job["job_id"]))
        if "fit" in ch:
            store.execute("UPDATE jobs SET fit_score = ?, ai_skills = ?, ai_missing = ? WHERE job_id = ?",
                          (ch["fit"], ch["skills"], ch["missing"], job["job_id"]))


def main(write: bool):
    store = Store(url=os.environ.get("DATABASE_URL"))
    jobs = current(store)
    moves = [(j, ch) for j in jobs if (ch := rejudge(j))]
    skipped = sum(1 for _, ch in moves if "skip" in ch)
    capped = sum(1 for _, ch in moves if "fit" in ch)
    left_best = sum(1 for j, ch in moves if "skip" not in ch and leaves_best(j, ch))
    print(f"Re-judged {len(jobs)} current matches: {skipped} now skipped, "
          f"{sum(1 for _, ch in moves if 'flags' in ch)} newly flagged, {capped} fit scores capped"
          f" ({left_best} leave Best bets, plus {sum(1 for j, ch in moves if 'skip' in ch and j['in_best'])} skipped ones)")
    if not quiet():
        print("\n".join(report(moves)))
    if write:
        apply(store, moves)
        store.commit()
        print("written")
    store.close()
    return moves


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true", help="write the changes (default: show them)")
    load_env()
    main(p.parse_args().apply)
