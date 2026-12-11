"""
Reminder completion stats.

RemindMail can't see what happens to an email after it is sent, so `remind --stats`
reads the recipient's mailbox over IMAP. Every reminder email still in the inbox,
archive or trash counts as sent. One that was moved to the archive counts as
completed. Reminders titled only "test" are left out of both counts.
"""

import email
import imaplib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email import policy
from email.utils import parsedate_to_datetime
from typing import Callable, Dict, Iterable, List, Optional

from rich.console import Console
from rich.table import Table

DEFAULT_DAYS = 14
DEFAULT_SUBJECT_PREFIX = "📌 "
# Icons that Reminder.send_email() puts between the prefix and the title.
SUBJECT_ICONS = ("🗒️", "💻")
BAR_WIDTH = 30


@dataclass(frozen=True)
class SentReminder:
    """A reminder email found in the mailbox."""

    title: str
    sent_on: date
    is_archived: bool


@dataclass(frozen=True)
class DayStats:
    """Sent and completed counts for one day."""

    day: date
    sent: int
    completed: int

    @property
    def percent(self) -> Optional[float]:
        """Completed as a percentage of sent, or None when nothing was sent."""
        if not self.sent:
            return None
        return 100 * self.completed / self.sent


def title_from_subject(subject: str, prefix: str) -> Optional[str]:
    """
    Returns the reminder title from an email subject, or None if the subject
    was not written by RemindMail.
    """
    if not subject.startswith(prefix):
        return None

    title = subject[len(prefix) :].strip()
    for icon in SUBJECT_ICONS:
        if title.startswith(icon):
            title = title[len(icon) :]
    return title.strip()


def is_test(title: str) -> bool:
    """Whether a reminder is only a test ("test", in any case)."""
    return title.strip().lower() == "test"


def daily_stats(
    reminders: Iterable[SentReminder], start: date, end: date
) -> List[DayStats]:
    """
    Counts sent and completed reminders for each day from start to end, inclusive.
    Days with nothing sent are included so gaps show up.
    """
    sent: Dict[date, int] = {}
    completed: Dict[date, int] = {}
    for item in reminders:
        if is_test(item.title) or not start <= item.sent_on <= end:
            continue
        sent[item.sent_on] = sent.get(item.sent_on, 0) + 1
        if item.is_archived:
            completed[item.sent_on] = completed.get(item.sent_on, 0) + 1

    days = []
    day = start
    while day <= end:
        days.append(DayStats(day, sent.get(day, 0), completed.get(day, 0)))
        day += timedelta(days=1)
    return days


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fetch_reminders(
    imap: imaplib.IMAP4,
    folders: Dict[str, bool],
    since: date,
    prefix: str,
    sender: Optional[str] = None,
) -> List[SentReminder]:
    """
    Reads the subject and date of each RemindMail email in the given folders.

    Args:
        imap: A logged-in IMAP connection.
        folders: Folder name -> whether emails there count as archived.
            Folders that don't exist are skipped.
        since: Only emails sent on or after this day are read.
        prefix: The subject prefix RemindMail uses.
        sender: If set, only emails from this address are read.
    """
    criteria = ["SINCE", since.strftime("%d-%b-%Y")]
    if sender:
        criteria += ["FROM", _quote(sender)]

    found: List[SentReminder] = []
    for folder, is_archive in folders.items():
        status, _ = imap.select(_quote(folder), readonly=True)
        if status != "OK":
            continue

        status, data = imap.search(None, *criteria)
        ids = data[0].split() if status == "OK" and data and data[0] else []
        if not ids:
            continue

        status, data = imap.fetch(
            b",".join(ids).decode(), "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE)])"
        )
        if status != "OK":
            continue

        for part in data:
            if not isinstance(part, tuple):
                continue
            headers = email.message_from_bytes(part[1], policy=policy.default)
            title = title_from_subject(str(headers.get("subject", "")), prefix)
            if title is None:
                continue
            try:
                sent_at = parsedate_to_datetime(str(headers.get("date", "")))
            except (TypeError, ValueError):
                continue
            if sent_at.tzinfo is not None:
                sent_at = sent_at.astimezone()
            found.append(SentReminder(title, sent_at.date(), is_archive))
    return found


