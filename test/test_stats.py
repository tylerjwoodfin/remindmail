import imaplib
import json
import unittest
import unittest.mock
from datetime import date, datetime, timedelta
from email.header import Header
from zoneinfo import ZoneInfo

from rich.console import Console

from remind import stats
from remind.stats import (
    ARCHIVE,
    DONE,
    INBOX,
    LATE,
    OPEN,
    TRASH,
    UNKNOWN,
    DayStats,
    MailboxReminder,
    ReminderStats,
    daily_stats,
    fetch_reminders,
    insights,
    outcome,
    store_key,
    title_from_subject,
    update_store,
)

PACIFIC = ZoneInfo("America/Los_Angeles")
SENDER = "reminders@example.com"


def at(day: int, hour: int, minute: int = 0, month: int = 12) -> datetime:
    """A Pacific time in 2026."""
    return datetime(2026, month, day, hour, minute, tzinfo=PACIFIC)


def _headers(message_id: str, subject: str, sent: str, sender: str) -> bytes:
    encoded = Header(subject, "utf-8").encode()
    return (
        f"From: Cloud <{sender}>\r\nMessage-ID: {message_id}\r\n"
        f"Subject: {encoded}\r\nDate: {sent}\r\n\r\n"
    ).encode()


class _FakeImap:
    """A mailbox of folder -> [(message id, subject, date header, sender)]."""

    def __init__(self, folders):
        self.folders = folders
        self.selected = None
        self.searches = []
        self.fetches = []
        self.logged_in = None
        self.logged_out = False

    def login(self, username, password):
        self.logged_in = (username, password)

    def logout(self):
        self.logged_out = True

    def select(self, folder, readonly=False):
        assert readonly
        name = folder.strip('"')
        if name not in self.folders:
            return "NO", [b"no such folder"]
        self.selected = name
        return "OK", [str(len(self.folders[name])).encode()]

    def search(self, charset, *criteria):
        self.searches.append((self.selected,) + criteria)
        ids = [str(i + 1) for i in range(len(self.folders[self.selected]))]
        return "OK", [" ".join(ids).encode()]

    def fetch(self, ids, parts):
        assert "PEEK" in parts
        self.fetches.append(ids)
        data = []
        for msg_id in ids.split(","):
            message = self.folders[self.selected][int(msg_id) - 1]
            data.append((f"{msg_id} (BODY[HEADER] {{1}}".encode(), _headers(*message)))
            data.append(b")")
        return "OK", data


class _FakeCabinet:
    def __init__(self, settings):
        self.settings = settings
        self.puts = 0

    def put(self, *keys, value=None):
        target = self.settings
        for key in keys[:-1]:
            target = target.setdefault(key, {})
        target[keys[-1]] = json.loads(json.dumps(value))  # stored as a copy
        self.puts += 1

    def get(self, *keys, return_type=None, force_cache_update=False):
        value = self.settings
        for key in keys:
            if not isinstance(value, dict) or key not in value:
                return None
            value = value[key]
        return value


def entry(title, sent_at, archived_at=None, tracked=True, in_inbox=False):
    return {
        "title": title,
        "sent_at": sent_at.isoformat(),
        "archived_at": archived_at.isoformat() if archived_at else None,
        "tracked_before_archive": tracked,
        "in_inbox": in_inbox,
    }


def store_of(*entries, since=None):
    store = {"reminders": {str(i): e for i, e in enumerate(entries)}}
    store["tracking_since"] = (since or at(1, 0, month=11)).isoformat()
    return store


START = date(2026, 11, 1)


class TitleFromSubjectTests(unittest.TestCase):
    def test_strips_prefix_and_icons(self):
        self.assertEqual(title_from_subject("📌 🗒️💻 Take out trash", "📌 "), "Take out trash")
        self.assertEqual(title_from_subject("📌  Water plants", "📌 "), "Water plants")

    def test_ignores_other_subjects(self):
        self.assertIsNone(title_from_subject("Server disk is full", "📌 "))


