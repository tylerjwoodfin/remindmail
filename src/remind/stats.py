"""
Reminder completion stats.

A reminder counts as completed when it is archived on the same day it was sent.
Mail servers don't record when a message was moved, so RemindMail records it
itself: each sync reads the inbox, archive and trash over IMAP and notes the
time it first finds each reminder in the archive. Run `remind --stats-sync`
often (every 15 minutes, say) so those times are close to when you archived.

Reminders titled only "test" are left out. Reminders that were already in the
archive when tracking started have no known archive time and are left out too.
"""

import email
import imaplib
import json
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email import policy
from email.utils import parsedate_to_datetime
from typing import Callable, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rich.console import Console
from rich.table import Table

DEFAULT_DAYS = 14
DEFAULT_SUBJECT_PREFIX = "📌 "
DEFAULT_STATS_FILE = "~/.local/share/remindmail/stats.json"
# Days read on the first sync, before there's a previous sync to start from.
FIRST_SYNC_DAYS = 14
# Icons that Reminder.send_email() puts between the prefix and the title.
SUBJECT_ICONS = ("🗒️", "💻")
BAR_WIDTH = 30


@dataclass(frozen=True)
class MailboxReminder:
    """A reminder email found in the mailbox during a sync."""

    message_id: str
    title: str
    sent_at: datetime
    is_archived: bool


