"""Stories that keep running open their own track.

Which stories are worth following is a judgement an editor makes by noticing
that something keeps coming back, and a desk is busiest exactly when nobody
is noticing. The breaking lane already carries the evidence: how many outlets
carried a headline, the running peak of its urgency, and — because a signal
still being filed gets its last_seen stamped again — how long it has run.

The test is "sustained AND corroborated", never "loud once". On 6 November
the lane raised 483 signals in twelve hours; 383 were re-seen on a later scan
and only 93 were carried by five outlets or more. Urgency alone would have
opened a track on every fire in Delhi, so most of what follows is about what
must NOT be tracked.
"""

import pathlib
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

NOW = datetime.now(timezone.utc)


class _Lane:
    """A scratch database with a breaking lane and no network."""

    def __enter__(self):
        from app import config, db
        from app.news import tracker
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="echo-autotrack-"))
        self._db = config.DB_PATH
        config.DB_PATH = db.config.DB_PATH = self.dir / "t.db"
        db.init_db()
        # a track that opens must not go to the network for its backfill
        self._check = tracker.check_one
        tracker.check_one = lambda *a, **k: {"ok": True, "new": 0, "total": 0}
        self.db, self.tracker, self.config = db, tracker, config
        self._cfg = {k: getattr(config, k) for k in (
            "AUTO_TRACK_ENABLED", "AUTO_TRACK_URGENCY", "AUTO_TRACK_OUTLETS",
            "AUTO_TRACK_MIN_MINUTES", "AUTO_TRACK_MAX_PER_DAY", "AUTO_TRACK_PER_SCAN")}
        return self

    def signal(self, key, title, urgency=90, outlets=6,
               started_min_ago=120, still_running=True):
        first = NOW - timedelta(minutes=started_min_ago)
        last = (NOW - timedelta(minutes=5)) if still_running else first
        with self.db.connect() as con:
            con.execute(
                "INSERT INTO fast_signals (signal_key, title, url, publisher, "
                "published_at, outlets, urgency, reasons, first_seen, last_seen) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (key, title, "http://x", "Test", first.isoformat(), outlets,
                 urgency, "[]", first.isoformat(), last.isoformat()))

    def tracks(self):
        with self.db.connect() as con:
            return [dict(r) for r in con.execute(
                "SELECT label, auto FROM tracked_stories WHERE active=1").fetchall()]

    def __exit__(self, *exc):
        from app import config
        for k, v in self._cfg.items():
            setattr(config, k, v)
        config.DB_PATH = self.db.config.DB_PATH = self._db
        self.tracker.check_one = self._check
        shutil.rmtree(self.dir, ignore_errors=True)
        return False


def test_a_story_that_keeps_running_opens_its_own_track():
    with _Lane() as lane:
        lane.signal("a", "Seven killed as building collapses in Delhi")
        out = lane.tracker.auto_track_from_signals()
        assert out["opened"] == 1, out
        assert [t["label"] for t in lane.tracks()] == \
            ["Seven killed as building collapses in Delhi"]
        assert lane.tracks()[0]["auto"] == 1, "an auto track must be marked as one"


def test_loud_once_is_not_a_running_story():
    """The commonest false positive: one outlet shouting, never picked up."""
    with _Lane() as lane:
        lane.signal("a", "Fire breaks out at shop in Delhi", outlets=2,
                    still_running=False)
        assert lane.tracker.auto_track_from_signals()["opened"] == 0
        assert lane.tracks() == []


def test_breadth_counts_when_we_have_not_watched_long_enough():
    """"Still being filed an hour on" needs two sightings an hour apart, and
    since the schedule went away nothing looks that often: on 27 November
    every signal showed a run of 0-18 minutes — the gap between visits —
    while carrying six and eight outlets. A story on that many outlets is
    running whether or not we were there to watch it."""
    with _Lane() as lane:
        lane.signal("wide", "Iran denies role in Kuwait drone attack",
                    urgency=87, outlets=6, started_min_ago=12, still_running=True)
        out = lane.tracker.auto_track_from_signals()
        assert out["opened"] == 1, out
        assert lane.tracks()[0]["label"].startswith("Iran denies")


def test_breadth_alone_is_not_enough_without_urgency():
    with _Lane() as lane:
        lane.signal("w", "Routine advisory carried by everyone", urgency=50,
                    outlets=9, started_min_ago=12)
        assert lane.tracker.auto_track_from_signals()["opened"] == 0


