"""Keep Recon's Applied tab in sync with your application tracker (the tracker is the master).

    python -m recon.tracker [config/tracker_export.json]          import; prints counts and the lists
    python -m recon.tracker --dry-run                              the same, nothing written

config/tracker_export.json and config/tracker_matches.csv are private (gitignored). Notes, contacts,
materials and emails in the export are never read into Recon or printed.

Each tracker entry becomes exactly one Applied card:
  1. config/tracker_matches.csv (tracker_id,job_id) first: your confirmations. job_id "none" keeps it
     tracker-only.
  2. A requisition ID in the role or the tracker id (JR368047, R0138380, REQ349848, 8087931003) found
     in a Recon job's ID, linked IDs or URL, at the same company.
  3. The same company and a title at least SURE similar. Between MAYBE and SURE: listed as uncertain
     for you to confirm, kept tracker-only meanwhile.
  4. Otherwise a tracker-only card (job_id "tracker:<id>": company, role, date, status).
A matched job is marked Applied with the tracker's date and stage, its copies (same company and title,
other locations) with it, so they stay one card. Two entries on one job are merged into one card (the
newer entry's date and stage). Re-running updates dates and stages; an entry that now matches a Recon
job leaves its tracker-only card. Nothing else moves: no application-limit rules, no skipping or hiding.
Recon applications the tracker doesn't have are listed so you can add them there.
"""
import argparse
import csv
import json
import os
import re
import uuid
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path

from recon.env import load_env
from recon.store import Store

CONFIG = Path(__file__).parent.parent / "config"
EXPORT = CONFIG / "tracker_export.json"
MATCHES = CONFIG / "tracker_matches.csv"
STAGES = {"applied": "applied", "rejected": "rejected", "oa": "assessment", "interview": "interview", "unsure": "applied"}
UNSURE_NOTE = "Tracker status: unsure"
SURE, MAYBE = 0.88, 0.72
# a requisition ID: 5+ digits, maybe a short letter prefix ("JR-02710790", "R1102069", "PF2026000501");
# not a year or year range ("2027", "2026-2027")
REQ = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{0,4}[-_]?\d[\d_-]{3,}\d[A-Za-z]{0,2})(?![A-Za-z0-9])")   # Visa "REF090648W"
DIGITS = re.compile(r"\d{5,}")   # the bare number too: Amex's id "...-swe2-26012940" vs Oracle job 26012940
YEARS = re.compile(r"^(20\d\d)+$")
SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|companies|technologies|technology|group|holdings|the)\b")


def tokens(text: str) -> set[str]:
    """Requisition IDs in text, normalized: "JR-02710790" -> "JR02710790"."""
    out = set()
    for m in REQ.finditer(text or ""):
        t = re.sub(r"[-_]", "", m[1]).upper()
        if sum(c.isdigit() for c in t) >= 5 and not YEARS.match(t):
            out.add(t)
    out |= {d for d in DIGITS.findall(text or "") if not YEARS.match(d)}
    return out


def company_key(name: str) -> str:
    """'Snap Inc.' -> 'snap'; "Lowe's" -> 'lowes'; 'Rocket Companies' -> 'rocket'."""
    s = (name or "").lower().replace("'", "").replace("’", "")
    s = SUFFIX.sub(" ", re.sub(r"[^a-z0-9]+", " ", s))
    return " ".join(s.split())


def same_company(a: str, b: str) -> bool:
    a, b = company_key(a), company_key(b)
    return bool(a and b) and (a == b or a.startswith(b + " ") or b.startswith(a + " ") or a.replace(" ", "") == b.replace(" ", ""))


ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4"}


def title_key(title: str) -> str:
    """Lowercase words, without requisition IDs and punctuation; "Engineer II" = "Engineer 2"."""
    t = REQ.sub(" ", title or "").lower()
    return " ".join(ROMAN.get(w, w) for w in re.sub(r"[^a-z0-9]+", " ", t).split())


