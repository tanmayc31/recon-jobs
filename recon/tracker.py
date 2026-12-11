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
from datetime import datetime, timedelta, timezone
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


ALIASES = CONFIG / "company_aliases.csv"   # one group per line, |-separated: "General Motors|GM"
PARENS = re.compile(r"\(([^)]*)\)")
_groups: dict[str, str] | None = None


def alias_groups(path: Path | None = None) -> dict[str, str]:
    """company key -> its group's first name's key ("gm" -> "general motors")."""
    global _groups
    if path is None and _groups is not None:
        return _groups
    out = {}
    path = path or ALIASES
    if path.exists():
        with open(path) as f:
            for r in csv.DictReader(f):
                keys = [company_key(n) for n in (r.get("names") or "").split("|") if n.strip()]
                out |= {k: keys[0] for k in keys if k}
    if path == ALIASES:
        _groups = out
    return out


def names(company: str) -> set[str]:
    """Every name a company goes by, as keys: the name, the name without its brackets, each name in them
    ("Alpha (Clubhouse)" -> alpha clubhouse, alpha, clubhouse), each mapped to its alias group."""
    raw = {company, PARENS.sub(" ", company or "")}
    for inside in PARENS.findall(company or ""):
        raw |= {part for part in inside.split(",")}
    groups = alias_groups()
    keys = {company_key(n) for n in raw} - {""}
    out = set(keys)
    for k in keys:   # an alias, or a name that starts with one ("Hpe Simplivity" -> HPE's group)
        out |= {g for a, g in groups.items() if k == a or k.startswith(a + " ")}
    return out


def _same(a: str, b: str) -> bool:
    return a == b or a.startswith(b + " ") or b.startswith(a + " ") or a.replace(" ", "") == b.replace(" ", "")


def same_company(a: str, b: str) -> bool:
    """The same company, by name, alias (config/company_aliases.csv) or a name in brackets."""
    return any(_same(x, y) for x in names(a) for y in names(b))


def buckets(company: str) -> set[str]:
    """Index keys: the first two letters of each name without spaces ("Form Energy" and "Formenergy": "fo")."""
    return {n.replace(" ", "")[:2] for n in names(company)}


def company_index(jobs: list[dict]) -> dict[str, list[dict]]:
    """Index key -> jobs: an entry only looks at jobs whose company could match."""
    idx = {}
    for j in jobs:
        for k in buckets(j["company"]):
            idx.setdefault(k, []).append(j)
    return idx


def candidates(company: str, idx: dict[str, list[dict]]) -> list[dict]:
    seen, out = set(), []
    for k in sorted(buckets(company)):
        for j in idx.get(k, []):
            if j["job_id"] not in seen and same_company(j["company"], company):
                seen.add(j["job_id"])
                out.append(j)
    return sorted(out, key=lambda j: j["job_id"])   # the same order every run: ties go the same way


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


REAL_MS = 1_577_836_800_000   # 2020-01-01 in epoch ms: 78 entries' createdAt is a small counter (23, 56), not a time


def day(entry: dict) -> str | None:
    """The applied day: dateApplied, else the day the entry was created (a real epoch-ms time), else None
    (undated: the dashboard asks for the day)."""
    if re.match(r"\d{4}-\d{2}-\d{2}", entry.get("dateApplied") or ""):
        return entry["dateApplied"][:10]
    if (entry.get("createdAt") or 0) >= REAL_MS:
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
        f"SELECT {', '.join(JOB_COLS)} FROM jobs WHERE source <> 'tracker' ORDER BY job_id").fetchall()]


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
    for t in sorted(tokens(f"{entry['role']} {entry['id']}")):   # sorted: the same answer every run
        hits = [j for j in idx.get(t, []) if same_company(j["company"], entry["company"])]
        if hits:
            return "req", pick(hits, entry), 1.0, hits   # every job carrying the req is this application
    mine = tokens(f"{entry['role']} {entry['id']}")
    cands = [j for j in candidates(entry["company"], by_company)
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
                                       -(datetime.fromisoformat(j["first_seen_at"]).timestamp() if j["first_seen_at"] else 0),
                                       j["job_id"]))[0]


def plan(entries: list[dict], jobs: list[dict], confirmed: dict) -> dict:
    """Which card each entry becomes. Returns {'cards': [...], 'counts': {...}, 'uncertain': [...], 'merged': [...]}.
    A card: {'job_id', 'entries' (newest first), 'how', 'tracker_only'}."""
    by_company = company_index(jobs)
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
            cards.setdefault(job["job_id"], {"job_id": job["job_id"], "job": job, "entries": [], "how": how,
                                             "tracker_only": False, "also": set()})
            cards[job["job_id"]]["entries"].append(e)
            if how == "req":   # the same posting under another name (HPE 1218395 also as "Hpe Simplivity")
                cards[job["job_id"]]["also"] |= {j["job_id"] for j in cand or []}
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