def test_a_narrow_story_still_has_to_prove_it_kept_running():
    """Below the breadth bar, the original sustained test still applies."""
    with _Lane() as lane:
        lane.signal("n", "Something only four outlets took", urgency=90,
                    outlets=4, started_min_ago=12, still_running=True)
        assert lane.tracker.auto_track_from_signals()["opened"] == 0, \
            "a narrow, barely-observed story was tracked on breadth it lacks"
    with _Lane() as lane:
        lane.signal("n", "Something only four outlets took", urgency=90,
                    outlets=4, started_min_ago=120, still_running=True)
        assert lane.tracker.auto_track_from_signals()["opened"] == 1


def test_a_story_too_young_to_judge_is_left_alone():
    """Narrow and brand new: nothing yet says it will run. (Broad and brand
    new is a different case — see the breadth test below, where six outlets
    inside ten minutes is itself the evidence.)"""
    with _Lane() as lane:
        lane.signal("a", "Blast reported near market", outlets=3, started_min_ago=10)
        assert lane.tracker.auto_track_from_signals()["opened"] == 0


def test_one_outlet_is_not_corroboration():
    with _Lane() as lane:
        lane.signal("a", "Minister resigns, says one outlet", outlets=1)
        assert lane.tracker.auto_track_from_signals()["opened"] == 0


def test_a_quiet_signal_is_not_tracked_however_long_it_runs():
    with _Lane() as lane:
        lane.signal("a", "Routine traffic advisory issued", urgency=50,
                    started_min_ago=600)
        assert lane.tracker.auto_track_from_signals()["opened"] == 0


def test_the_same_event_worded_differently_opens_one_track_not_two():
    """Six outlets word one event six ways. Each wording is its own signal,
    and without an event test each would open its own track."""
    with _Lane() as lane:
        lane.signal("a", "Bengaluru cab driver kills seven of wife's family")
        lane.signal("b", "Cab driver in Bengaluru kills wife and six relatives")
        lane.config.AUTO_TRACK_PER_SCAN = 5
        out = lane.tracker.auto_track_from_signals()
        assert out["opened"] == 1, f"opened {out['opened']} tracks for one story"
        assert out["skipped"]["duplicate"] == 1
        # and the loser is settled, so it is never weighed again
        with lane.db.connect() as con:
            done = con.execute("SELECT auto_tracked FROM fast_signals "
                               "WHERE signal_key='b'").fetchone()[0]
        assert done == 1


DISTINCT_EVENTS = [
    "Seven killed as building collapses in Shahdara",
    "Cyclone Murasu makes landfall near Machilipatnam",
    "Supreme Court stays Karnataka mining lease auction",
    "Train derails near Kharagpur, twelve injured",
    "Finance minister resigns over audit findings",
    "Blast at fireworks unit in Sivakasi kills four",
    "Ferry runs aground off Kochi harbour, crew rescued",
    "Assembly passes bill on land acquisition in Jaipur",
    "Bridge girder falls on highway near Nagpur",
]


def test_the_per_scan_limit_holds():
    """Each new track backfills with a search, so a burst cannot open ten."""
    with _Lane() as lane:
        for i, title in enumerate(DISTINCT_EVENTS[:5]):
            lane.signal(f"s{i}", title)
        lane.config.AUTO_TRACK_PER_SCAN = 2
        assert lane.tracker.auto_track_from_signals()["opened"] == 2


def test_the_daily_cap_holds_across_scans():
    with _Lane() as lane:
        lane.config.AUTO_TRACK_PER_SCAN = 10
        lane.config.AUTO_TRACK_MAX_PER_DAY = 3
        for i, title in enumerate(DISTINCT_EVENTS):
            lane.signal(f"s{i}", title)
        first = lane.tracker.auto_track_from_signals()
        assert first["opened"] == 3, first
        again = lane.tracker.auto_track_from_signals()
        assert again["opened"] == 0, "the daily cap did not survive a second scan"
        assert len(lane.tracks()) == 3