def similarity(a: str, b: str) -> float:
    a, b = title_key(a), title_key(b)
    if not a or not b:
        return 0.0
    seq = SequenceMatcher(None, a, b).ratio()
    wa, wb = set(a.split()), set(b.split())
    score = max(seq, len(wa & wb) / len(wa | wb))
    small, big = sorted((wa, wb), key=len)
    # one title inside the other, plus a qualifier or two: Juul "Full Stack Engineer" / "Full Stack Software
    # Engineer", Smartsheet "... AI Experience" / "... AI Experience (Remote Eligible)". Not two-word titles:
    # "Software Engineer" inside "Software Engineer, Lending" says nothing
    if len(small) >= 3 and small <= big and len(big - small) <= 2:
        score = max(score, 0.9)
    return score


def day(entry: dict) -> str | None:
    """The applied day: dateApplied, else the day the entry was created (epoch ms), else None."""
    if re.match(r"\d{4}-\d{2}-\d{2}", entry.get("dateApplied") or ""):
        return entry["dateApplied"][:10]
    if entry.get("createdAt"):
        return datetime.fromtimestamp(entry["createdAt"] / 1000, timezone.utc).date().isoformat()
    return None


def at(d: str | None) -> str | None:
    return f"{d}T12:00:00+00:00" if d else None   # noon UTC: the same calendar day in every US zone


def load(path: Path = EXPORT) -> list[dict]:
    """The fields Recon uses, nothing private (no notes, contacts, materials, emails)."""
    keep = ("id", "company", "role", "location", "status", "dateApplied", "createdAt", "updatedAt")
    return [{k: e.get(k) for k in keep} for e in json.load(open(path))]


def confirmations(path: Path | None = None) -> dict[str, str]:
    path = path or MATCHES
    if not path.exists():
        return {}
    with open(path) as f:
        return {r["tracker_id"].strip(): (r.get("job_id") or "").strip() for r in csv.DictReader(f) if r.get("tracker_id")}


JOB_COLS = ["job_id", "company", "title", "url", "source_ids", "status", "posted_on", "first_seen_at", "source"]


def recon_jobs(store: Store) -> list[dict]:
    return [dict(zip(JOB_COLS, r)) for r in store.execute(
        f"SELECT {', '.join(JOB_COLS)} FROM jobs WHERE source <> 'tracker'").fetchall()]


def job_tokens(j: dict) -> set[str]:
    """Requisition IDs a Recon job carries: in its ID, linked IDs or URL (not in its title)."""
    return tokens(" ".join([j["job_id"].replace(":", " "), j["source_ids"] or "",
                            re.sub(r"[/?=&_.]", " ", j["url"] or "")]))


def req_index(jobs: list[dict]) -> dict[str, list[dict]]:
    """Requisition ID -> jobs carrying it."""
    idx = {}
    for j in jobs:
        for t in job_tokens(j):
            idx.setdefault(t, []).append(j)
    return idx


