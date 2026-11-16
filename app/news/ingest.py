"""Google News RSS ingestion — top stories, top-of-the-hour cycle.

Google News item summaries embed a list of related coverage with publisher
names; those are harvested into `sources` to power the two-source rule.
"""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

import feedparser
import httpx

from app import config, db, events
from app.news import enrich as enrich_mod
from app.news import guardrails, scoring
from app.news.models import RawArticle

_norm_re = re.compile(r"[^a-z0-9 ]+")

LAST_STATS: dict = {}  # most recent cycle stats, for the Ops page

# True while a cycle is running inside this process. On serverless each
# instance has its own copy, so this is a stampede guard for one instance,
# not a global lock — the staleness check below is what stops the common case
# of several visitors each kicking off a cycle seconds apart.
_RUNNING = False


def last_cycle_at() -> str | None:
    """When a cycle last wrote to the database, as an ISO string.

    LAST_STATS lives in memory and dies with the serverless instance, so it
    reads as "never ingested" on every cold start even when the board was
    filled minutes ago. The stories table is the durable record.
    """
    try:
        with db.connect() as con:
            row = con.execute(
                "SELECT MAX(last_updated_at) m FROM stories WHERE active=1"
            ).fetchone()
        return row["m"] if row else None
    except Exception:
        return None


def _age_minutes(iso: str | None) -> float:
    """How long ago, in minutes. A missing or unreadable stamp is "forever",
    so a panel that has never run is always treated as needing a run."""
    if not iso:
        return float("inf")
    try:
        when = datetime.fromisoformat(str(iso))
    except (ValueError, TypeError):
        return float("inf")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() / 60


def warm_on_visit() -> dict:
    """Freshen whatever has gone stale, because somebody just arrived.

    The desk used to be kept current by scheduled jobs, which cost exactly as
    much at three in the morning with nobody watching as they do mid-demo —
    and that is what emptied a month's CPU allowance in twelve days. Nothing
    here runs on a clock. A visitor opening the dashboard is the trigger, so
    an empty room costs nothing at all.

    Each panel carries its own budget rather than sharing one, because they
    cost wildly different amounts: the on-air poll is about three seconds and
    can run most visits, while the rival-TV poll is forty and gets rate-
    limited by YouTube into returning 404 for everything if it is called too
    often — which is exactly what happened on 16 November when it was running
    every fifteen minutes.

    Runs off the request path, so the page never waits for any of it.
    """
    global _RUNNING
    if _RUNNING:
        return {"ok": True, "skipped": "already warming"}
    _RUNNING = True
    did: dict = {}
    try:
        # the board itself: the thing a visitor looks at first
        if _age_minutes(last_cycle_at()) > 20:
            try:
                r = run_ingest_cycle(manual=False)
                did["board"] = {"stories": r.get("stories"), "new": r.get("new_stories")}
            except Exception as exc:
                did["board"] = {"error": str(exc)[:120]}

        from app.news import fastlane, live_monitor, onair

        # breaking lane — also carries tracked-story checks and auto-tracking,
        # so skipping it quietly stops the tracking panel too
        try:
            with db.connect() as con:
                last = con.execute(
                    "SELECT MAX(last_seen) m FROM fast_signals").fetchone()["m"]
            if _age_minutes(last) > 30:
                r = fastlane.run_fast_scan(promote=True)
                did["breaking"] = {"raised": r.get("raised"),
                                   "promoted": r.get("promoted"),
                                   "tracking": r.get("tracking"),
                                   "auto_track": r.get("auto_track")}
        except Exception as exc:
            did["breaking"] = {"error": str(exc)[:120]}

        # what rivals are airing this hour — cheap, so a short budget
        try:
            with db.connect() as con:
                last = con.execute(
                    "SELECT MAX(last_seen) m FROM live_onair").fetchone()["m"]
            if _age_minutes(last) > 30:
                did["onair"] = onair.run_onair_cycle()
        except Exception as exc:
            did["onair"] = {"error": str(exc)[:120]}

        # the expensive, rate-limited one: hours, not minutes
        try:
            with db.connect() as con:
                last = con.execute(
                    "SELECT MAX(fetched_at) m FROM live_coverage").fetchone()["m"]
            if _age_minutes(last) > 180:
                live_monitor.run_live_cycle()
                did["rivals"] = live_monitor.LAST_POLL.get("clips_in_window")
        except Exception as exc:
            did["rivals"] = {"error": str(exc)[:120]}
    finally:
        _RUNNING = False
    return {"ok": True, "warmed": did or "everything was fresh"}


