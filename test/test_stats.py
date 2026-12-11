import imaplib
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from email.header import Header

from rich.console import Console

from remind import stats
from remind.stats import (
    DayStats,
    MailboxReminder,
    ReminderStats,
    daily_stats,
    fetch_reminders,
    title_from_subject,
    update_store,
)

CENTRAL = timezone(timedelta(hours=-6))
SENDER = "reminders@example.com"


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A time on 2026-12-<day>, in the local timezone."""
    return datetime(2026, 12, day, hour, minute, tzinfo=CENTRAL).astimezone()


def _headers(message_id: str, subject: str, sent: str) -> bytes:
    encoded = Header(subject, "utf-8").encode()
    return f"Message-ID: {message_id}\r\nSubject: {encoded}\r\nDate: {sent}\r\n\r\n".encode()


class _FakeImap:
    """A mailbox of folder -> [(message id, subject, date header, sender)]."""

    def __init__(self, folders):
        self.folders = folders
        self.selected = None
        self.searches = []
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
        self.searches.append(criteria)
        sender = None
        if "FROM" in criteria:
            sender = criteria[criteria.index("FROM") + 1].strip('"')
        ids = [
            str(i + 1)
            for i, message in enumerate(self.folders[self.selected])
            if sender is None or message[3] == sender
        ]
        return "OK", [" ".join(ids).encode()]

    def fetch(self, ids, parts):
        assert "PEEK" in parts
        data = []
        for msg_id in ids.split(","):
            message_id, subject, sent, _ = self.folders[self.selected][int(msg_id) - 1]
            data.append(
                (f"{msg_id} (BODY[HEADER] {{1}}".encode(), _headers(message_id, subject, sent))
            )
            data.append(b")")
        return "OK", data


class _FakeCabinet:
    def __init__(self, settings):
        self.settings = settings

    def get(self, *keys, return_type=None):
        value = self.settings
        for key in keys:
            if not isinstance(value, dict) or key not in value:
                return None
            value = value[key]
        return value


def reminder(message_id, title, sent_at, is_archived):
    return MailboxReminder(message_id, title, sent_at, is_archived)


class TitleFromSubjectTests(unittest.TestCase):
    def test_strips_prefix_and_icons(self):
        self.assertEqual(title_from_subject("📌 🗒️💻 Take out trash", "📌 "), "Take out trash")
        self.assertEqual(title_from_subject("📌  Water plants", "📌 "), "Water plants")

    def test_ignores_other_subjects(self):
        self.assertIsNone(title_from_subject("Server disk is full", "📌 "))


class UpdateStoreTests(unittest.TestCase):
    def test_records_first_time_seen_archived(self):
        store = update_store({}, [reminder("a", "Dishes", at(9, 7), False)], at(9, 8))
        store = update_store(store, [reminder("a", "Dishes", at(9, 7), True)], at(9, 9))
        store = update_store(store, [reminder("a", "Dishes", at(9, 7), True)], at(9, 10))

        self.assertEqual(store["reminders"]["a"]["archived_at"], at(9, 9).isoformat())
        self.assertEqual(store["last_sync"], at(9, 10).isoformat())

    def test_already_archived_on_first_sync_is_unknown(self):
        store = update_store({}, [reminder("a", "Dishes", at(9, 7), True)], at(9, 8))

        entry = store["reminders"]["a"]
        self.assertTrue(entry["archive_time_unknown"])
        self.assertIsNone(entry["archived_at"])

    def test_sent_and_archived_between_syncs_uses_sync_time(self):
        store = update_store({}, [], at(9, 6))
        store = update_store(store, [reminder("a", "Dishes", at(9, 7), True)], at(9, 8))

        entry = store["reminders"]["a"]
        self.assertFalse(entry["archive_time_unknown"])
        self.assertEqual(entry["archived_at"], at(9, 8).isoformat())


class DailyStatsTests(unittest.TestCase):
    def _store(self, entries):
        store = {"reminders": {}}
        for i, (title, sent_at, archived_at, unknown) in enumerate(entries):
            store["reminders"][str(i)] = {
                "title": title,
                "sent_at": sent_at.isoformat(),
                "archived_at": archived_at.isoformat() if archived_at else None,
                "archive_time_unknown": unknown,
            }
        return store

    def test_only_same_day_archiving_counts(self):
        store = self._store(
            [
                ("Laundry", at(9, 7), at(9, 21), False),  # same day
                ("Dishes", at(9, 7), at(10, 8), False),  # next day
                ("Mop", at(9, 7), None, False),  # never
                ("test", at(9, 7), at(9, 8), False),  # a test
                ("Old", at(9, 7), None, True),  # archived before tracking
            ]
        )

        days = daily_stats(store, date(2026, 12, 8), date(2026, 12, 10))

        self.assertEqual(
            days,
            [
                DayStats(date(2026, 12, 8), 0, 0),
                DayStats(date(2026, 12, 9), 4, 1, unknown=1),
                DayStats(date(2026, 12, 10), 0, 0),
            ],
        )
        self.assertIsNone(days[1].percent)  # one archive time is unknown
        self.assertIsNone(days[0].percent)

    def test_percent_when_every_archive_time_is_known(self):
        store = self._store(
            [
                ("Laundry", at(9, 7), at(9, 21), False),
                ("Dishes", at(9, 7), None, False),
            ]
        )
        days = daily_stats(store, date(2026, 12, 9), date(2026, 12, 9))
        self.assertEqual(days[0].percent, 50)

    def test_days_follow_the_given_timezone(self):
        # 11:30pm Central archived at 12:30am Central is the next day there,
        # but the same day in Pacific time.
        store = self._store([("Laundry", at(9, 23, 30), at(10, 0, 30), False)])
        central = stats.ZoneInfo("America/Chicago")
        pacific = stats.ZoneInfo("America/Los_Angeles")

        self.assertEqual(
            daily_stats(store, date(2026, 12, 9), date(2026, 12, 9), central),
            [DayStats(date(2026, 12, 9), 1, 0)],
        )
        self.assertEqual(
            daily_stats(store, date(2026, 12, 9), date(2026, 12, 9), pacific),
            [DayStats(date(2026, 12, 9), 1, 1)],
        )

    def test_a_title_that_only_contains_test_still_counts(self):
        store = self._store([("Test the smoke alarm", at(10, 7), at(10, 9), False)])
        days = daily_stats(store, date(2026, 12, 10), date(2026, 12, 10))
        self.assertEqual(days, [DayStats(date(2026, 12, 10), 1, 1)])


class FetchRemindersTests(unittest.TestCase):
    def test_reads_archive_inbox_and_trash(self):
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
            {"INBOX": False, "Archive": True, "Trash": False},
            date(2026, 12, 1),
            "📌 ",
            SENDER,
        )

        self.assertEqual(
            sorted((r.message_id, r.title, r.is_archived) for r in found),
            [("<1@x>", "Dishes", False), ("<4@x>", "Laundry", True)],
        )
        self.assertIn(("SINCE", "01-Dec-2026", "FROM", f'"{SENDER}"'), imap.searches)


class ReminderStatsTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.store_path = os.path.join(self.tmpdir.name, "nested", "stats.json")
        self.clock = [at(10, 8)]

    def _settings(self, **email):
        return {
            "remindmail": {"stats": {"file": self.store_path}},
            "email": {"imap_server": "imap.example.com", "from": SENDER, "from_pw": "pw", **email},
        }

    def _runner(self, settings, imap):
        console = Console(record=True, width=120)
        connected = []

        def connect(server, port):
            connected.append((server, port))
            return imap

        runner = ReminderStats(
            _FakeCabinet(settings), console, connect=connect, now=lambda: self.clock[0]
        )
        return runner, console, connected

    def test_sync_logs_in_with_email_login_and_saves(self):
        imap = _FakeImap(
            {"INBOX": [("<1@x>", "📌 Dishes", "Thu, 10 Dec 2026 07:05:00 -0600", SENDER)]}
        )
        runner, _, connected = self._runner(self._settings(), imap)

        self.assertTrue(runner.sync())

        self.assertEqual(connected, [("imap.example.com", 993)])
        self.assertEqual(imap.logged_in, (SENDER, "pw"))
        self.assertTrue(imap.logged_out)
        with open(self.store_path, encoding="utf-8") as file:
            saved = json.load(file)
        self.assertIn("<1@x>", saved["reminders"])
        self.assertIn(("SINCE", "26-Nov-2026", "FROM", f'"{SENDER}"'), imap.searches)

    def test_next_sync_starts_a_day_before_the_last(self):
        imap = _FakeImap({"INBOX": []})
        runner, _, _ = self._runner(self._settings(), imap)
        runner.sync()
        self.clock[0] = at(12, 8)
        runner.sync()

        self.assertEqual(imap.searches[-1][:2], ("SINCE", "09-Dec-2026"))

    def test_show_counts_reminders_archived_after_tracking_started(self):
        mail = {
            "INBOX": [
                ("<1@x>", "📌 Dishes", "Thu, 10 Dec 2026 07:05:00 -0600", SENDER),
                ("<2@x>", "📌 Laundry", "Thu, 10 Dec 2026 07:05:00 -0600", SENDER),
            ],
            "Archive": [],
        }
        imap = _FakeImap(mail)
        runner, console, _ = self._runner(self._settings(), imap)
        runner.sync()

        mail["Archive"].append(mail["INBOX"].pop())
        self.clock[0] = at(10, 12)
        self.assertTrue(runner.show(3))

        output = console.export_text()
        self.assertIn("Thu Dec 10 (so far)", output)
        self.assertIn("50%", output)

    def test_show_counts_sent_before_tracking_started(self):
        mail = {
            "INBOX": [],
            "Archive": [
                ("<1@x>", "📌 Dishes", "Mon, 30 Nov 2026 07:05:00 -0800", SENDER),
                ("<2@x>", "📌 Laundry", "Mon, 30 Nov 2026 07:05:00 -0800", SENDER),
            ],
        }
        imap = _FakeImap(mail)
        runner, console, _ = self._runner(self._settings(), imap)

        self.assertTrue(runner.show(30))

        # Reads back to the day before the first day shown.
        self.assertEqual(imap.searches[0][:2], ("SINCE", "10-Nov-2026"))
        output = console.export_text()
        self.assertRegex(output, r"Mon Nov 30\s*│\s*2\s*│\s*\?\s*│\s*\?")
        self.assertIn("archived before tracking started", output)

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
        self.assertFalse(os.path.exists(self.store_path))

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


class RenderTests(unittest.TestCase):
    def test_scales_long_bars(self):
        console = Console(record=True, width=120)
        stats.render(console, [DayStats(date(2026, 12, 10), 90, 30)])
        output = console.export_text()
        self.assertIn("about 3.0 reminders", output)
        self.assertEqual(output.count("█"), 10 + 1)  # 10 in the bar, 1 in the header


if __name__ == "__main__":
    unittest.main()