def match(entry: dict, jobs: list[dict], by_company: dict[str, list[dict]], idx: dict, confirmed: dict,
          reserved: set[str] = frozenset(), used: set[str] = frozenset()) -> tuple:
    """(how, job or None, score, best candidate): how is 'confirmed', 'req', 'title', 'uncertain' or 'none'.
    reserved: jobs another entry matched by requisition ID (a title match never takes one: CVS R1051951 vs
    "Operational Analytics"). used: jobs other title matches took; an equally good unused copy goes first."""
    if entry["id"] in confirmed:
        jid = confirmed[entry["id"]]
        job = next((j for j in jobs if j["job_id"] == jid), None) if jid.lower() != "none" else None
        return "confirmed", job, 1.0, None
    for t in tokens(f"{entry['role']} {entry['id']}"):
        hits = [j for j in idx.get(t, []) if same_company(j["company"], entry["company"])]
        if hits:
            return "req", pick(hits, entry), 1.0, None
    mine = tokens(f"{entry['role']} {entry['id']}")
    cands = [j for key, js in by_company.items() if same_company(key, entry["company"]) for j in js
             if j["job_id"] not in reserved
             # a job with its own, different requisition ID is another job (T-Mobile REQ349848 vs REQ380194)
             and not (mine and (theirs := job_tokens(j)) and not mine & theirs)]
    scored = sorted(((similarity(entry["role"], j["title"]) + (0.05 if j["status"] == "applied" else 0), j)
                     for j in cands), key=lambda x: -x[0])
    if not scored or scored[0][0] < MAYBE:
        return "none", None, scored[0][0] if scored else 0.0, scored[0][1] if scored else None
    best = scored[0][0]
    top = [j for s, j in scored if s >= best - 1e-9]
    if best >= SURE:
        free = [j for j in top if j["job_id"] not in used]   # Google's reposts: one application each
        return "title", pick(free or top, entry), best, None
    return "uncertain", None, best, pick(top, entry)


def pick(jobs: list[dict], entry: dict) -> dict:
    """Among equal candidates: one already Applied in Recon, else the newest posted on or before the
    applied day, else the newest found."""
    d = day(entry) or "9999"
    return sorted(jobs, key=lambda j: (j["status"] != "applied", (j["posted_on"] or "") > d,
                                       -(datetime.fromisoformat(j["first_seen_at"]).timestamp() if j["first_seen_at"] else 0)))[0]


def plan(entries: list[dict], jobs: list[dict], confirmed: dict) -> dict:
    """Which card each entry becomes. Returns {'cards': [...], 'counts': {...}, 'uncertain': [...], 'merged': [...]}.
    A card: {'job_id', 'entries' (newest first), 'how', 'tracker_only'}."""
    by_company = {}
    for j in jobs:
        by_company.setdefault(j["company"], []).append(j)
    idx = req_index(jobs)
    cards, counts, uncertain = {}, {"req": 0, "title": 0, "confirmed": 0, "tracker-only": 0}, []
    # requisition IDs and your confirmations first: they reserve their jobs; then titles, oldest first
    first = {e["id"]: match(e, jobs, by_company, idx, confirmed) for e in entries}
    reserved = {r[1]["job_id"] for r in first.values() if r[0] in ("req", "confirmed") and r[1]}
    used = set()
    for e in sorted(entries, key=lambda e: (first[e["id"]][0] not in ("req", "confirmed"), day(e) or "")):
        how, job, score, cand = first[e["id"]]
        if how not in ("req", "confirmed"):
            how, job, score, cand = match(e, jobs, by_company, idx, confirmed, reserved, used)
            if job:
                used.add(job["job_id"])
        if how == "uncertain":
            uncertain.append({"entry": e, "job": cand, "score": round(score, 2)})
        if job:
            counts[how] += 1
            cards.setdefault(job["job_id"], {"job_id": job["job_id"], "job": job, "entries": [], "how": how, "tracker_only": False})
            cards[job["job_id"]]["entries"].append(e)
        else:
            counts["tracker-only"] += 1
            jid = f"tracker:{e['id']}"
            cards[jid] = {"job_id": jid, "job": None, "entries": [e], "how": "tracker-only", "tracker_only": True}
    merged = []
    for c in cards.values():   # newest-updated first: its status is the card's; the earliest day is its date
        c["entries"].sort(key=lambda e: (e.get("updatedAt") or 0, day(e) or ""), reverse=True)
        if len(c["entries"]) > 1:
            merged.append(c)
    return {"cards": list(cards.values()), "counts": counts, "uncertain": uncertain, "merged": merged}


def group_title(title: str) -> str:
    """The dashboard's card rule (web/lib/db.ts groupTitle): lowercase, no punctuation, Roman numerals as numbers."""
    return " ".join(ROMAN.get(w, w) for w in re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).split())