def warm_if_stale(minutes: int = 10) -> dict:
    """Run a cycle only if the board is older than `minutes`.

    Called off the request path (a guest asking for a sign-in code) so the
    time a visitor spends fetching that code from their inbox covers the cold
    cycle instead of being spent staring at an empty board.
    """
    global _RUNNING
    if _RUNNING:
        return {"ok": True, "skipped": "already running"}
    last = last_cycle_at()
    if last:
        try:
            when = datetime.fromisoformat(last)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - when < timedelta(minutes=minutes):
                return {"ok": True, "skipped": "board is fresh", "last_ingest": last}
        except ValueError:
            pass  # unparseable timestamp: treat as stale and refresh
    _RUNNING = True
    try:
        return run_ingest_cycle(manual=False)
    except Exception as exc:          # a pre-warm must never surface as an error
        return {"ok": False, "error": str(exc)}
    finally:
        _RUNNING = False

# Non-news recurring content never belongs on an editorial rundown
_JUNK_TOPIC_RE = re.compile(
    r"lottery|horoscope|panchang|numerolog|astrolog|word of the day|"
    r"wordle|crossword|gold rate|silver rate|petrol.{0,12}price today|quiz",
    re.I,
)

# Bulletin/listing formats: recurring slots, not standalone headlines
_JUNK_BULLETIN_RE = re.compile(
    r"\bnews bulletin\b|\btop headlines\b|\bheadlines of the day\b|"
    r"\bmorning headlines\b|\bevening bulletin\b|\bnews wrap\b|\bnewswrap\b|"
    r"\bas it happened\b|\bin pics\b|\bin pictures\b|\bphotos of the day\b|"
    r"\bpodcast\b|\bepisode \d+\b|\bdaily briefing\b|\blive blog\b|\be-?paper\b",
    re.I,
)

# Live-blog wrapper titles ("World News Today Live Updates on July 7, 2026 : …")
# are rolling desk pages, not stories — the buried item after the colon is
# whatever the desk last touched, so the whole title is junk.
_JUNK_LIVEBLOG_RE = re.compile(
    r"\blive updates?\s+(on|for)?\s*"
    r"(january|february|march|april|may|june|july|august|september|october|"
    r"november|december)\s+\d{1,2}",
    re.I,
)

# Structural junk detection: date/time-stamped titles with little substance
_MONTH_NAMES = {
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
}
_WEEKDAY_NAMES = {
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
}
_DATE_TIME_RE = re.compile(
    r"\b(" + "|".join(_MONTH_NAMES) + r")\b|\b\d{1,2}[:.]\d{2}\b|\b(am|pm)\b|\b20\d{2}\b",
    re.I,
)
_JUNK_STOPWORDS = {
    "the", "and", "for", "with", "from", "news", "live", "updates", "today", "latest",
}
_token_re = re.compile(r"[^a-z0-9 ]")


def _substantive_tokens(title: str) -> list[str]:
    words = _token_re.sub("", title.lower()).split()
    return [
        w for w in words
        if w.isalpha() and len(w) >= 3
        and w not in _JUNK_STOPWORDS
        and w not in _MONTH_NAMES
        and w not in _WEEKDAY_NAMES
        and w not in ("am", "pm")
    ]