class UpdateStoreTests(unittest.TestCase):
    def test_records_first_time_seen_archived(self):
        store = update_store({}, [MailboxReminder("a", "Dishes", at(9, 7), INBOX)], at(9, 8))
        store = update_store(store, [MailboxReminder("a", "Dishes", at(9, 7), ARCHIVE)], at(9, 9))
        store = update_store(store, [MailboxReminder("a", "Dishes", at(9, 7), ARCHIVE)], at(9, 10))

        saved = store["reminders"][store_key("a")]
        self.assertEqual(saved["archived_at"], at(9, 9).isoformat())
        self.assertTrue(saved["tracked_before_archive"])
        self.assertFalse(saved["in_inbox"])
        self.assertEqual(store["last_sync"], at(9, 10).isoformat())

    def test_already_archived_on_first_sync_is_untracked(self):
        store = update_store({}, [MailboxReminder("a", "Dishes", at(9, 7), ARCHIVE)], at(9, 8))

        saved = store["reminders"][store_key("a")]
        self.assertFalse(saved["tracked_before_archive"])
        self.assertEqual(saved["archived_at"], at(9, 8).isoformat())

    def test_sent_after_last_sync_is_tracked(self):
        store = update_store({}, [], at(9, 6))
        store = update_store(store, [MailboxReminder("a", "Dishes", at(9, 7), ARCHIVE)], at(9, 8))
        self.assertTrue(store["reminders"][store_key("a")]["tracked_before_archive"])

    def test_in_inbox_follows_the_latest_sync(self):
        store = update_store({}, [MailboxReminder("a", "Dishes", at(9, 7), INBOX)], at(9, 8))
        self.assertTrue(store["reminders"][store_key("a")]["in_inbox"])
        store = update_store(store, [MailboxReminder("a", "Dishes", at(9, 7), TRASH)], at(9, 9))
        self.assertFalse(store["reminders"][store_key("a")]["in_inbox"])
        self.assertIsNone(store["reminders"][store_key("a")]["archived_at"])


class OutcomeTests(unittest.TestCase):
    def test_outcomes(self):
        self.assertEqual(outcome(entry("a", at(9, 7), at(9, 21)), START, PACIFIC), DONE)
        self.assertEqual(outcome(entry("a", at(9, 7), at(10, 8)), START, PACIFIC), LATE)
        self.assertEqual(outcome(entry("a", at(9, 7)), START, PACIFIC), OPEN)

    def test_sent_before_tracking_started_is_unknown(self):
        start = date(2026, 12, 10)
        self.assertEqual(outcome(entry("a", at(9, 7), at(10, 17)), start, PACIFIC), UNKNOWN)
        self.assertEqual(outcome(entry("a", at(9, 7)), start, PACIFIC), UNKNOWN)
        self.assertEqual(outcome(entry("a", at(9, 7)), None, PACIFIC), UNKNOWN)

    def test_first_seen_archived_on_the_first_day_is_done(self):
        start = date(2026, 12, 10)
        self.assertEqual(
            outcome(entry("a", at(10, 7), at(10, 17), tracked=False), start, PACIFIC), DONE
        )

    def test_days_follow_the_given_timezone(self):
        # 8:30pm Pacific archived at 9:30pm Pacific is the same day here,
        # but the next day in Eastern time.
        late = entry("a", at(9, 20, 30), at(9, 21, 30))
        self.assertEqual(outcome(late, START, PACIFIC), DONE)
        self.assertEqual(outcome(late, START, ZoneInfo("America/New_York")), LATE)


class DailyStatsTests(unittest.TestCase):
    def test_counts_per_day(self):
        store = store_of(
            entry("Laundry", at(9, 7), at(9, 21)),
            entry("Dishes", at(9, 7), at(10, 8)),
            entry("Mop", at(9, 7)),
            entry("test", at(9, 7), at(9, 8)),
            entry("Old", at(8, 7), at(10, 8), tracked=False),
            since=at(9, 0),
        )

        days = daily_stats(store, date(2026, 12, 8), date(2026, 12, 10), PACIFIC)

        self.assertEqual(
            days,
            [
                DayStats(date(2026, 12, 8), 1, 0, unknown=1),
                DayStats(date(2026, 12, 9), 3, 1),
                DayStats(date(2026, 12, 10), 0, 0),
            ],
        )
        self.assertIsNone(days[0].percent)
        self.assertAlmostEqual(days[1].percent, 100 / 3)

    def test_a_title_that_only_contains_test_still_counts(self):
        store = store_of(entry("Test the smoke alarm", at(10, 7), at(10, 9)))
        days = daily_stats(store, date(2026, 12, 10), date(2026, 12, 10), PACIFIC)
        self.assertEqual(days, [DayStats(date(2026, 12, 10), 1, 1)])


