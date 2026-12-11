"""Memory: remembers every job so we only alert on NEW ones.

SQLite locally by default; Postgres (e.g. Supabase) when given a DATABASE_URL.
"""
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from recon.models import Job
from recon.roles import level, role_type

DB = Path(__file__).parent.parent / "data" / "recon.db"
DESC_CHARS = 12000  # stored description length (matches only); EY's postings ran past 8,000
FRESH_DAYS = 3      # a first-run job posted this recently is news, not backlog
MISSES_TO_CLOSE = 2  # complete fetches in a row without the job before it counts as closed
RECHECK_CLOSED = 60  # a run asks the open check again about at most this many listed-but-closed jobs
RECHECK_DAYS = 30    # ...closed this recently
AI_COLUMNS = [("description", "TEXT"), ("fit_score", "INTEGER"), ("ai_why", "TEXT"),
              ("ai_missing", "TEXT"), ("ai_resume", "TEXT"), ("ai_seniority", "TEXT"),
              ("ai_sponsorship", "TEXT"), ("ai_years", "INTEGER"), ("ai_max_years", "INTEGER"), ("ai_skip", "TEXT"),
              ("ai_scored_at", "TEXT"), ("ai_skills", "INTEGER"), ("ai_level", "INTEGER"), ("ai_domain", "INTEGER")]