def is_junk_title(title: str) -> bool:
    """True when a title is recurring non-news content or a bulletin/listing
    slot (bulletin name, timestamp, brand) rather than an actual headline."""
    if _JUNK_TOPIC_RE.search(title):
        return True
    if _JUNK_BULLETIN_RE.search(title):
        return True
    if _JUNK_LIVEBLOG_RE.search(title):
        return True
    if _DATE_TIME_RE.search(title) and len(_substantive_tokens(title)) < 3:
        return True
    return False


def _dedup_key(title: str) -> str:
    norm = _norm_re.sub("", title.lower())
    tokens = sorted(set(norm.split()))
    return hashlib.sha1(" ".join(tokens).encode()).hexdigest()


# Near-duplicate (same-event) detection. The exact dedup_key above only merges
# identical word-sets, so three differently-worded takes on the same event
# ("Wayanad landslide kills 12", "Death toll rises in Wayanad landslide", …)
# each got their own board row. We collapse them by significant-token overlap.
_DEDUP_STOP = _JUNK_STOPWORDS | _MONTH_NAMES | _WEEKDAY_NAMES | {
    "over", "after", "amid", "into", "from", "with", "says", "said", "dead",
    "kills", "killed", "live", "video", "watch", "big", "top", "new", "how",
    "why", "what", "who", "amid", "case", "man", "day", "set", "get", "may",
    "will", "can", "not", "out", "now", "his", "her", "was", "are", "has",
    "amid", "as", "on", "in", "of", "to", "the", "and", "for",
}


def _sig_tokens(title: str) -> set[str]:
    """Distinctive tokens for same-event matching (place/entity words survive,
    filler drops)."""
    return {
        w for w in _token_re.sub("", (title or "").lower()).split()
        if w.isalpha() and len(w) >= 4 and w not in _DEDUP_STOP
    }


# Generic words that recur across *unrelated* stories, so two titles sharing
# only these (e.g. "Supreme Court" in a Yoon story and an Ayodhya story) are NOT
# the same event. Place names and proper nouns are deliberately absent — those
# are the distinctive tokens that actually identify a story.
_COMMON_EVENT_WORDS = {
    # institutions / roles
    "supreme", "court", "high", "minister", "president", "prime", "government",
    "govt", "police", "chief", "party", "leader", "official", "officials",
    "cabinet", "parliament", "assembly", "ministry", "department", "committee",
    "commission", "council", "board", "bench", "judge", "cops", "forces",
    "army", "troops", "centre", "state", "union", "opposition",
    # process / event nouns
    "report", "reports", "reported", "case", "probe", "alert", "meeting",
    "statement", "protest", "rally", "verdict", "ruling", "order", "notice",
    "hearing", "session", "plan", "scheme", "project", "deal", "talks", "visit",
    "event", "issue", "issues", "matter", "move", "moves", "poll", "polls",
    "vote", "result", "results", "update", "meet", "calls", "seeks", "files",
    "holds", "slams", "warns", "urges", "demands", "claims",
    # generic descriptors / scale
    "heavy", "massive", "major", "huge", "latest", "several", "feared",
    "trapped", "workers", "people", "death", "dies", "serious", "amid",
    "after", "rain", "rains", "flood", "floods", "weather", "tunnel",
}


def _same_event(a: set[str], b: set[str]) -> bool:
    """True when two titles are the same story: they share >=2 significant
    tokens AND at least one shared token is distinctive (a place/name/specific
    noun, not a generic institution or descriptor). This merges long,
    differently-worded takes on one event (they still share the place + subject)
    without collapsing unrelated stories that merely share "supreme court" etc."""
    if len(a) < 2 or len(b) < 2:
        return False
    shared = a & b
    if len(shared) < 2:
        return False
    return any(w not in _COMMON_EVENT_WORDS for w in shared)