class InsightsTests(unittest.TestCase):
    def test_insights(self):
        store = store_of(
            # Mon Nov 30: both done
            entry("Dishes", at(30, 7, month=11), at(30, 9, month=11)),
            entry("Laundry", at(30, 7, month=11), at(30, 9, month=11)),
            # Tue Dec 1: both done
            entry("Dishes", at(1, 7), at(1, 9)),
            entry("Laundry", at(1, 7), at(1, 9)),
            # Wed Dec 2: two late
            entry("Dishes", at(2, 7), at(2, 9)),
            entry("Laundry", at(2, 7), at(3, 9)),
            entry("Mop", at(2, 7), at(3, 9)),
            # Thu Dec 3: done
            entry("Dishes", at(3, 7), at(3, 9)),
            entry("Laundry", at(3, 7), at(3, 9)),
            # Fri Dec 4 (today): one done, one open
            entry("Laundry", at(4, 7), at(4, 9)),
            entry("Mop", at(4, 7), in_inbox=True),
            entry("test", at(4, 7), in_inbox=True),
            # Before tracking started: counted as sent, left out of rates.
            entry("Mop", at(29, 7, month=11), in_inbox=True),
            since=at(30, 0, month=11),
        )

        data = insights(store, date(2026, 12, 4), PACIFIC)

        self.assertEqual(data.first_day, date(2026, 11, 29))
        self.assertEqual(data.total, 12)
        self.assertAlmostEqual(data.per_day, 12 / 6)
        self.assertEqual(data.months[0], ("2026-11", 3, 100.0))
        self.assertEqual(data.months[1][:2], ("2026-12", 9))
        self.assertAlmostEqual(data.months[1][2], 6 / 9 * 100)
        self.assertEqual(data.weekdays[0], ("Monday", 2.0, 100.0))
        self.assertEqual(data.weekdays[2][:2], ("Wednesday", 3.0))
        self.assertEqual(data.weekdays[5], ("Saturday", 0.0, None))
        self.assertEqual(data.weekdays[6], ("Sunday", 1.0, None))
        self.assertEqual(data.busiest, (date(2026, 12, 2), 3))
        # Thu done; Fri (today) isn't finished, so it doesn't break the streak.
        self.assertEqual((data.streak, data.best_streak), (1, 2))
        # Median of 9:00 AM archives (and two the next day at 9:00 AM).
        self.assertEqual(data.usual_archive_time, "9:00 AM")
        self.assertEqual(data.usual_delay, timedelta(hours=2))
        self.assertEqual(data.top[0], ("Laundry", 5, 80.0))
        self.assertEqual(data.left_late, [("Laundry", 5, 80.0)])
        self.assertEqual((data.open_count, data.oldest_open), (2, ("Mop", 5)))

    def test_months_cover_the_last_twelve(self):
        store = store_of(
            entry("Dishes", datetime(2025, 1, 5, 7, tzinfo=PACIFIC)),
            entry("Dishes", datetime(2027, 3, 5, 7, tzinfo=PACIFIC)),
        )
        data = insights(store, date(2027, 3, 10), PACIFIC)
        self.assertEqual([m for m, _, _ in data.months][0], "2026-04")
        self.assertEqual(len(data.months), 12)
        self.assertEqual(data.months[-1][:2], ("2027-03", 1))
        self.assertEqual(data.months[0][1:], (0, None))

    def test_months_start_with_the_first_reminder(self):
        store = store_of(entry("Dishes", at(25, 7, month=11)))
        data = insights(store, date(2027, 1, 2), PACIFIC)
        self.assertEqual([m for m, _, _ in data.months], ["2026-11", "2026-12", "2027-01"])

    def test_nothing_tracked(self):
        self.assertIsNone(insights({}, date(2026, 12, 4), PACIFIC))