@dataclass(frozen=True)
class DayStats:
    """Sent and same-day completed counts for one day."""

    day: date
    sent: int
    completed: int
    # Reminders sent this day that were archived before tracking started,
    # so whether they were archived the same day is unknown.
    unknown: int = 0

    @property
    def is_known(self) -> bool:
        """Whether every reminder sent this day has a known archive time."""
        return not self.unknown

    @property
    def percent(self) -> Optional[float]:
        """Completed as a percentage of sent, or None when nothing was sent
        or some archive times are unknown."""
        if not self.sent or not self.is_known:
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


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fetch_reminders(
    imap: imaplib.IMAP4,
    folders: Dict[str, bool],
    since: date,
    prefix: str,
    sender: Optional[str] = None,
) -> List[MailboxReminder]:
    """
    Reads the headers of each RemindMail email in the given folders.

    Args:
        imap: A logged-in IMAP connection.
        folders: Folder name -> whether it is the archive.
            Folders that don't exist are skipped.
        since: Only emails sent on or after this day are read.
        prefix: The subject prefix RemindMail uses.
        sender: If set, only emails from this address are read.
    """
    criteria = ["SINCE", since.strftime("%d-%b-%Y")]
    if sender:
        criteria += ["FROM", _quote(sender)]

    found: List[MailboxReminder] = []
    for folder, is_archive in folders.items():
        status, _ = imap.select(_quote(folder), readonly=True)
        if status != "OK":
            continue

        status, data = imap.search(None, *criteria)
        ids = data[0].split() if status == "OK" and data and data[0] else []
        if not ids:
            continue

        status, data = imap.fetch(
            b",".join(ids).decode(),
            "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE MESSAGE-ID)])",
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
            sent_at = sent_at.astimezone()  # a naive time is taken as local
            message_id = str(headers.get("message-id", "")).strip()
            if not message_id:
                message_id = f"{sent_at.isoformat()} {title}"
            found.append(MailboxReminder(message_id, title, sent_at, is_archive))
    return found


def update_store(
    store: dict, reminders: Iterable[MailboxReminder], now: datetime
) -> dict:
    """
    Records newly seen reminders and the first time each one is seen archived.

    A reminder first seen already archived gets `archived_at` = now only if it
    was sent after the previous sync; otherwise its archive time is unknown.
    """
    last_sync = store.get("last_sync")
    last_sync_at = datetime.fromisoformat(last_sync) if last_sync else None
    tracked = store.setdefault("reminders", {})

    for item in reminders:
        entry = tracked.get(item.message_id)
        if entry is None:
            entry = {
                "title": item.title,
                "sent_at": item.sent_at.isoformat(),
                "archived_at": None,
                "archive_time_unknown": False,
            }
            tracked[item.message_id] = entry
            if item.is_archived and (last_sync_at is None or item.sent_at < last_sync_at):
                entry["archive_time_unknown"] = True
                continue
        if item.is_archived and not entry["archived_at"] and not entry["archive_time_unknown"]:
            entry["archived_at"] = now.isoformat()

    store["last_sync"] = now.isoformat()
    return store


def daily_stats(
    store: dict, start: date, end: date, tz: Optional[ZoneInfo] = None
) -> List[DayStats]:
    """
    Counts sent reminders and those archived the same day, for each day from
    start to end, inclusive. Days with nothing sent are included so gaps show up.
    Days run midnight to midnight in `tz` (default: the system timezone).
    """
    sent: Dict[date, int] = {}
    completed: Dict[date, int] = {}
    unknown: Dict[date, int] = {}
    for entry in store.get("reminders", {}).values():
        if is_test(entry["title"]):
            continue
        day = datetime.fromisoformat(entry["sent_at"]).astimezone(tz).date()
        if not start <= day <= end:
            continue
        sent[day] = sent.get(day, 0) + 1
        if entry.get("archive_time_unknown"):
            unknown[day] = unknown.get(day, 0) + 1
            continue
        archived_at = entry.get("archived_at")
        if archived_at and datetime.fromisoformat(archived_at).astimezone(tz).date() == day:
            completed[day] = completed.get(day, 0) + 1

    days = []
    day = start
    while day <= end:
        days.append(
            DayStats(day, sent.get(day, 0), completed.get(day, 0), unknown.get(day, 0))
        )
        day += timedelta(days=1)
    return days


def render(console: Console, days: List[DayStats], today: Optional[date] = None) -> None:
    """Prints a table of daily stats, with a bar of sent vs. completed per day."""
    most_sent = max((d.sent for d in days), default=0)
    scale = BAR_WIDTH / most_sent if most_sent > BAR_WIDTH else 1

    table = Table(title="Reminders archived the same day they were sent")
    table.add_column("Day")
    table.add_column("Sent", justify="right")
    table.add_column("Done", justify="right")
    table.add_column("%", justify="right")
    table.add_column("█ done  ░ not done  ▒ unknown")

    for item in days:
        label = item.day.strftime("%a %b %d")
        if item.day == today:
            label += " (so far)"
        if item.is_known:
            done = round(item.completed * scale)
            undone = round(item.sent * scale) - done
            bar = f"[green]{'█' * done}[/green][dim]{'░' * undone}[/dim]"
            done_text = str(item.completed)
            percent = "—" if item.percent is None else f"{item.percent:.0f}%"
        else:
            bar = f"[dim]{'▒' * round(item.sent * scale)}[/dim]"
            done_text, percent = "?", "?"
        table.add_row(label, str(item.sent), done_text, percent, bar)

    # Done and % only cover days where every archive time is known.
    known = [d for d in days if d.is_known]
    known_sent = sum(d.sent for d in known)
    total_done = sum(d.completed for d in known)
    total_pct = f"{100 * total_done / known_sent:.0f}%" if known_sent else "—"
    table.add_section()
    done_text = str(total_done) if known_sent else "—"
    table.add_row("Total", str(sum(d.sent for d in days)), done_text, total_pct, "")

    console.print(table)
    if len(known) < len(days):
        console.print(
            "[dim]? = archived before tracking started, so the archive time is unknown. "
            "The total % leaves those days out.[/dim]"
        )
    if scale != 1:
        console.print(f"[dim]Each bar character is about {1 / scale:.1f} reminders.[/dim]")


class ReminderStats:
    """Loads settings from Cabinet, syncs archive times and prints the stats."""

    def __init__(
        self,
        cabinet,
        console: Console,
        connect: Callable[[str, int], imaplib.IMAP4] = imaplib.IMAP4_SSL,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.cabinet = cabinet
        self.console = console
        self.connect = connect
        self.now = now or (lambda: datetime.now().astimezone())

    def _timezone(self) -> Optional[ZoneInfo]:
        """The timezone days are counted in; None means the system timezone."""
        name = self._setting("timezone")
        return ZoneInfo(name) if name else None

    def _setting(self, key: str):
        return self.cabinet.get("remindmail", "stats", key)

    def _store_path(self) -> str:
        path = self._setting("file") or DEFAULT_STATS_FILE
        return os.path.expanduser(os.path.expandvars(path))

    def _load_store(self) -> dict:
        try:
            with open(self._store_path(), encoding="utf-8") as file:
                return json.load(file)
        except FileNotFoundError:
            return {}

    def _save_store(self, store: dict) -> None:
        path = self._store_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp_path = f"{path}.tmp"
        with open(temp_path, "w", encoding="utf-8") as file:
            json.dump(store, file, indent=2, ensure_ascii=False)
        os.replace(temp_path, path)

    def sync(self, since: Optional[date] = None) -> bool:
        """
        Reads the mailbox and records when reminders were first seen archived.

        Args:
            since: Also read reminders sent on or after this day, so that
                sent counts cover it even before tracking started.

        Returns:
            bool: False if settings are missing or the mailbox can't be read.
        """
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
                "See README.md (Reminder Stats) for the optional settings."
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

        store = self._load_store()
        now = self.now()
        last_sync = store.get("last_sync")
        if last_sync:
            # A day earlier, so reminders sent just before the last sync are reread.
            start = datetime.fromisoformat(last_sync).date() - timedelta(days=1)
        else:
            start = now.date() - timedelta(days=FIRST_SYNC_DAYS)
        since = min(start, since) if since else start

        try:
            imap = self.connect(server, port)
            try:
                imap.login(username, password)
                reminders = fetch_reminders(
                    imap, folders, since, prefix, sender if isinstance(sender, str) else None
                )
            finally:
                try:
                    imap.logout()
                except (imaplib.IMAP4.error, OSError):
                    pass
        except (imaplib.IMAP4.error, OSError) as error:
            self.console.print(f"[red]Could not read the mailbox at {server}: {error}[/red]")
            return False

        self._save_store(update_store(store, reminders, now))
        return True

    def show(self, days: int = DEFAULT_DAYS) -> bool:
        """
        Syncs, then prints stats for the last `days` days, today included.

        Returns:
            bool: False if the sync failed.
        """
        if days < 1:
            self.console.print("[red]--stats needs a number of days of 1 or more.[/red]")
            return False
        try:
            tz = self._timezone()
        except (ZoneInfoNotFoundError, ValueError):
            self.console.print(
                f"[red]Unknown timezone in remindmail → stats → timezone: "
                f"{self._setting('timezone')!r} (use a name like America/Chicago).[/red]"
            )
            return False
        today = self.now().astimezone(tz).date()
        start = today - timedelta(days=days - 1)
        # A day earlier, since a day in `tz` can start the day before in server time.
        if not self.sync(since=start - timedelta(days=1)):
            return False

        render(self.console, daily_stats(self._load_store(), start, today, tz), today)
        return True