def test_a_digest_is_never_tracked():
    """A digest is many stories under one headline. It runs all morning and
    looks sustained to every other test here, while being the one thing a
    standing search cannot follow — there is no single story under it."""
    with _Lane() as lane:
        for i, title in enumerate([
                "HT Morning Brief Nov 3: Indian tourist killed in Nepal",
                "Asian Markets Today: Nikkei enters bear market, Kospi slides",
                "Gold 10 gm or Silver 1 kg? What to buy on Dhanteras 2026",
                "Top stories of the day: everything that happened",
        ]):
            lane.signal(f"d{i}", title)
        lane.config.AUTO_TRACK_PER_SCAN = 5
        assert lane.tracker.auto_track_from_signals()["opened"] == 0
        assert lane.tracks() == []


def test_a_headline_running_all_day_is_evergreen_not_breaking():
    """Twenty hours of filing is syndication, not development."""
    with _Lane() as lane:
        lane.signal("a", "Election Commission defends Form 6 use for deletions",
                    started_min_ago=1300)
        assert lane.tracker.auto_track_from_signals()["opened"] == 0


def test_a_real_running_story_survives_both_bounds():
    """The guard against evergreen must not cut a big story that genuinely
    runs for hours — the Delhi collapse ran 145 minutes across 13 outlets."""
    with _Lane() as lane:
        lane.signal("a", "24 hours after Delhi building collapse, several still feared trapped",
                    urgency=99, outlets=13, started_min_ago=150)
        assert lane.tracker.auto_track_from_signals()["opened"] == 1


def _age_track(lane, tid, *, opened_h, last_dev_h=None, updates=0):
    """Backdate a track so it looks like it has been sitting there."""
    now = datetime.now(timezone.utc)
    opened = (now - timedelta(hours=opened_h)).isoformat()
    last = None if last_dev_h is None else (now - timedelta(hours=last_dev_h)).isoformat()
    with lane.db.connect() as con:
        con.execute("UPDATE tracked_stories SET created_at=?, last_update_at=?, "
                    "updates_count=? WHERE id=?", (opened, last, updates, tid))


def test_a_track_that_stopped_developing_is_closed():
    """Opening was automatic and closing was not, so twelve slots filled with
    one week in November and nothing current could get in behind them."""
    with _Lane() as lane:
        lane.tracker.start(label="Gold on Dhanteras: what to buy", created_by="auto")
        _age_track(lane, 1, opened_h=500, last_dev_h=150, updates=76)
        out = lane.tracker.retire_stale(hours=24)
        assert out["retired"] == 1, out
        assert lane.tracks() == [], "the quiet track is still holding a slot"


def test_a_track_still_developing_is_left_alone():
    with _Lane() as lane:
        lane.tracker.start(label="Delhi building collapse", created_by="auto")
        _age_track(lane, 1, opened_h=500, last_dev_h=2, updates=502)
        assert lane.tracker.retire_stale(hours=24)["retired"] == 0
        assert len(lane.tracks()) == 1, "a live story was retired"


def test_a_track_that_never_found_anything_is_judged_on_when_it_opened():
    """last_update_at is null when a standing search has never hit. Without
    the fallback to created_at such a track outlives everything."""
    with _Lane() as lane:
        lane.tracker.start(label="Something that never developed", created_by="auto")
        _age_track(lane, 1, opened_h=72, last_dev_h=None, updates=0)
        assert lane.tracker.retire_stale(hours=24)["retired"] == 1

    with _Lane() as lane:
        lane.tracker.start(label="Opened minutes ago, nothing yet", created_by="auto")
        _age_track(lane, 1, opened_h=1, last_dev_h=None, updates=0)
        assert lane.tracker.retire_stale(hours=24)["retired"] == 0, \
            "a track opened an hour ago was closed before it had a chance"


def test_retiring_frees_the_slot_for_a_current_story():
    """The point of the whole thing: a full panel of dead tracks must not
    block a story that is running right now."""
    with _Lane() as lane:
        for i in range(lane.tracker.MAX_ACTIVE_TRACKS):
            lane.tracker.start(label=f"Stale story number {i} from weeks ago",
                               created_by="auto")
            _age_track(lane, i + 1, opened_h=500, last_dev_h=200, updates=5)
        lane.signal("live", "Seven killed as building collapses in Shahdara")
        # full panel: nothing can be opened
        assert lane.tracker.auto_track_from_signals()["opened"] == 0
        lane.tracker.retire_stale(hours=24)
        assert lane.tracker.auto_track_from_signals()["opened"] == 1
        labels = [t["label"] for t in lane.tracks()]
        assert labels == ["Seven killed as building collapses in Shahdara"]