# Words that cannot identify a storyline on their own, for the places that ask
# "are these the same story?" with only one shared word to go on: the desk
# watchlist (news/tracker.py) and N-Pro's context switch (npro/engine.py).
# A state name matches half the board on any given day — "Karnataka milk price
# hike" and "Karnataka bus fare hike" share only Karnataka and are two stories.
BROAD_TERMS = _COMMON_EVENT_WORDS | set("""
india indian bharat karnataka bengaluru bangalore delhi mumbai chennai
hyderabad kolkata pune ahmedabad lucknow jaipur patna bhopal kerala tamil nadu
telangana andhra pradesh maharashtra gujarat punjab haryana bihar bengal assam
odisha rajasthan madhya uttar jharkhand chhattisgarh goa manipur kashmir
congress bjp jds dmk aiadmk tmc aap shiv sena ncp rjd
today latest news story stories update updates video audio row issue matter
people man woman men women year years month months day days
""".split())


def _collapse_duplicates(con) -> int:
    """Merge same-event stories already on the board into one row: keep the
    highest-scored take, fold the others' sources into it (so the survivor shows
    the corroboration that makes a big story look big), and retire the rest."""
    rows = db.rows_to_dicts(con.execute(
        "SELECT id, title, sources FROM stories WHERE active=1 "
        "ORDER BY score DESC, id ASC").fetchall())
    kept: list[dict] = []
    removed = 0
    for r in rows:
        toks = _sig_tokens(r["title"])
        survivor = next((k for k in kept
                         if len(toks) >= 2 and _same_event(toks, k["tokens"])), None)
        if survivor is None:
            kept.append({"id": r["id"], "tokens": toks,
                         "sources": set(r["sources"] or []), "grew": False})
        else:
            before = len(survivor["sources"])
            survivor["sources"] |= set(r["sources"] or [])
            survivor["grew"] = survivor["grew"] or len(survivor["sources"]) > before
            con.execute("UPDATE stories SET active=0 WHERE id=?", (r["id"],))
            removed += 1
    for k in kept:
        if k["grew"]:
            con.execute("UPDATE stories SET sources=? WHERE id=?",
                        (json.dumps(sorted(k["sources"])), k["id"]))
    return removed


# India-first editorial priority. This board serves an Indian TV desk, so a
# fresh story an Indian outlet is carrying should outrank a foreign wire item of
# similar base weight. Brand substrings match both the curated 50-source names
# and the canonical publisher names Google News returns in the discovery lane.
INDIA_SOURCE_BONUS = 12
_INDIAN_BRANDS = {
    "ndtv", "hindustan times", "indian express", "times of india", "news18",
    "india today", "ani", "press trust", "pti", "dainik bhaskar",
    "business standard", "economic times", "livemint", "mint", "financial express",
    "cnbc tv18", "cnbc-tv18", "bq prime", "ndtv profit", "news minute", "the wire",
    "scroll", "quint", "firstpost", "deccan herald", "new indian express",
    "mathrubhumi", "onmanorama", "deccan chronicle", "the hindu", "tribune",
    "anandabazar", "outlook", "the week", "medianama", "cricbuzz", "moneycontrol",
    "the ken", "entrackr", "swarajya", "live law", "livelaw", "zee news",
    "aaj tak", "abp", "wion", "republic", "opindia", "the print", "theprint",
    "free press journal", "asian news international",
}


def _indian_source_hit(publishers: set[str]) -> str | None:
    """Return the first Indian outlet found among a story's publishers, or None."""
    for p in publishers:
        pl = (p or "").lower()
        for brand in _INDIAN_BRANDS:
            if brand in pl:
                return p
    return None


def _india_priority_entry(story) -> dict | None:
    """Score entry that lifts stories an Indian outlet is carrying (or that
    were fetched from an Indian-country source), so they lead the rundown."""
    pubs = {story.raw.publisher, *story.sources, *(story.raw.corroborators or [])}
    hit = _indian_source_hit({p for p in pubs if p})
    if not hit and getattr(story.raw, "source_country", "INTL") != "IN":
        return None
    label = hit or story.raw.publisher or "Indian source"
    return {
        "variable": "india_priority",
        "max_points": INDIA_SOURCE_BONUS,
        "points": INDIA_SOURCE_BONUS,
        "evidence": [f"Carried by Indian outlet ({label}) — Indian-audience priority"],
    }