def card_key(job: dict) -> tuple[str, str]:
    """The dashboard's card (web/lib/db.ts groupKey): company and title without case, spaces or punctuation."""
    return re.sub(r"[^a-z0-9]+", "", (job["company"] or "").lower()), group_title(job["title"])


MAX_COPIES = 5   # more same-title postings than this: a generic title ("Software Development Engineer" at
#                  Amazon: 16 different teams), not copies of one job


def copies(job: dict, same: list[dict], taken: set[str]) -> list[str]:
    """The job and its copies (the same dashboard card: same company and title, other locations or a job
    list's copy) not already another card's. Copies already Applied join too, so they show as one card.
    same: the jobs of the job's company and its other names."""
    t = group_title(job["title"])
    found = [j["job_id"] for j in same if j["job_id"] != job["job_id"] and group_title(j["title"]) == t
             and j["job_id"] not in taken]
    return [job["job_id"]] + (found if len(found) <= MAX_COPIES else [])


def chunks(items: list, n: int = 500):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def apply(store: Store, p: dict, jobs: list[dict], now: str) -> list[str]:
    """Write the plan: real jobs Applied with the tracker's date and stage (copies too), tracker-only
    cards for the rest, stale tracker-only cards removed. Batched: a few round trips in all, not a few
    per card (Supabase is ~100 ms away: per-card writes took two minutes)."""
    store.add_column_to("applications", "tracker_id", "TEXT")
    store.add_column_to("applications", "prev_status", "TEXT")   # the job's status before the import marked it Applied
    taken = {c["job_id"] for c in p["cards"]} | {i for c in p["cards"] for i in c.get("also", ())}
    idx = company_index(jobs)
    status_of = {j["job_id"]: j["status"] for j in jobs}
    by_id = {j["job_id"]: j for j in jobs}
    tracker_rows, statuses, apps, unsure = [], [], [], []
    for c in p["cards"]:
        e = c["entries"][0]   # the most recently updated entry decides the stage
        days = [d for d in (day(x) for x in c["entries"]) if d]
        applied_at = at(min(days)) if days else None   # merged entries: the first application's day
        stage = STAGES.get(e["status"], "applied")
        stage_at = (datetime.fromtimestamp(e["updatedAt"] / 1000, timezone.utc).isoformat(timespec="seconds")
                    if e.get("updatedAt") else applied_at or now)
        tracker_ids = ",".join(x["id"] for x in c["entries"])
        if c["tracker_only"]:
            ids = [c["job_id"]]
            tracker_rows.append((c["job_id"], e["company"], e["role"], e["location"] or "", applied_at or now, now, day(e)))
        else:
            if c["how"] == "req":   # the req's own jobs only: same-title postings are other jobs (Amazon's 16 SDEs)
                ids = [c["job_id"]] + sorted(c["also"] - {c["job_id"]})
            else:
                ids = copies(c["job"], candidates(c["job"]["company"], idx), taken - {c["job_id"]})
            # only jobs the dashboard shows as this same card ride along: a job list's row for the same req
            # under another title or name ("Hpe Simplivity | Cloud Engineer", Act's and Bjak's boards) would be a
            # second card, and "Rocket Lab Corporation" is not Rocket Companies
            card = card_key(c["job"])
            ids = [i for i in ids if i == c["job_id"] or card_key(by_id[i]) == card]
            statuses += [(i,) for i in ids]
        apps += [(i, stage, applied_at, stage_at, tracker_ids, None if status_of.get(i, "applied") == "applied"
                  else status_of[i]) for i in ids]
        if e["status"] == "unsure":
            unsure += ids
    store.executemany(
        "INSERT INTO jobs (job_id, company, title, location, url, source, tier, decision, status, via,"
        " first_seen_at, last_seen_at, posted_on) VALUES (?, ?, ?, ?, '', 'tracker', 3, 'match', 'applied', 'tracker', ?, ?, ?)"
        " ON CONFLICT (job_id) DO UPDATE SET company = EXCLUDED.company, title = EXCLUDED.title,"
        " location = EXCLUDED.location, status = 'applied'", tracker_rows)
    store.executemany("UPDATE jobs SET status = 'applied' WHERE job_id = ?", statuses)
    store.executemany(
        "INSERT INTO applications (job_id, stage, applied_at, stage_at, tracker_id, prev_status) VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (job_id) DO UPDATE SET stage = EXCLUDED.stage, applied_at = EXCLUDED.applied_at,"
        " stage_at = EXCLUDED.stage_at, tracker_id = EXCLUDED.tracker_id,"
        " prev_status = COALESCE(applications.prev_status, EXCLUDED.prev_status)", apps)
    store.executemany("UPDATE applications SET notes = CASE WHEN notes IS NULL OR notes = '' THEN ?"
                      " WHEN notes LIKE ? THEN notes ELSE notes || '\n' || ? END WHERE job_id = ?",
                      [(UNSURE_NOTE, f"%{UNSURE_NOTE}%", UNSURE_NOTE, i) for i in unsure])
    timelines(store, apps)
    synced = {a[0] for a in apps}
    card_ids = {a[4] for a in apps}
    # matched on an earlier run, not now. The import made it Applied (prev_status kept, or it rode along as a
    # copy of a card that's still here): back where it was. Else it was yours already: stays, untracked
    undo, untrack = [], []
    for jid, prev, tid in store.execute("SELECT job_id, prev_status, tracker_id FROM applications"
                                        " WHERE tracker_id IS NOT NULL").fetchall():
        if jid in synced:
            continue
        if prev or tid in card_ids:
            undo.append((jid, prev))
        else:
            untrack.append((jid,))
    store.executemany("UPDATE applications SET tracker_id = NULL WHERE job_id = ?", untrack)
    restore = [(prev or ("backlog" if not fresh_job(store, jid) else "new"), jid) for jid, prev in undo]
    store.executemany("UPDATE jobs SET status = ? WHERE job_id = ? AND source <> 'tracker'", restore)
    for table in ("application_events", "applications"):
        store.executemany(f"DELETE FROM {table} WHERE job_id = ?", [(j,) for j, _ in undo if not j.startswith("tracker:")])
    p["undone"] = [j for j, _ in undo]
    # tracker-only cards whose entry now matches a Recon job, or left the tracker: gone
    stale = [r[0] for r in store.execute("SELECT job_id FROM jobs WHERE source = 'tracker'").fetchall() if r[0] not in synced]
    for table in ("application_events", "applications", "jobs"):
        store.executemany(f"DELETE FROM {table} WHERE job_id = ?", [(j,) for j in stale])
    return stale


