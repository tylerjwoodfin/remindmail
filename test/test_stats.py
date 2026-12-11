import imaplib
import unittest
from datetime import date
from email.header import Header

from rich.console import Console

from remind import stats
from remind.stats import (
    DayStats,
    ReminderStats,
    SentReminder,
    daily_stats,
    fetch_reminders,
    title_from_subject,
)

TODAY = date(2026, 12, 10)


def _headers(subject: str, sent: str) -> bytes:
    encoded = Header(subject, "utf-8").encode()
    return f"Subject: {encoded}\r\nDate: {sent}\r\n\r\n".encode()


class _FakeImap:
    """A mailbox of folder -> [(subject, date header, sender)]."""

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
            for i, (_, _, frm) in enumerate(self.folders[self.selected])
            if sender is None or frm == sender
        ]
        return "OK", [" ".join(ids).encode()]

    def fetch(self, ids, parts):
        assert "PEEK" in parts
        data = []
        for msg_id in ids.split(","):
            subject, sent, _ = self.folders[self.selected][int(msg_id) - 1]
            data.append((f"{msg_id} (BODY[HEADER] {{1}}".encode(), _headers(subject, sent)))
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


SENDER = "reminders@example.com"
LOGIN = {
    "imap_server": "imap.example.com",
    "username": "me@example.com",
    "password": "secret",
}


class TitleFromSubjectTests(unittest.TestCase):
    def test_strips_prefix_and_icons(self):
        self.assertEqual(title_from_subject("📌 🗒️💻 Take out trash", "📌 "), "Take out trash")
        self.assertEqual(title_from_subject("📌  Water plants", "📌 "), "Water plants")

    def test_ignores_other_subjects(self):
        self.assertIsNone(title_from_subject("Server disk is full", "📌 "))


class DailyStatsTests(unittest.TestCase):
    def test_counts_and_excludes_tests(self):
        reminders = [
            SentReminder("Laundry", date(2026, 12, 9), True),
            SentReminder("Dishes", date(2026, 12, 9), False),
            SentReminder("test", date(2026, 12, 9), True),
            SentReminder(" Test ", date(2026, 12, 10), True),
            SentReminder("Too old", date(2026, 12, 1), True),
        ]

        days = daily_stats(reminders, date(2026, 12, 8), TODAY)

        self.assertEqual(
            days,
            [
                DayStats(date(2026, 12, 8), 0, 0),
                DayStats(date(2026, 12, 9), 2, 1),
                DayStats(date(2026, 12, 10), 0, 0),
            ],
        )
        self.assertEqual(days[1].percent, 50)
        self.assertIsNone(days[0].percent)

    def test_a_title_that_only_contains_test_still_counts(self):
        days = daily_stats([SentReminder("Test the smoke alarm", TODAY, True)], TODAY, TODAY)
        self.assertEqual(days, [DayStats(TODAY, 1, 1)])


class FetchRemindersTests(unittest.TestCase):
    def test_reads_archive_inbox_and_trash(self):
        imap = _FakeImap(
            {
                "INBOX": [
                    ("📌 Dishes", "Thu, 10 Dec 2026 04:00:00 +0000", SENDER),
                    ("📌 Dishes", "Thu, 10 Dec 2026 04:00:00 +0000", "someone@else.com"),
                    ("Disk full", "Thu, 10 Dec 2026 04:00:00 +0000", SENDER),
                ],
                "Archive": [("📌 🗒️ Laundry", "Wed, 9 Dec 2026 12:00:00 +0000", SENDER)],
            }
        )

        found = fetch_reminders(
            imap,
            {"INBOX": False, "Archive": True, "Trash": False},
            date(2026, 12, 1),
            "📌 ",
            SENDER,
        )

        self.assertEqual(sorted((r.title, r.is_archived) for r in found), [("Dishes", False), ("Laundry", True)])
        self.assertIn(("SINCE", "01-Dec-2026", "FROM", f'"{SENDER}"'), imap.searches)


class ReminderStatsTests(unittest.TestCase):
    def _stats(self, settings, imap):
        console = Console(record=True, width=120)
        connected = []

        def connect(server, port):
            connected.append((server, port))
            return imap

        runner = ReminderStats(_FakeCabinet(settings), console, connect=connect, today=TODAY)
        return runner, console, connected

    def test_falls_back_to_email_login(self):
        imap = _FakeImap({"INBOX": [("📌 Dishes", "Thu, 10 Dec 2026 12:00:00 -0600", SENDER)]})
        settings = {
            "email": {"imap_server": "imap.example.com", "from": SENDER, "from_pw": "pw"}
        }
        runner, _, connected = self._stats(settings, imap)

        self.assertTrue(runner.show(1))
        self.assertEqual(connected, [("imap.example.com", 993)])
        self.assertEqual(imap.logged_in, (SENDER, "pw"))

    def test_email_address_as_server_explains_setup(self):
        settings = {"email": {"imap_server": "me@example.com", "from": SENDER, "from_pw": "pw"}}
        runner, console, connected = self._stats(settings, _FakeImap({}))

        self.assertFalse(runner.show(1))
        self.assertEqual(connected, [])
        self.assertIn("imap.fastmail.com", console.export_text())

    def test_missing_login_explains_setup(self):
        imap = _FakeImap({})
        runner, console, connected = self._stats({"remindmail": {}}, imap)

        self.assertFalse(runner.show(7))
        self.assertEqual(connected, [])
        self.assertIn("imap_server", console.export_text())

    def test_prints_table_and_logs_out(self):
        imap = _FakeImap(
            {
                "INBOX": [("📌 Dishes", "Thu, 10 Dec 2026 12:00:00 -0600", SENDER)],
                "Archive": [("📌 Laundry", "Thu, 10 Dec 2026 12:00:00 -0600", SENDER)],
                "Trash": [("📌 test", "Thu, 10 Dec 2026 12:00:00 -0600", SENDER)],
            }
        )
        settings = {"remindmail": {"stats": dict(LOGIN)}, "email": {"from": SENDER}}
        runner, console, connected = self._stats(settings, imap)

        self.assertTrue(runner.show(3))

        output = console.export_text()
        self.assertEqual(connected, [("imap.example.com", 993)])
        self.assertEqual(imap.logged_in, ("me@example.com", "secret"))
        self.assertTrue(imap.logged_out)
        self.assertIn("50%", output)
        self.assertIn("Total", output)

    def test_login_failure_is_reported(self):
        class _Refuses(_FakeImap):
            def login(self, username, password):
                raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")

        imap = _Refuses({})
        runner, console, _ = self._stats({"remindmail": {"stats": dict(LOGIN)}}, imap)

        self.assertFalse(runner.show())
        self.assertIn("AUTHENTICATIONFAILED", console.export_text())
        self.assertTrue(imap.logged_out)

    def test_rejects_zero_days(self):
        runner, console, connected = self._stats({}, _FakeImap({}))
        self.assertFalse(runner.show(0))
        self.assertEqual(connected, [])


class RenderTests(unittest.TestCase):
    def test_scales_long_bars(self):
        console = Console(record=True, width=120)
        stats.render(console, [DayStats(TODAY, 90, 30)])
        output = console.export_text()
        self.assertIn("about 3.0 reminders", output)
        self.assertEqual(output.count("█"), 10 + 1)  # 10 in the bar, 1 in the header


if __name__ == "__main__":
    unittest.main()