def _related_publishers(summary_html: str) -> list[str]:
    """Publisher names from the 'related coverage' font tags in GN summaries."""
    return re.findall(r'<font color="#6f6f6f">([^<]+)</font>', summary_html or "")


def fetch_top_articles(limit: int) -> list[RawArticle]:
    resp = httpx.get(
        config.NEWS_RSS_URL,
        timeout=20,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (NewsroomDashboard/1.0)"},
    )
    resp.raise_for_status()
    feed = feedparser.parse(resp.content)

    articles = []
    for entry in feed.entries[:limit]:
        title = entry.get("title", "").strip()
        # GN titles are formatted "Headline - Publisher"
        publisher = ""
        if " - " in title:
            title, publisher = title.rsplit(" - ", 1)
        if not publisher:
            publisher = (entry.get("source") or {}).get("title", "")

        published = entry.get("published_parsed")
        if published:
            published_iso = datetime(*published[:6], tzinfo=timezone.utc).isoformat()
        else:
            published_iso = datetime.now(timezone.utc).isoformat()

        articles.append(RawArticle(
            title=title,
            url=entry.get("link", ""),
            publisher=publisher.strip(),
            published_at=published_iso,
            summary=entry.get("summary", ""),
        ))
    return articles


def _persist_story(con, story, score, confidence, verdict, now_iso) -> tuple[int, bool]:
    """Insert or refresh a story. Returns (story_id, is_new)."""
    key = _dedup_key(story.raw.title)
    flags = {k: v for k, v in story.flags.items() if not k.startswith("_")}
    media = {k: v for k, v in story.media.items() if not k.startswith("_")}
    sources = sorted(set(story.sources))
    trend_base = next((b["points"] for b in score["breakdown"]
                       if b["variable"] == "trend"), 0)
    discovered_via = story.raw.discovered_via or None

    existing = con.execute(
        "SELECT id, sources, base_score, stale_cycles FROM stories WHERE dedup_key = ?",
        (key,),
    ).fetchone()

    # No exact-title match: check whether this is another take on a story
    # already on the board (same event, different wording) and merge into it.
    if not existing:
        new_tokens = _sig_tokens(story.raw.title)
        if len(new_tokens) >= 2:
            for row in con.execute(
                    "SELECT id, title, sources, base_score, stale_cycles "
                    "FROM stories WHERE active=1").fetchall():
                if _same_event(new_tokens, _sig_tokens(row["title"])):
                    existing = row
                    break

    if existing:
        prev_sources = set(json.loads(existing["sources"]))
        merged = sorted(prev_sources | set(sources))
        developed = set(merged) != prev_sources or score["total"] > existing["base_score"]
        stale_cycles = 0 if developed else existing["stale_cycles"] + 1
        decay = guardrails.decay_for_stale_cycles(stale_cycles)
        _clamp = "GREATEST" if db.IS_PG else "MAX"
        con.execute(
            f"""UPDATE stories SET last_updated_at=?, sources=?, base_score=?,
               decay=?, score={_clamp}(0, ? + trend_boost - ?), confidence=?, status=?,
               needs_review=?, stale_cycles=?, trend_base=?,
               discovered_via=COALESCE(?, discovered_via), active=1 WHERE id=?""",
            (now_iso, json.dumps(merged), score["total"], decay,
             score["total"], decay, confidence, verdict["status"],
             int(verdict["needs_review"]), stale_cycles, trend_base,
             discovered_via, existing["id"]),
        )
        story_id = existing["id"]
        is_new = False
    else:
        cur = con.execute(
            """INSERT INTO stories (dedup_key, title, url, publisher, published_at,
               first_seen_at, last_updated_at, location, category, flags, media,
               sources, base_score, score, confidence, status, needs_review,
               trend_base, discovered_via)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (key, story.raw.title, story.raw.url, story.raw.publisher,
             story.raw.published_at, now_iso, now_iso, story.location,
             story.category, json.dumps(flags), json.dumps(media),
             json.dumps(sources), score["total"], score["total"], confidence,
             verdict["status"], int(verdict["needs_review"]),
             trend_base, discovered_via),
        )
        story_id = cur.lastrowid
        is_new = True

    for b in score["breakdown"]:
        # keep any broker-applied trend evidence on refresh
        if not is_new and b["variable"] == "trend":
            continue
        con.execute(
            """INSERT INTO score_breakdowns (story_id, variable, max_points, points, evidence)
               VALUES (?,?,?,?,?)
               ON CONFLICT(story_id, variable) DO UPDATE SET
               max_points=excluded.max_points, points=excluded.points,
               evidence=excluded.evidence""",
            (story_id, b["variable"], b["max_points"], b["points"],
             json.dumps(b["evidence"])),
        )
    return story_id, is_new


def run_ingest_cycle(manual: bool = False) -> dict:
    """One full ingest -> enrich -> score -> guardrail -> persist cycle.

    Two discovery lanes, clustered together:
    1. Keyword lane (primary freshness signal): hot terms from the monitored X
       accounts + live trending searches, each run through a past-hour Google
       News search — the automated version of the editor's manual workflow.
    2. The curated 50-source ingestion matrix for corroboration and coverage.

    Anything older than FRESHNESS_HOURS is dropped before ranking so stale
    evergreen items can't occupy the rundown.
    """
    from app.news import discovery as discovery_mod
    from app.news import sources as sources_mod

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    events.publish("system_status", {"state": "ingesting", "at": now_iso})

    feed_stats = {}
    try:
        discovered, disco_stats = discovery_mod.fetch_discovery_articles()
        feed_stats.update(disco_stats)
        if sources_mod.load_sources():
            matrix_articles, matrix_stats = sources_mod.fetch_matrix_articles()
            feed_stats.update(matrix_stats)
        else:
            matrix_articles = fetch_top_articles(config.STORIES_PER_CYCLE)
        # discovery hits first so they lead their clusters and keep the keyword
        candidates = sources_mod._cluster(discovered + matrix_articles)
    except Exception as exc:
        events.publish("system_status", {"state": "ingest_error", "error": str(exc)})
        return {"ok": False, "error": str(exc), "stories": 0, "max_score": 0}

    # Freshness gate: the whole point of the keyword lane is *latest* stories
    cutoff = (now - timedelta(hours=config.FRESHNESS_HOURS)).isoformat()
    fresh = [a for a in candidates if a.published_at >= cutoff]
    feed_stats["dropped_stale"] = len(candidates) - len(fresh)

    # Non-news recurring content never belongs on an editorial rundown
    candidates = [a for a in fresh if not is_junk_title(a.title)]
    feed_stats["dropped_junk"] = len(fresh) - len(candidates)

    # Score every clustered candidate, keep the strongest for the rundown.
    # India Audience Fit is layered on top of the base framework: stories
    # rivals are airing rise, foreign filler with no India angle sinks.
    from app.news import audience
    scored = []
    for raw in candidates:
        story = enrich_mod.enrich(raw)
        story.sources = sorted(
            set(story.sources) | set(raw.corroborators)
            | set(_related_publishers(raw.summary))
        )
        score = scoring.score_story(story)
        try:
            entry = audience.audience_entry(raw.title, raw.summary)
            score["breakdown"].append(entry)
            score["total"] = min(100, score["total"] + entry["points"])
        except Exception:
            pass  # audience layer must never block the cycle
        try:
            ind = _india_priority_entry(story)
            if ind:
                score["breakdown"].append(ind)
                score["total"] = min(100, score["total"] + ind["points"])
        except Exception:
            pass  # India-priority layer must never block the cycle
        scored.append((score, story))
    scored.sort(key=lambda pair: pair[0]["total"], reverse=True)
    articles = scored[: config.STORIES_PER_CYCLE]

    max_score = 0
    new_count = 0
    seen_ids = []
    flashes = []
    with db.connect() as con:
        for score, story in articles:
            confidence = scoring.compute_confidence(story, score)
            verdict = guardrails.apply_guardrails(story, score, confidence)
            story_id, is_new = _persist_story(con, story, score, confidence, verdict, now_iso)
            seen_ids.append(story_id)
            new_count += int(is_new)
            max_score = max(max_score, score["total"])
            if is_new and verdict["status"] == "breaking":
                flashes.append({"kind": "breaking", "story_id": story_id,
                                "title": story.raw.title})

        # retire anything published too long ago — an old story that keeps
        # re-clustering must not occupy the "latest" board indefinitely
        retire_cutoff = (now - timedelta(hours=config.RETIRE_HOURS)).isoformat()
        retired = con.execute(
            "UPDATE stories SET active=0 WHERE active=1 AND published_at < ?",
            (retire_cutoff,),
        ).rowcount
        feed_stats["retired"] = retired
        # sweep previously-ingested junk off the board too
        for row in con.execute("SELECT id, title FROM stories WHERE active=1"):
            if is_junk_title(row["title"]):
                con.execute("UPDATE stories SET active=0 WHERE id=?", (row["id"],))

        # collapse same-event duplicates already on the board into one row
        feed_stats["deduped"] = _collapse_duplicates(con)

        # stories not in this cycle age one stale cycle (repetitive decay) —
        # at most once per hour regardless of refresh cadence, capped total
        if seen_ids:
            placeholders = ",".join("?" * len(seen_ids))
            age_cutoff = (now - timedelta(minutes=55)).isoformat()
            # scalar clamps: SQLite MIN/MAX vs Postgres LEAST/GREATEST
            _lo = "LEAST" if db.IS_PG else "MIN"
            _hi = "GREATEST" if db.IS_PG else "MAX"
            con.execute(
                f"""UPDATE stories SET stale_cycles = stale_cycles + 1,
                    last_aged_at = ?,
                    decay = {_lo}(?, (stale_cycles + 1) * ?),
                    score = {_hi}(0, base_score + trend_boost
                                - {_lo}(?, (stale_cycles + 1) * ?))
                    WHERE active = 1 AND id NOT IN ({placeholders})
                    AND (last_aged_at IS NULL OR last_aged_at < ?)""",
                [now_iso, config.REPETITIVE_DECAY_CAP, config.REPETITIVE_DECAY_PER_HOUR,
                 config.REPETITIVE_DECAY_CAP, config.REPETITIVE_DECAY_PER_HOUR,
                 *seen_ids, age_cutoff],
            )

    publish_rundown()
    for flash in flashes:
        events.publish("flash", flash)
    result = {"ok": True, "last_ingest": now_iso, "stories": len(articles),
              "new_stories": new_count, "max_score": max_score, **feed_stats}
    LAST_STATS.clear()
    LAST_STATS.update(result)
    events.publish("system_status", {"state": "idle", "manual": manual, **result})
    return result


# ── event phase: is this HAPPENING now, or a fresh article on an older story? ──
# Publish time alone can't tell the two apart: an explainer filed 10 minutes ago
# about yesterday's verdict is "new" by timestamp but not a breaking development.
_FOLLOWUP_RE = re.compile(
    r"\bexplained\b|\bexplainer\b|\bwhat we know\b|\btimeline\b|\banalysis\b|"
    r"\bopinion\b|\beditorial\b|\bfact[- ]check\b|\brecap\b|\blook back\b|"
    r"\bkey takeaways\b|\ball you need to know\b|\bhere'?s (what|why|how)\b|"
    r"\b(a|one|two|three|four|five|\d+) (days?|weeks?|months?|years?) "
    r"(after|later|since|on|ago)\b|\bdays after\b|\byesterday\b|"
    r"\blast (week|month|year|night)\b|\banniversary\b|\bthrowback\b",
    re.I,
)
EVENT_LOOKBACK_HOURS = 96      # how far back we look for the story's first report
EVENT_ORIGIN_MIN_AGE_MIN = 120  # an earlier report this old makes it a running story


def _same_running_story(a: set[str], b: set[str]) -> bool:
    """Stricter than _same_event: used to tie a fresh article to an OLDER report,
    where a false match would wrongly demote a genuinely new story. Two shared
    names are not enough (a politician makes news daily) — the titles must share
    three significant tokens, two of them distinctive, or mostly overlap."""
    shared = a & b
    if len(shared) < 2:
        return False
    distinctive = [w for w in shared if w not in _COMMON_EVENT_WORDS]
    if len(shared) >= 3 and len(distinctive) >= 2:
        return True
    return len(distinctive) >= 2 and len(shared) / max(1, min(len(a), len(b))) >= 0.6


def _annotate_event_phase(con, rundown: list[dict]) -> None:
    """Tag each board story with ``event_phase``:
      breaking_now — the event itself surfaced in the last hour and is confirmed
                     (breaking marker, 2+ outlets, or a rival channel airing it)
      just_in      — first report in the last hour, single source so far
      followup     — a newly published article on a story that broke earlier
    plus ``event_started_at`` (first report we hold) and a one-line reason."""
    if not rundown:
        return
    now = datetime.now(timezone.utc)
    lookback = (now - timedelta(hours=EVENT_LOOKBACK_HOURS)).isoformat()
    older_than = (now - timedelta(minutes=EVENT_ORIGIN_MIN_AGE_MIN)).isoformat()
    history = [
        (r["published_at"], _sig_tokens(r["title"]))
        for r in con.execute(
            "SELECT title, published_at FROM stories "
            "WHERE published_at >= ? AND published_at < ? "
            "ORDER BY published_at ASC LIMIT 2500", (lookback, older_than)).fetchall()
    ]
    for s in rundown:
        toks = _sig_tokens(s.get("title") or "")
        origin = next((pub for pub, htoks in history
                       if len(toks) >= 2 and _same_running_story(toks, htoks)), None)
        marker = _FOLLOWUP_RE.search(s.get("title") or "")
        if origin or marker:
            s["event_phase"] = "followup"
            s["event_started_at"] = origin
            s["event_note"] = ("New article on a story first reported earlier"
                               if origin else
                               f"Follow-up / explainer format (“{marker.group(0)}”)")
            continue
        s["event_started_at"] = s.get("published_at")
        confirmed = (s.get("status") == "breaking"
                     or len(s.get("sources") or []) >= 2
                     or bool(s.get("rival_coverage")))
        s["event_phase"] = "breaking_now" if confirmed else "just_in"
        s["event_note"] = ("First reported within the hour and corroborated"
                           if confirmed else
                           "First reported within the hour — single source so far")


def get_rundown(limit: int = 12) -> list[dict]:
    # Strict last-hour board: never surface a story published more than
    # BOARD_WINDOW_HOURS ago, regardless of when it was ingested or retired.
    cutoff = (datetime.now(timezone.utc)
              - timedelta(hours=config.BOARD_WINDOW_HOURS)).isoformat()
    with db.connect() as con:
        rows = con.execute(
            "SELECT * FROM stories WHERE active=1 AND published_at >= ? "
            "ORDER BY score DESC, last_updated_at DESC LIMIT ?",
            (cutoff, limit),
        ).fetchall()
        rundown = db.rows_to_dicts(rows)
        for story in rundown:
            br = con.execute(
                "SELECT variable, max_points, points, evidence FROM score_breakdowns WHERE story_id=?",
                (story["id"],),
            ).fetchall()
            story["breakdown"] = db.rows_to_dicts(br)
        try:
            _annotate_event_phase(con, rundown)
        except Exception:
            pass  # phase tags are advisory — never block the board
    return rundown


def publish_rundown() -> None:
    events.publish("rundown", get_rundown())