def fresh_job(store: Store, jid: str) -> bool:
    """Found in the last 3 days: New rather than Backlog when put back."""
    row = store.execute("SELECT first_seen_at FROM jobs WHERE job_id = ?", (jid,)).fetchone()
    return bool(row and row[0] and datetime.fromisoformat(row[0]) > datetime.now(timezone.utc) - timedelta(days=3))


def timelines(store: Store, apps: list[tuple]):
    """An 'applied' event on the applied day, and one for the current stage if it's further along."""
    have = {}
    ids = [a[0] for a in apps]
    for chunk in chunks(ids):
        for jid, stage in store.execute(f"SELECT job_id, stage FROM application_events WHERE job_id IN"
                                        f" ({','.join('?' * len(chunk))})", tuple(chunk)).fetchall():
            have.setdefault(jid, set()).add(stage)
    inserts, moves = [], []
    for jid, stage, applied_at, stage_at, *_ in apps:
        got = have.get(jid, set())
        if applied_at and "applied" not in got:
            inserts.append((uuid.uuid4().hex, jid, "applied", applied_at))
        elif applied_at:
            moves.append((applied_at, jid))
        if stage != "applied" and stage not in got:
            inserts.append((uuid.uuid4().hex, jid, stage, stage_at))
    store.executemany("INSERT INTO application_events (id, job_id, stage, at) VALUES (?, ?, ?, ?)", inserts)
    store.executemany("UPDATE application_events SET at = ? WHERE job_id = ? AND stage = 'applied'", moves)


def recon_only(store: Store, p: dict) -> list[tuple]:
    """Recon applications the tracker doesn't have, one per card: (company, title, applied day, url)."""
    synced = set()
    for c in p["cards"]:
        if not c["tracker_only"]:
            synced |= {c["job_id"]}
    tracked = {r[0] for r in store.execute("SELECT job_id FROM applications WHERE tracker_id IS NOT NULL").fetchall()} \
        if "tracker_id" in columns(store, "applications") else set()   # this run's matches (stale links cleared)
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
        if p.get("undone"):
            print(f"Put back {len(p['undone'])} jobs an earlier import had marked Applied but no entry matches now:"
                  f" {', '.join(sorted(p['undone']))}")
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