class FetchRemindersTests(unittest.TestCase):
    def test_reads_reminders_from_any_sender_by_default(self):
        imap = _FakeImap(
            {
                "Archive": [
                    ("<1@x>", "📌 Dishes", "Thu, 10 Dec 2026 04:00:00 +0000", SENDER),
                    ("<2@x>", "📌 Laundry", "Sun, 14 Sep 2025 07:05:00 -0400", "old@x.com"),
                    ("<3@x>", "Disk full", "Thu, 10 Dec 2026 04:00:00 +0000", SENDER),
                ]
            }
        )

        found = fetch_reminders(imap, {"Archive": ARCHIVE}, date(1970, 1, 1), "📌 ")

        self.assertEqual(sorted(r.title for r in found), ["Dishes", "Laundry"])

    def test_fetches_in_chunks(self):
        message = ("<1@x>", "📌 Dishes", "Thu, 10 Dec 2026 04:00:00 +0000", SENDER)
        imap = _FakeImap({"Archive": [message] * 5})

        with unittest.mock.patch.object(stats, "FETCH_CHUNK", 2):
            found = fetch_reminders(imap, {"Archive": ARCHIVE}, date(1970, 1, 1), "📌 ")

        self.assertEqual(imap.fetches, ["1,2", "3,4", "5"])
        self.assertEqual(len(found), 5)

    def test_senders_narrow_it_down(self):
        imap = _FakeImap(
            {
                "INBOX": [
                    ("<1@x>", "📌 Dishes", "Thu, 10 Dec 2026 04:00:00 +0000", SENDER),
                    ("<2@x>", "📌 Dishes", "Thu, 10 Dec 2026 04:00:00 +0000", "other@x.com"),
                    ("<3@x>", "Disk full", "Thu, 10 Dec 2026 04:00:00 +0000", SENDER),
                ],
                "Archive": [
                    ("<4@x>", "📌 🗒️ Laundry", "Wed, 9 Dec 2026 12:00:00 +0000", SENDER)
                ],
            }
        )

        found = fetch_reminders(
            imap,
            {"INBOX": INBOX, "Archive": ARCHIVE, "Trash": TRASH},
            date(2026, 12, 1),
            "📌 ",
            [SENDER.upper()],
        )

        self.assertEqual(
            sorted((r.message_id, r.title, r.folder) for r in found),
            [("<1@x>", "Dishes", INBOX), ("<4@x>", "Laundry", ARCHIVE)],
        )
        self.assertIn(("INBOX", "SINCE", "01-Dec-2026"), imap.searches)