SCHEMA = ["""
CREATE TABLE IF NOT EXISTS jobs (
    job_id        TEXT PRIMARY KEY,
    company       TEXT,
    title         TEXT,
    location      TEXT,
    url           TEXT,
    source        TEXT,
    tier          INTEGER,
    posted_at     TEXT,   -- what the site says: ISO date, or Workday text "Posted 30+ Days Ago"
    first_seen_at TEXT,   -- when Recon first saw it (our own clock)
    last_seen_at  TEXT,
    decision      TEXT,   -- 'match', 'skip', or 'unverified' (no description yet)
    reason        TEXT,   -- why skipped, or flags for matches
    min_years     INTEGER,
    site_updated_at TEXT, -- the site's last-edit time, when it has one (Greenhouse)
    status        TEXT DEFAULT 'new',  -- new / backlog / applied / later / skipped / closed
    description   TEXT,   -- matches only (trimmed), for the AI judge
    openings      INTEGER DEFAULT 1,  -- Amazon: identical title + location postings in this job
    source_ids    TEXT,   -- Amazon: the site's job IDs behind it, comma-separated
    role_type     TEXT,   -- from the title (recon/roles.py): swe, backend, cloud, ...
    level         TEXT,   -- entry / ii / unknown (recon/roles.py level: title, then AI, then years)
    via           TEXT,   -- 'list' (a GitHub job list), 'email' (a Jobright alert), 'alert' (a Workday alert email) or 'you' (dashboard
                          -- "Add job"); null: found on its board
    posted_on     TEXT,   -- posted_at as an ISO date (Workday's "Posted 3 Days Ago" resolved)
    my_rating     INTEGER, -- your 👍 (1) / 👎 (-1) from the dashboard; null if unrated
    missed_runs   INTEGER DEFAULT 0, -- complete fetches of its company in a row without it
    closed_at     TEXT,   -- set after MISSES_TO_CLOSE misses; cleared if it reappears. status is
                          -- kept: hidden from New/Backlog/Later, a badge in Applied
    closed_reason TEXT,   -- 'board' (gone from the listing) or 'api' (the site's API says gone)
    rated_at      TEXT,
    -- AI judge (recon/judge.py); ai_scored_at is NULL until judged
    fit_score     INTEGER, -- overall: weighted sum of the three rubric parts below
    ai_skills     INTEGER, -- rubric parts, 0-100: skills match, level fit, domain fit
    ai_level      INTEGER,
    ai_domain     INTEGER,
    ai_why        TEXT,
    ai_missing    TEXT,   -- comma-separated skills
    ai_resume     TEXT,   -- 'ai' or 'general'
    ai_seniority  TEXT,
    ai_sponsorship TEXT,  -- ok / no / unclear
    ai_years      INTEGER,
    ai_max_years  INTEGER, -- most experience the posting allows (null: no cap)
    ai_skip       TEXT,   -- 'ai: <reason>' if the AI vetoed it; survives --recheck
    ai_scored_at  TEXT
);
""", """
CREATE TABLE IF NOT EXISTS added (
    id            TEXT PRIMARY KEY,
    url           TEXT,               -- what you pasted in the dashboard's "Add job" box
    added_at      TEXT,
    state         TEXT DEFAULT 'queued',   -- queued / added / skipped / gone / needs link / failed / kept
    message       TEXT,
    job_id        TEXT                -- the job it became (recon/add.py)
);
""", """
CREATE TABLE IF NOT EXISTS sponsors (
    company       TEXT PRIMARY KEY,   -- companies.csv name (config/sponsors.csv recon_company)
    filings       INTEGER,            -- certified H-1B software LCA filings, summed over its employers
    employers     TEXT                -- the DOL employer names behind it
);
""", """
CREATE TABLE IF NOT EXISTS companies (
    company       TEXT PRIMARY KEY,   -- fetched successfully at least once
    first_run_at  TEXT                -- jobs found in this first run are backlog, not new
);
""", """
CREATE TABLE IF NOT EXISTS found_boards (
    company       TEXT PRIMARY KEY,   -- a supported board a job list surfaced (recon/discover.py),
    ats           TEXT,               -- scanned like a companies.csv row: CI can't commit to the repo
    slug          TEXT,
    tier          TEXT,
    added_at      TEXT
);
""", """
CREATE TABLE IF NOT EXISTS chores (
    name          TEXT PRIMARY KEY,   -- a timed job (recon/chores.py): weekly recheck, open checks
    last_run_at   TEXT
);
""", """
CREATE TABLE IF NOT EXISTS state (
    name          TEXT PRIMARY KEY,   -- small values a source keeps between runs (JobsPipe's delta cursor)
    value         TEXT
);
""", """
CREATE TABLE IF NOT EXISTS referrals (
    company       TEXT PRIMARY KEY,   -- who can refer you, from config/referrals.csv (private, gitignored):
    contact       TEXT                -- kept here so GitHub's lanes and the dashboard see it; never in logs
);
""", """
CREATE TABLE IF NOT EXISTS company_runs (
    company       TEXT PRIMARY KEY,
    last_run_at   TEXT                -- the last time a run started this company (main.rotate)
);
""", """
CREATE TABLE IF NOT EXISTS applications (
    job_id        TEXT PRIMARY KEY,   -- a job you applied to (jobs.status 'applied' still drives the tabs)
    stage         TEXT DEFAULT 'applied',  -- applied / assessment / interview / offer / rejected / ghosted / withdrawn
    applied_at    TEXT,               -- null: applied before Recon tracked dates
    stage_at      TEXT,               -- last stage change
    notes         TEXT,
    referral      TEXT,               -- who referred you
    resume        TEXT,               -- resume version used
    contact       TEXT,               -- recruiter / contact name
    link          TEXT,               -- assessment or interview link
    deadline      TEXT,               -- ISO dates
    follow_up     TEXT,
    prep          TEXT,               -- AI prep checklist (recon/prep.py), editable in the dashboard
    prep_state    TEXT,               -- queued / done / failed
    prep_at       TEXT
);
""", """
CREATE TABLE IF NOT EXISTS application_events (
    id            TEXT PRIMARY KEY,
    job_id        TEXT,
    stage         TEXT,               -- the stage it moved to
    at            TEXT
);
"""]