def test_the_ceiling_is_held_and_the_quietest_go_first():
    """Each open track is a search every warm, so the ceiling is a running
    cost. Lowering it must take effect on the next pass rather than waiting
    for every surplus track to fall quiet on its own."""
    with _Lane() as lane:
        cap = lane.tracker.MAX_ACTIVE_TRACKS
        # start() refuses past the ceiling, so the surplus is written
        # straight in — which is the real case: a cap lowered underneath
        # tracks that were opened when it was higher.
        now = datetime.now(timezone.utc)
        with lane.db.connect() as con:
            for i, title in enumerate(DISTINCT_EVENTS[:cap + 2]):
                con.execute(
                    "INSERT INTO tracked_stories (label, query, created_at, "
                    "created_by, last_update_at, updates_count, auto) "
                    "VALUES (?,?,?,?,?,?,1)",
                    (title, "q", (now - timedelta(hours=5)).isoformat(), "auto",
                     # the later ones were heard from more recently
                     (now - timedelta(hours=cap + 2 - i)).isoformat(), 3))
        assert len(lane.tracks()) == cap + 2

        lane.tracker.retire_stale(hours=24)
        left = lane.tracks()
        assert len(left) == cap, f"ceiling not held: {len(left)} open"
        # the two quietest are the ones that went
        survivors = {t["label"] for t in left}
        assert DISTINCT_EVENTS[0] not in survivors
        assert DISTINCT_EVENTS[1] not in survivors
        assert DISTINCT_EVENTS[cap + 1] in survivors, "the freshest was retired"


def test_an_editor_track_is_not_crowded_out_by_the_rule():
    """Ranking the whole panel on recency evicted a story an editor had
    chosen and that was still developing, to make room for one the rule had
    opened minutes before. Going quiet still retires it; being outpaced by a
    robot does not."""
    with _Lane() as lane:
        cap = lane.tracker.MAX_ACTIVE_TRACKS
        now = datetime.now(timezone.utc)
        with lane.db.connect() as con:
            # the editor's pick: older last-development than every auto one
            con.execute(
                "INSERT INTO tracked_stories (label, query, created_at, "
                "created_by, last_update_at, updates_count, auto) "
                "VALUES (?,?,?,?,?,?,0)",
                ("Editor's own running story", "q",
                 (now - timedelta(days=20)).isoformat(), "editor",
                 (now - timedelta(hours=3)).isoformat(), 109))
            for i, title in enumerate(DISTINCT_EVENTS[:cap]):
                con.execute(
                    "INSERT INTO tracked_stories (label, query, created_at, "
                    "created_by, last_update_at, updates_count, auto) "
                    "VALUES (?,?,?,?,?,?,1)",
                    (title, "q", now.isoformat(), "auto",
                     (now - timedelta(minutes=5 + i)).isoformat(), 4))

        lane.tracker.retire_stale(hours=24)
        survivors = {t["label"] for t in lane.tracks()}
        assert len(survivors) == cap
        assert "Editor's own running story" in survivors, \
            "the rule evicted a story the editor chose"


def test_an_editor_track_that_goes_quiet_still_retires():
    with _Lane() as lane:
        lane.tracker.start(label="Editor pick that went nowhere",
                           created_by="editor")
        _age_track(lane, 1, opened_h=100, last_dev_h=40, updates=2)
        assert lane.tracker.retire_stale(hours=24)["retired"] == 1


def test_the_kill_switch_stops_it_dead():
    with _Lane() as lane:
        lane.signal("a", "Seven killed as building collapses in Delhi")
        lane.config.AUTO_TRACK_ENABLED = False
        out = lane.tracker.auto_track_from_signals()
        assert out == {"enabled": False, "opened": 0}
        assert lane.tracks() == []


def test_it_never_duplicates_a_track_an_editor_already_opened():
    with _Lane() as lane:
        lane.tracker.start(label="Seven killed as building collapses in Delhi",
                           created_by="editor")
        lane.signal("a", "Seven killed as building collapses in Delhi")
        out = lane.tracker.auto_track_from_signals()
        assert out["opened"] == 0
        assert len(lane.tracks()) == 1


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok   {name}")
            except Exception as exc:
                failures += 1
                print(f"  FAIL {name}: {exc}")
    raise SystemExit(failures)