class ReminderStatsTests(unittest.TestCase):
    def setUp(self):
        self.clock = [at(10, 8)]

    def _settings(self, **email):
        return {
            "remindmail": {"stats": {"timezone": "America/Los_Angeles"}},
            "email": {"imap_server": "imap.example.com", "from": SENDER, "from_pw": "pw", **email},
        }

    def _runner(self, settings, imap):
        console = Console(record=True, width=160)
        connected = []

        def connect(server, port):
            connected.append((server, port))
            return imap

        self.cabinet = _FakeCabinet(settings)
        runner = ReminderStats(self.cabinet, console, connect=connect, now=lambda: self.clock[0])
        return runner, console, connected

    def test_first_sync_reads_everything_and_saves(self):
        imap = _FakeImap(
            {
                "INBOX": [("<1@x>", "📌 Dishes", "Thu, 10 Dec 2026 07:05:00 -0800", SENDER)],
                "Archive": [],
            }
        )
        runner, _, connected = self._runner(self._settings(), imap)

        self.assertTrue(runner.sync())

        self.assertEqual(connected, [("imap.example.com", 993)])
        self.assertEqual(imap.logged_in, (SENDER, "pw"))
        self.assertTrue(imap.logged_out)
        saved = self.cabinet.get("remindmail", "stats_data")
        self.assertIn(store_key("<1@x>"), saved["reminders"])
        self.assertEqual(saved["reminders"][store_key("<1@x>")]["title"], "Dishes")
        self.assertIn(("Archive", "SINCE", "01-Jan-1970"), imap.searches)
        self.assertTrue(saved["history_read"])

    def test_data_without_history_reads_everything_once(self):
        imap = _FakeImap({"INBOX": [], "Archive": []})
        settings = self._settings()
        settings["remindmail"]["stats_data"] = {
            "reminders": {},
            "last_sync": at(9, 8).isoformat(),
            "tracking_since": at(9, 8).isoformat(),
        }
        runner, _, _ = self._runner(settings, imap)

        runner.sync()
        runner.sync()

        archive = [s[2] for s in imap.searches if s[0] == "Archive"]
        self.assertEqual(archive, ["01-Jan-1970", "09-Dec-2026"])

    def test_later_syncs_read_the_whole_inbox_and_recent_archive(self):
        imap = _FakeImap({"INBOX": [], "Archive": []})
        runner, _, _ = self._runner(self._settings(), imap)
        runner.sync()
        self.clock[0] = at(12, 8)
        imap.searches.clear()
        runner.sync()

        self.assertEqual(
            [s[:3] for s in imap.searches],
            [("INBOX", "SINCE", "01-Jan-1970"), ("Archive", "SINCE", "09-Dec-2026")],
        )

    def test_reminders_archived_today_before_tracking_count_as_done(self):
        mail = {
            "INBOX": [("<1@x>", "📌 Dishes", "Thu, 10 Dec 2026 07:05:00 -0800", SENDER)],
            "Archive": [
                ("<2@x>", "📌 Laundry", "Thu, 10 Dec 2026 07:05:00 -0800", SENDER),
                ("<3@x>", "📌 Mop", "Mon, 30 Nov 2026 07:05:00 -0800", SENDER),
            ],
        }
        runner, console, _ = self._runner(self._settings(), _FakeImap(mail))

        self.assertTrue(runner.show(30))

        output = console.export_text()
        self.assertRegex(output, r"Thu Dec 10 \(so far\)\s*│\s*2\s*│\s*1\s*│\s*50%")
        self.assertRegex(output, r"Mon Nov 30\s*│\s*1\s*│\s*\?\s*│\s*\?")
        self.assertIn("By day of week", output)
        self.assertIn("In your inbox now: 1\n    ◦ Oldest: Dishes (sent today)", output)
        self.assertIn("    ◦ Laundry: 1 sent, 100% same day", output)
        self.assertIn("    ◦ Mop: 1 sent\n", output)
        self.assertNotIn("tracking started", output)

    def test_email_address_as_server_explains_setup(self):
        runner, console, connected = self._runner(
            self._settings(imap_server="me@example.com"), _FakeImap({})
        )

        self.assertFalse(runner.show(1))
        self.assertEqual(connected, [])
        self.assertIn("imap.fastmail.com", console.export_text())

    def test_missing_login_explains_setup(self):
        runner, console, connected = self._runner({"remindmail": {}}, _FakeImap({}))

        self.assertFalse(runner.sync())
        self.assertEqual(connected, [])
        self.assertIn("imap_server", console.export_text())

    def test_login_failure_is_reported_and_nothing_saved(self):
        class _Refuses(_FakeImap):
            def login(self, username, password):
                raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")

        imap = _Refuses({})
        runner, console, _ = self._runner(self._settings(), imap)

        self.assertFalse(runner.show())
        self.assertIn("AUTHENTICATIONFAILED", console.export_text())
        self.assertTrue(imap.logged_out)
        self.assertEqual(self.cabinet.puts, 0)

    def test_unknown_timezone_is_reported(self):
        settings = self._settings()
        settings["remindmail"]["stats"]["timezone"] = "Mars/Olympus"
        runner, console, connected = self._runner(settings, _FakeImap({}))

        self.assertFalse(runner.show())
        self.assertEqual(connected, [])
        self.assertIn("Mars/Olympus", console.export_text())

    def test_rejects_zero_days(self):
        runner, _, connected = self._runner(self._settings(), _FakeImap({}))
        self.assertFalse(runner.show(0))
        self.assertEqual(connected, [])


class RenderInsightsTests(unittest.TestCase):
    def test_titles_with_brackets_print_as_is(self):
        store = store_of(entry("Call [mom]", at(3, 7), in_inbox=True))
        console = Console(record=True, width=120)
        stats.render_insights(console, insights(store, date(2026, 12, 4), PACIFIC))
        output = console.export_text()
        self.assertIn("Call [mom]: 1 sent, 0% same day", output)
        self.assertIn("Oldest: Call [mom] (1 day old)", output)


class RenderTests(unittest.TestCase):
    def test_scales_long_bars(self):
        console = Console(record=True, width=120)
        stats.render(console, [DayStats(date(2026, 12, 10), 90, 30)])
        output = console.export_text()
        self.assertIn("about 3.0 reminders", output)
        self.assertEqual(output.count("█"), 10 + 1)  # 10 in the bar, 1 in the header


if __name__ == "__main__":
    unittest.main()