# the dashboard's tab filters and sorts (web/lib/db.ts); applications.job_id is its primary key.
# Made after the column migrations below: old tables get closed_at, posted_on, ... first
INDEXES = [
    "CREATE INDEX IF NOT EXISTS jobs_tab ON jobs (status, decision, closed_at)",
    "CREATE INDEX IF NOT EXISTS jobs_decision ON jobs (decision)",
    "CREATE INDEX IF NOT EXISTS jobs_closed_at ON jobs (closed_at)",
    "CREATE INDEX IF NOT EXISTS jobs_company ON jobs (company)",
    "CREATE INDEX IF NOT EXISTS jobs_fit_score ON jobs (fit_score)",
    "CREATE INDEX IF NOT EXISTS jobs_first_seen_at ON jobs (first_seen_at)",
    "CREATE INDEX IF NOT EXISTS jobs_posted_on ON jobs (posted_on)",
    "CREATE INDEX IF NOT EXISTS application_events_job_id ON application_events (job_id)"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


WORKDAY_AGO = re.compile(r"posted\s+(today|yesterday|(\d+)\+?\s+days?\s+ago)", re.I)


def posted_on(posted_at: str | None, seen_at: str) -> str | None:
    """'2026-11-10T..' -> '2026-11-10'; Workday 'Posted 3 Days Ago' seen on Nov 10 -> '2026-11-07'.
    'Posted 30+ Days Ago' becomes 30 days back: an upper bound, kept from the first sighting."""
    if not posted_at:
        return None
    if re.match(r"\d{4}-\d{2}-\d{2}", posted_at):
        return posted_at[:10]
    m = WORKDAY_AGO.search(posted_at)
    if not m:
        return None
    days = 0 if m[1].lower() == "today" else 1 if m[1].lower() == "yesterday" else int(m[2])
    return (datetime.fromisoformat(seen_at).date() - timedelta(days=days)).isoformat()


def fresh(posted_at: str | None, seen_at: str) -> bool:
    """Posted within FRESH_DAYS of seen_at, by the site's own date (ISO, or Workday's
    "Posted 2 Days Ago"). No date, or "Posted 30+ Days Ago": not fresh."""
    d = posted_on(posted_at, seen_at)
    return d is not None and (datetime.fromisoformat(seen_at).date() - datetime.fromisoformat(d).date()).days <= FRESH_DAYS


# keep the earliest date: "30+ Days Ago" would otherwise creep forward every run
EARLIEST = "posted_on=CASE WHEN posted_on IS NULL OR ? < posted_on THEN ? ELSE posted_on END"


class Store:
    def __init__(self, path: Path = DB, url: str | None = None):
        if url:
            import psycopg   # only needed for Postgres
            # prepare_threshold=None: Supabase's pooler can't handle prepared statements
            self.db = psycopg.connect(url, prepare_threshold=None)
            self.placeholder = "%s"
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path)
            self.placeholder = "?"
        for statement in SCHEMA:
            self.db.execute(statement)
        self.db.commit()
        for name, kind in [("site_updated_at", "TEXT"), ("openings", "INTEGER DEFAULT 1"),
                           ("source_ids", "TEXT"), ("role_type", "TEXT"), ("posted_on", "TEXT"),
                           ("my_rating", "INTEGER"), ("rated_at", "TEXT"),
                           ("missed_runs", "INTEGER DEFAULT 0"), ("closed_at", "TEXT"),
                           ("closed_reason", "TEXT"), ("level", "TEXT"), ("via", "TEXT")] + AI_COLUMNS:
            self.add_column(name, kind)   # tables made before these existed
        for statement in INDEXES:
            self.db.execute(statement)
        self.db.commit()
        self.backfill()

    def add_column(self, name: str, kind: str):
        try:
            self.db.execute(f"SELECT {name} FROM jobs LIMIT 0")
        except Exception:
            self.db.rollback()   # Postgres aborts the transaction on error
            self.db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
            self.db.commit()

    def add_column_to(self, table: str, name: str, kind: str):
        """A column on another table (tables made before it existed)."""
        try:
            self.db.execute(f"SELECT {name} FROM {table} LIMIT 0")
        except Exception:
            self.db.rollback()
            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            self.db.commit()

    def backfill(self):
        """Rows saved before role_type / posted_on existed: fill them in once.
        posted_on is resolved against last_seen_at, when the site's text was read."""
        rows = self.execute("SELECT job_id, title, posted_at, last_seen_at FROM jobs WHERE role_type IS NULL").fetchall()
        if rows:
            self.executemany(
                "UPDATE jobs SET role_type=?, posted_on=COALESCE(posted_on, ?) WHERE job_id=?",
                [(role_type(t), posted_on(p, seen or now()), jid) for jid, t, p, seen in rows])
            self.db.commit()
        if self.execute("SELECT 1 FROM jobs WHERE level IS NULL LIMIT 1").fetchone():
            self.refresh_levels()
            self.db.commit()

    def refresh_levels(self, job_ids: list[str] | None = None):
        """Recompute level from the title, the AI's seniority and the required years. All rows,
        or just job_ids (after saving or judging them)."""
        sql = "SELECT job_id, title, min_years, ai_seniority, ai_years FROM jobs"
        rows = []
        if job_ids is None:
            rows = self.execute(sql).fetchall()
        for i in range(0, len(job_ids or []), 1000):
            chunk = job_ids[i:i + 1000]
            rows += self.execute(f"{sql} WHERE job_id IN ({','.join('?' * len(chunk))})", tuple(chunk)).fetchall()
        self.executemany("UPDATE jobs SET level=? WHERE job_id=?",
                         [(level(t, y, sen, ay), jid) for jid, t, y, sen, ay in rows])

    def replace_sponsors(self, rows: list[tuple[str, int, str]]):
        """(company, filings, employers): the whole table, from config/sponsors.csv."""
        self.execute("DELETE FROM sponsors")
        self.executemany("INSERT INTO sponsors (company, filings, employers) VALUES (?, ?, ?)", rows)

    def execute(self, sql: str, params: tuple = ()):
        """Run SQL written with ? placeholders on either backend."""
        return self.db.execute(sql.replace("?", self.placeholder), params)

    def executemany(self, sql: str, rows: list[tuple]):
        if not rows:
            return
        cur = self.db.cursor()   # psycopg pipelines executemany: one round trip, not one per row
        cur.executemany(sql.replace("?", self.placeholder), rows)

    def is_empty(self) -> bool:
        return self.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

    def known_jobs(self) -> dict[str, tuple[str, str | None, int | None]]:
        """job_id -> (decision, reason, min_years) for every judged job. Unverified rows
        (description fetch failed) are left out, so the next run fetches and judges them."""
        return {r[0]: (r[1], r[2], r[3]) for r in self.execute(
            "SELECT job_id, decision, reason, min_years FROM jobs WHERE decision <> 'unverified'").fetchall()}

    def found_boards(self) -> list[dict]:
        rows = self.execute("SELECT company, ats, slug, tier FROM found_boards ORDER BY added_at").fetchall()
        return [{"company": c, "ats": a, "slug": s, "tier": t} for c, a, s, t in rows]

    def add_found_boards(self, boards: list[dict]):
        self.executemany("INSERT INTO found_boards (company, ats, slug, tier, added_at) VALUES (?, ?, ?, ?, ?)"
                         " ON CONFLICT (company) DO NOTHING",
                         [(b["company"], b["ats"], b["slug"], str(b["tier"]), now()) for b in boards])

    def found_since(self, since: str) -> list[dict]:
        rows = self.execute("SELECT company, ats, slug, tier FROM found_boards WHERE added_at >= ? ORDER BY added_at",
                            (since,)).fetchall()
        return [{"company": c, "ats": a, "slug": s, "tier": t} for c, a, s, t in rows]

    def demote_found(self, since: str) -> list[str]:
        """Auto-added Tier 2 boards added before `since` with no US entry-level match posted since
        then: Tier 3 (their stored jobs too, for the dashboard's tier filter). Returns the companies."""
        names = [c for (c,) in self.execute(
            "SELECT company FROM found_boards f WHERE tier = '2' AND added_at < ? AND NOT EXISTS ("
            " SELECT 1 FROM jobs j WHERE j.company = f.company AND j.decision = 'match' AND j.level = 'entry'"
            " AND COALESCE(j.posted_on, SUBSTR(j.first_seen_at, 1, 10)) >= ?) ORDER BY company",
            (since, since[:10])).fetchall()]
        for c in names:
            self.execute("UPDATE found_boards SET tier = '3' WHERE company = ?", (c,))
            self.execute("UPDATE jobs SET tier = 3 WHERE company = ? AND tier = 2", (c,))
        return names

    def claim(self, name: str, since: str, at: str) -> bool:
        """Mark chore `name` as run at `at` unless it already ran at or after `since`. True: it's
        yours to run. One statement, so two lanes starting together can't both claim it."""
        row = self.execute(
            "INSERT INTO chores (name, last_run_at) VALUES (?, ?) ON CONFLICT (name) DO UPDATE"
            " SET last_run_at = EXCLUDED.last_run_at WHERE chores.last_run_at < ? RETURNING name",
            (name, at, since)).fetchone()
        self.commit()
        return row is not None

    def referrals(self) -> dict[str, str]:
        """company (lowercase) -> contact."""
        return {c.lower(): contact for c, contact in self.execute("SELECT company, contact FROM referrals").fetchall()}

    def replace_referrals(self, contacts: dict[str, str]):
        """The whole table, from config/referrals.csv (keys as written there)."""
        self.execute("DELETE FROM referrals")
        self.executemany("INSERT INTO referrals (company, contact) VALUES (?, ?)", list(contacts.items()))

    def get_state(self, name: str) -> str | None:
        row = self.execute("SELECT value FROM state WHERE name = ?", (name,)).fetchone()
        return row[0] if row else None

    def set_state(self, name: str, value: str | None):
        self.execute("DELETE FROM state WHERE name = ?", (name,))
        if value is not None:
            self.execute("INSERT INTO state (name, value) VALUES (?, ?)", (name, value))

    def last_runs(self) -> dict[str, str]:
        """company -> when a run last started it (never started: missing)."""
        return dict(self.execute("SELECT company, last_run_at FROM company_runs").fetchall())

    def mark_runs(self, companies: list[str]):
        t = now()
        self.executemany("INSERT INTO company_runs (company, last_run_at) VALUES (?, ?)"
                         " ON CONFLICT (company) DO UPDATE SET last_run_at = EXCLUDED.last_run_at", [(c, t) for c in companies])

    def seen_companies(self) -> set[str]:
        return {r[0] for r in self.execute("SELECT company FROM companies").fetchall()}

    def mark_seen(self, companies: list[str]):
        t = now()
        self.executemany("INSERT INTO companies (company, first_run_at) VALUES (?, ?)"
                         " ON CONFLICT (company) DO NOTHING", [(c, t) for c in companies])

    def upsert(self, job: Job, decision: str, reason: str | None, min_years: int | None,
               status: str = "new") -> bool:
        """Save the job. Returns True if this is the first time we've seen it."""
        return bool(self.upsert_many([(job, decision, reason, min_years, status)]))

    def touch_many(self, jobs: list[Job]):
        """Known jobs still listed: refresh last_seen, the site's dates and openings, nothing else."""
        t = now()
        self.executemany(
            "UPDATE jobs SET last_seen_at=?, posted_at=COALESCE(?, posted_at),"
            " site_updated_at=COALESCE(?, site_updated_at), openings=?, source_ids=COALESCE(?, source_ids),"
            f" {EARLIEST} WHERE job_id=?",
            [(t, j.posted_at, j.updated_at, j.openings, j.source_ids, *[posted_on(j.posted_at, t)] * 2, j.job_id)
             for j in jobs])

    def upsert_many(self, rows: list[tuple[Job, str, str | None, int | None, str]]) -> set[str]:
        """Save (job, decision, reason, min_years, status) rows in two batches.
        Returns the job_ids seen for the first time. status only applies to new rows;
        it never overwrites what the user chose. An AI veto (ai_skip) beats a rule match, and a match
        you added or kept yourself (via 'you') stays a match whatever the rules say later."""
        latest = {r[0].job_id: r for r in rows}   # a board can list the same job twice
        ids = list(latest)
        vetoed, yours = {}, set()   # known job_id -> ai_skip (or None); your own matches
        for i in range(0, len(ids), 1000):
            chunk = ids[i:i + 1000]
            for job_id, skip, via, decision in self.execute(
                    f"SELECT job_id, ai_skip, via, decision FROM jobs WHERE job_id IN ({','.join('?' * len(chunk))})",
                    tuple(chunk)):
                vetoed[job_id] = skip
                if via == "you" and decision == "match":
                    yours.add(job_id)
        t = now()

        def desc(j, d):   # matches only, and jobs you added (you may keep one the filters skip)
            return j.description[:DESC_CHARS] if (d == "match" or j.via == "you") and j.description else None

        updates = []
        for j, d, r, y, _ in latest.values():
            if j.job_id not in vetoed:
                continue
            if d == "match" and vetoed[j.job_id]:
                d, r = "skip", vetoed[j.job_id]
            elif d == "skip" and j.job_id in yours:
                d, r = "match", None   # you chose to keep it
            updates.append((t, j.title or None, d, r, y, j.posted_at, j.updated_at, desc(j, d), j.openings, j.source_ids,
                            role_type(j.title), *[posted_on(j.posted_at, t)] * 2, j.via, j.job_id))
        # title too: a board renames jobs (Abnormal "Software Engineer II - Insider Risk" -> "Senior ..."),
        # and the verdict is made on the new one. Not location: Workday's search says "4 Locations"
        self.executemany(
            "UPDATE jobs SET last_seen_at=?, title=COALESCE(?, title), decision=?, reason=?, min_years=?,"
            " posted_at=COALESCE(?, posted_at), site_updated_at=COALESCE(?, site_updated_at),"
            " description=COALESCE(?, description), openings=?, source_ids=COALESCE(?, source_ids),"
            f" role_type=?, {EARLIEST}, via=COALESCE(via, ?) WHERE job_id=?", updates)
        self.executemany(
            "INSERT INTO jobs (job_id, company, title, location, url, source, tier, posted_at, first_seen_at,"
            " last_seen_at, decision, reason, min_years, site_updated_at, status, description, openings, source_ids,"
            " role_type, posted_on, via) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(j.job_id, j.company, j.title, j.location, j.url, j.source, j.tier,
              j.posted_at, t, t, d, r, y, j.updated_at, s, desc(j, d), j.openings, j.source_ids,
              role_type(j.title), posted_on(j.posted_at, t), j.via)
             for j, d, r, y, s in latest.values() if j.job_id not in vetoed])
        self.refresh_levels(ids)
        return set(ids) - set(vetoed)

    def track_listings(self, listed: dict[str, set[str]]) -> tuple[int, int]:
        """listed: company -> every job_id on its board, from a complete fetch. Jobs missing
        MISSES_TO_CLOSE times in a row are closed; a job closed that way reopens when it's listed
        again. A job the site's API called gone stays closed here: Ashby lists jobs whose pages are
        switched off, and a Greenhouse board can list a job its API answers 404 for. Those are
        asked again instead (listed_but_closed). Returns (closed, reopened)."""
        t, names, updates, closed, reopened = now(), list(listed), [], 0, 0
        for i in range(0, len(names), 500):
            chunk = names[i:i + 500]
            for job_id, company, missed, closed_at, why in self.execute(
                    "SELECT job_id, company, COALESCE(missed_runs, 0), closed_at, closed_reason FROM jobs"
                    f" WHERE company IN ({','.join('?' * len(chunk))}) AND source <> 'tracker'", tuple(chunk)).fetchall():
                if job_id in listed[company]:
                    if why == "api":
                        continue
                    if missed or closed_at:
                        updates.append((0, None, None, job_id))
                        reopened += bool(closed_at)
                elif not closed_at:
                    missed += 1
                    shut = missed >= MISSES_TO_CLOSE
                    updates.append((missed, t if shut else None, "board" if shut else None, job_id))
                    closed += shut
        self.executemany("UPDATE jobs SET missed_runs=?, closed_at=?, closed_reason=? WHERE job_id=?", updates)
        return closed, reopened

    def just_missed(self, companies: list[str]) -> list[dict]:
        """Open matches (and Later) a complete listing just missed for the first time."""
        cols = ["job_id", "source", "url", "source_ids", "company", "title"]
        out = []
        for i in range(0, len(companies), 500):
            chunk = companies[i:i + 500]
            out += [dict(zip(cols, r)) for r in self.execute(
                f"SELECT {', '.join(cols)} FROM jobs WHERE missed_runs = 1 AND closed_at IS NULL"
                " AND ((decision = 'match' AND status IN ('new', 'backlog')) OR status = 'later')"
                f" AND company IN ({','.join('?' * len(chunk))})", tuple(chunk)).fetchall()]
        return out

    def listed_but_closed(self, listed: dict[str, set[str]], before: str, limit: int = RECHECK_CLOSED) -> list[dict]:
        """Matches (and Later) the open check closed before `before` that a complete listing still shows,
        closed in the last RECHECK_DAYS: asked again, since the check can be wrong for a few hours (TikTok's
        job pages came back empty on Dec 3; Lever and Microsoft answered errors). Newest closures first."""
        cols = ["job_id", "source", "url", "source_ids", "company", "title"]
        since = (datetime.fromisoformat(before) - timedelta(days=RECHECK_DAYS)).isoformat(timespec="seconds")
        ids = {j for jobs in listed.values() for j in jobs}
        out, names = [], list(listed)
        for i in range(0, len(names), 500):
            chunk = names[i:i + 500]
            out += [r for r in self.execute(
                f"SELECT {', '.join(cols)}, closed_at FROM jobs WHERE closed_reason = 'api' AND closed_at < ?"
                " AND closed_at >= ? AND ((decision = 'match' AND status IN ('new', 'backlog')) OR status = 'later')"
                f" AND company IN ({','.join('?' * len(chunk))})", (before, since, *chunk)).fetchall() if r[0] in ids]
        out.sort(key=lambda r: r[-1], reverse=True)
        return [dict(zip(cols, r[:-1])) for r in out[:limit]]

    def reopen(self, job_ids: list[str]):
        self.executemany("UPDATE jobs SET closed_at = NULL, closed_reason = NULL, missed_runs = 0 WHERE job_id = ?",
                         [(i,) for i in job_ids])

    def close_jobs(self, job_ids: list[str]):
        """Close jobs the site's API says are gone (recon/linkcheck.py)."""
        self.executemany("UPDATE jobs SET closed_at=?, closed_reason='api' WHERE job_id=? AND closed_at IS NULL",
                         [(now(), i) for i in job_ids])

    def list_ids(self) -> set[str]:
        """Job-list rows already saved (recon/sources/listings.py): their links aren't resolved again."""
        return {r[0] for r in self.execute("SELECT source_ids FROM jobs WHERE via = 'list'").fetchall()}

    def covered_keys(self) -> set[tuple[str, str]]:
        """(company, title), lowercase, of every saved job: a job list's copy of one of these is
        skipped (lists repeat each other and our adapters). Not the location: lists write it their
        own way ("Redmond, WA" for Eightfold's "Redmond, WA, US")."""
        return {(c.lower(), t.lower()) for c, t in self.execute("SELECT company, title FROM jobs").fetchall()}

    def job_urls(self) -> set[str]:
        return {r[0] for r in self.execute("SELECT url FROM jobs WHERE url IS NOT NULL").fetchall()}

    def queue_added(self, url: str):
        """A URL to add (recon/add.py; the dashboard inserts the same row)."""
        self.execute("INSERT INTO added (id, url, added_at, state) VALUES (?, ?, ?, 'queued')",
                     (uuid.uuid4().hex, url, now()))

    def queued_added(self) -> list[tuple[str, str]]:
        return self.execute("SELECT id, url FROM added WHERE state = 'queued' ORDER BY added_at").fetchall()

    def finish_added(self, row_id: str, state: str, message: str, job_id: str | None):
        self.execute("UPDATE added SET state=?, message=?, job_id=? WHERE id=?", (state, message, job_id, row_id))

    def undescribed(self) -> dict[str, str]:
        """job_id -> company for matches saved without a description (recon/backfill.py)."""
        return dict(self.execute("SELECT job_id, company FROM jobs WHERE decision = 'match'"
                                 " AND (description IS NULL OR description = '')").fetchall())

    def fresh_backlog_to_new(self) -> list[str]:
        """Backlog jobs posted within FRESH_DAYS of when Recon first saw them -> New, as the
        first-run rule now does. Returns the moved job IDs."""
        ids = [job_id for job_id, posted, seen in self.execute(
            "SELECT job_id, posted_on, first_seen_at FROM jobs WHERE status = 'backlog' AND posted_on IS NOT NULL")
            if fresh(posted, seen)]
        self.executemany("UPDATE jobs SET status = 'new' WHERE job_id = ?", [(i,) for i in ids])
        return ids

    def unscored(self, limit: int) -> list[dict]:
        """Rule-filter matches with a description and no AI verdict yet: Best bets from their last
        verdict first (a re-judge reaches what you open first), then New, then Backlog by tier
        (Tier 1 first), then anything else; newest first within each."""
        cols = ["job_id", "company", "title", "location", "description"]
        return [dict(zip(cols, r)) for r in self.execute(
            f"SELECT {', '.join(cols)} FROM jobs WHERE decision = 'match' AND ai_scored_at IS NULL AND closed_at IS NULL"
            " AND description IS NOT NULL AND description <> ''"
            " ORDER BY CASE WHEN status IN ('new', 'backlog') AND fit_score >= 70 AND level IN ('entry', 'ii')"
            " THEN 0 ELSE 1 END, CASE status WHEN 'new' THEN 0 WHEN 'backlog' THEN 1 ELSE 2 END,"
            " CASE WHEN status = 'backlog' THEN tier ELSE 0 END, first_seen_at DESC, job_id"
            " LIMIT ?", (limit,)).fetchall()]

    def save_scores(self, results: list[tuple[str, dict, str | None]]):
        """(job_id, AI result, skip reason or None). A veto turns the match into a skip."""
        t = now()
        self.executemany(
            "UPDATE jobs SET fit_score=?, ai_skills=?, ai_level=?, ai_domain=?, ai_why=?, ai_missing=?,"
            " ai_resume=?, ai_seniority=?, ai_sponsorship=?, ai_years=?, ai_max_years=?, ai_skip=?, ai_scored_at=?,"
            " decision=?, reason=COALESCE(?, reason) WHERE job_id=? AND decision='match'",
            [(a["fit_score"], a["skills_match"], a["level_fit"], a["domain_fit"], a["why"],
              ", ".join(a["missing_skills"]), a["resume"], a["seniority"], a["sponsorship"], a["required_years"], a["max_years_allowed"], skip, t, "skip" if skip else "match", skip, job_id)
             for job_id, a, skip in results])
        self.refresh_levels([job_id for job_id, _, _ in results])

    def commit(self):
        self.db.commit()

    def close(self):
        self.db.close()