def copies(job: dict, jobs: list[dict], taken: set[str]) -> list[str]:
    """The job and its copies (the same dashboard card: same company and title, other locations or a job
    list's copy) not already another card's. Copies already Applied join too, so they show as one card."""
    t = group_title(job["title"])
    return [j["job_id"] for j in jobs if j["job_id"] == job["job_id"] or (
        j["company"] == job["company"] and group_title(j["title"]) == t and j["job_id"] not in taken)]


def apply(store: Store, p: dict, jobs: list[dict], now: str):
    """Write the plan: real jobs Applied with the tracker's date and stage (copies too), tracker-only
    cards for the rest, and stale tracker-only cards removed."""
    store.add_column_to("applications", "tracker_id", "TEXT")
    taken = {c["job_id"] for c in p["cards"]}
    keep_tracker_rows = set()
    for c in p["cards"]:
        e = c["entries"][0]   # the most recently updated entry decides the stage
        days = [d for d in (day(x) for x in c["entries"]) if d]
        applied_at = at(min(days)) if days else None   # merged entries: the first application's day
        stage = STAGES.get(e["status"], "applied")
        stage_at = (datetime.fromtimestamp(e["updatedAt"] / 1000, timezone.utc).isoformat(timespec="seconds")
                    if e.get("updatedAt") else applied_at or now)
        tracker_ids = ",".join(x["id"] for x in c["entries"])
        if c["tracker_only"]:
            keep_tracker_rows.add(c["job_id"])
            ids = [c["job_id"]]
            store.execute(
                "INSERT INTO jobs (job_id, company, title, location, url, source, tier, decision, status, via,"
                " first_seen_at, last_seen_at, posted_on) VALUES (?, ?, ?, ?, '', 'tracker', 3, 'match', 'applied', 'tracker', ?, ?, ?)"
                " ON CONFLICT (job_id) DO UPDATE SET company = EXCLUDED.company, title = EXCLUDED.title,"
                " location = EXCLUDED.location, status = 'applied'",
                (c["job_id"], e["company"], e["role"], e["location"] or "", applied_at or now, now, day(e)))
        else:
            ids = copies(c["job"], jobs, taken - {c["job_id"]})
            store.executemany("UPDATE jobs SET status = 'applied' WHERE job_id = ?", [(i,) for i in ids])
        for jid in ids:
            store.execute(
                "INSERT INTO applications (job_id, stage, applied_at, stage_at, tracker_id) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (job_id) DO UPDATE SET stage = EXCLUDED.stage, applied_at = EXCLUDED.applied_at,"
                " stage_at = EXCLUDED.stage_at, tracker_id = EXCLUDED.tracker_id",
                (jid, stage, applied_at, stage_at, tracker_ids))
            if e["status"] == "unsure":
                store.execute("UPDATE applications SET notes = CASE WHEN notes IS NULL OR notes = '' THEN ?"
                              " WHEN notes LIKE ? THEN notes ELSE notes || char(10) || ? END WHERE job_id = ?"
                              .replace("char(10)", "'\n'"), (UNSURE_NOTE, f"%{UNSURE_NOTE}%", UNSURE_NOTE, jid))
            timeline(store, jid, applied_at, stage, stage_at)
    # tracker-only cards whose entry now matches a Recon job, or left the tracker: gone
    stale = [r[0] for r in store.execute("SELECT job_id FROM jobs WHERE source = 'tracker'").fetchall()
             if r[0] not in keep_tracker_rows]
    for jid in stale:
        store.execute("DELETE FROM application_events WHERE job_id = ?", (jid,))
        store.execute("DELETE FROM applications WHERE job_id = ?", (jid,))
        store.execute("DELETE FROM jobs WHERE job_id = ?", (jid,))
    return stale