def render(console: Console, days: List[DayStats]) -> None:
    """Prints a table of daily stats, with a bar of sent vs. completed per day."""
    most_sent = max((d.sent for d in days), default=0)
    scale = BAR_WIDTH / most_sent if most_sent > BAR_WIDTH else 1

    table = Table(title="Reminders sent vs. completed")
    table.add_column("Day")
    table.add_column("Sent", justify="right")
    table.add_column("Done", justify="right")
    table.add_column("%", justify="right")
    table.add_column("█ done  ░ not done")

    for item in days:
        done = round(item.completed * scale)
        undone = round(item.sent * scale) - done
        bar = f"[green]{'█' * done}[/green][dim]{'░' * undone}[/dim]"
        percent = "—" if item.percent is None else f"{item.percent:.0f}%"
        table.add_row(
            item.day.strftime("%a %b %d"),
            str(item.sent),
            str(item.completed),
            percent,
            bar,
        )

    total_sent = sum(d.sent for d in days)
    total_done = sum(d.completed for d in days)
    total_pct = f"{100 * total_done / total_sent:.0f}%" if total_sent else "—"
    table.add_section()
    table.add_row("Total", str(total_sent), str(total_done), total_pct, "")

    console.print(table)
    if scale != 1:
        console.print(f"[dim]Each bar character is about {1 / scale:.1f} reminders.[/dim]")


class ReminderStats:
    """Loads settings from Cabinet, reads the mailbox and prints the stats."""

    def __init__(
        self,
        cabinet,
        console: Console,
        connect: Callable[[str, int], imaplib.IMAP4] = imaplib.IMAP4_SSL,
        today: Optional[date] = None,
    ) -> None:
        self.cabinet = cabinet
        self.console = console
        self.connect = connect
        self.today = today or datetime.now().date()

    def _setting(self, key: str):
        return self.cabinet.get("remindmail", "stats", key)

    def show(self, days: int = DEFAULT_DAYS) -> bool:
        """
        Prints stats for the last `days` days, today included.

        Returns:
            bool: False if settings are missing or the mailbox can't be read.
        """
        if days < 1:
            self.console.print("[red]--stats needs a number of days of 1 or more.[/red]")
            return False

        # Most setups send reminders to the same account they're sent from,
        # so the stats login defaults to the `email` login.
        server = self._setting("imap_server") or self.cabinet.get("email", "imap_server")
        username = self._setting("username") or self.cabinet.get("email", "from")
        password = self._setting("password") or self.cabinet.get("email", "from_pw")
        if not (server and username and password) or "@" in str(server):
            self.console.print(
                "[yellow]Stats read the mailbox your reminders are sent to over IMAP.[/yellow]\n"
                "Set `email → imap_server` (e.g. imap.fastmail.com) with `cabinet -e`.\n"
                "If reminders go to a different account than `email → from`, set\n"
                '  remindmail → stats → "imap_server", "username", "password"\n'
                "See README.md (Reminder Stats) for the optional folder settings."
            )
            return False

        port = int(self._setting("port") or 993)
        folders = {
            self._setting("inbox_folder") or "INBOX": False,
            self._setting("archive_folder") or "Archive": True,
            self._setting("trash_folder") or "Trash": False,
        }
        prefix = (
            self.cabinet.get("remindmail", "subject_prefix", return_type=str)
            or DEFAULT_SUBJECT_PREFIX
        )
        sender = self.cabinet.get("email", "from")
        start = self.today - timedelta(days=days - 1)

        try:
            imap = self.connect(server, port)
            try:
                imap.login(username, password)
                reminders = fetch_reminders(
                    imap, folders, start, prefix, sender if isinstance(sender, str) else None
                )
            finally:
                try:
                    imap.logout()
                except (imaplib.IMAP4.error, OSError):
                    pass
        except (imaplib.IMAP4.error, OSError) as error:
            self.console.print(f"[red]Could not read the mailbox at {server}: {error}[/red]")
            return False

        render(self.console, daily_stats(reminders, start, self.today))
        return True