def timeline(store: Store, jid: str, applied_at: str | None, stage: str, stage_at: str):
    """An 'applied' event on the applied day, and one for the current stage if it's further along."""
    have = {s for (s,) in store.execute("SELECT stage FROM application_events WHERE job_id = ?", (jid,)).fetchall()}
    if "applied" not in have and applied_at:
        store.execute("INSERT INTO application_events (id, job_id, stage, at) VALUES (?, ?, 'applied', ?)",
                      (uuid.uuid4().hex, jid, applied_at))
    elif applied_at:
        store.execute("UPDATE application_events SET at = ? WHERE job_id = ? AND stage = 'applied'", (applied_at, jid))
    if stage != "applied" and stage not in have:
        store.execute("INSERT INTO application_events (id, job_id, stage, at) VALUES (?, ?, ?, ?)",
                      (uuid.uuid4().hex, jid, stage, stage_at))


def recon_only(store: Store, p: dict) -> list[tuple]:
    """Recon applications the tracker doesn't have, one per card: (company, title, applied day, url)."""
    synced = set()
    for c in p["cards"]:
        if not c["tracker_only"]:
            synced |= {c["job_id"]}
    tracked = {r[0] for r in store.execute("SELECT job_id FROM applications WHERE tracker_id IS NOT NULL").fetchall()} \
        if "tracker_id" in columns(store, "applications") else set()
    rows = store.execute(
        "SELECT j.job_id, j.company, j.title, a.applied_at, j.url FROM jobs j LEFT JOIN applications a ON a.job_id = j.job_id"
        " WHERE j.status = 'applied' AND j.source <> 'tracker'").fetchall()
    cards = {}
    for jid, company, title, applied, url in rows:
        if jid in synced or jid in tracked:
            continue
        cards.setdefault((company, title_key(title), (applied or "")[:10]), (company, title, (applied or "")[:10] or "no date", url))
    return sorted(cards.values(), key=lambda r: (r[0].lower(), r[1]))


def columns(store: Store, table: str) -> set[str]:
    return {d[0] for d in store.execute(f"SELECT * FROM {table} LIMIT 0").description}


def main(path: Path, dry_run: bool):
    store = Store(url=os.environ.get("DATABASE_URL"))
    entries = load(path)
    jobs = recon_jobs(store)
    p = plan(entries, jobs, confirmations())
    n = p["counts"]
    print(f"Tracker: {len(entries)} entries -> {len(p['cards'])} Applied cards")
    print(f"  by requisition ID: {n['req']}, by title: {n['title']}, confirmed by you: {n['confirmed']},"
          f" tracker-only: {n['tracker-only']} (uncertain among them: {len(p['uncertain'])})")
    if p["merged"]:
        print(f"Merged ({len(p['merged'])} jobs had more than one tracker entry; one card each):")
        for c in p["merged"]:
            print(f"  {c['job']['company']} | {c['job']['title']} <- " + "; ".join(f"{e['id']} ({day(e)}, {e['status']})" for e in c["entries"]))
    if p["uncertain"]:
        print("Uncertain (kept tracker-only; confirm in config/tracker_matches.csv as tracker_id,job_id or tracker_id,none):")
        for u in p["uncertain"]:
            print(f"  {u['entry']['id']}: {u['entry']['company']} | {u['entry']['role']}  ~{u['score']}  "
                  f"{u['job']['company']} | {u['job']['title']}  ({u['job']['job_id']})")
    if not dry_run:
        stale = apply(store, p, jobs, datetime.now(timezone.utc).isoformat(timespec="seconds"))
        store.commit()
        if stale:
            print(f"Removed {len(stale)} tracker-only cards (now matched to a Recon job, or no longer in the tracker)")
    only = recon_only(store, p)
    print(f"Recon applications not in the tracker ({len(only)}): add them there")
    for company, title, d, url in only:
        print(f"  {d} | {company} | {title} | {url}")
    store.close()
    return p


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", default=str(EXPORT))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    load_env()
    main(Path(a.path), a.dry_run)
