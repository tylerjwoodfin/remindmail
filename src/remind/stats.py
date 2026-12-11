"""
Reminder completion stats.

A reminder counts as completed when it is archived on the same day it was sent.
Mail servers don't record when a message was moved, so RemindMail records it
itself: each sync reads the mailbox over IMAP and notes the time it first finds
each reminder in the archive. If that is still the day the reminder was sent,
it was archived that day. Run `remind --stats-sync` often (every 15 minutes,
say) so reminders archived late in the day are seen before midnight.

Reminders titled only "test" are left out.
"""

import email
import hashlib
import imaplib
import statistics
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email import policy
from email.utils import parseaddr, parsedate_to_datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rich.console import Console
from rich.markup import escape
from rich.table import Table

DEFAULT_DAYS = 14
DEFAULT_SUBJECT_PREFIX = "📌 "
# Where synced data is kept in Cabinet, apart from the `remindmail → stats` settings.
STORE_KEY = ("remindmail", "stats_data")
MONTHS_SHOWN = 12
# Messages fetched per IMAP command, so large mailboxes don't make huge commands.
FETCH_CHUNK = 2000
# The first sync reads the whole mailbox.
EARLIEST = date(1970, 1, 1)
# Icons that Reminder.send_email() puts between the prefix and the title.
SUBJECT_ICONS = ("🗒️", "💻")
BAR_WIDTH = 30
DAYS_PER_MONTH = 365.25 / 12
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

INBOX, ARCHIVE, TRASH = "inbox", "archive", "trash"

# What happened to a reminder.
DONE = "done"  # archived the day it was sent
LATE = "late"  # archived on a later day
OPEN = "open"  # not archived (still in the inbox, or deleted)
UNKNOWN = "unknown"  # sent before tracking started


@dataclass(frozen=True)
class MailboxReminder:
    """A reminder email found in the mailbox during a sync."""

    message_id: str
    title: str
    sent_at: datetime
    folder: str  # INBOX, ARCHIVE or TRASH

    @property
    def is_archived(self) -> bool:
        """Whether the reminder is in the archive."""
        return self.folder == ARCHIVE


@dataclass(frozen=True)
class DayStats:
    """Sent and same-day completed counts for one day."""

    day: date
    sent: int
    completed: int
    # Reminders sent this day whose archive day is unknown.
    unknown: int = 0

    @property
    def is_known(self) -> bool:
        """Whether every reminder sent this day has a known outcome."""
        return not self.unknown

    @property
    def percent(self) -> Optional[float]:
        """Completed as a percentage of sent, or None when nothing was sent
        or some outcomes are unknown."""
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
    folders: Dict[str, str],
    since: date,
    prefix: str,
    senders: Optional[Iterable[str]] = None,
) -> List[MailboxReminder]:
    """
    Reads the headers of each RemindMail email in the given folders.

    Args:
        imap: A logged-in IMAP connection.
        folders: Folder name -> INBOX, ARCHIVE or TRASH.
            Folders that don't exist are skipped.
        since: Only emails sent on or after this day are read.
        prefix: The subject prefix RemindMail uses.
        senders: If set, only emails from these addresses count.
    """
    allowed = {s.strip().lower() for s in senders} if senders else None

    found: List[MailboxReminder] = []
    for folder, kind in folders.items():
        status, _ = imap.select(_quote(folder), readonly=True)
        if status != "OK":
            continue

        status, data = imap.search(None, "SINCE", since.strftime("%d-%b-%Y"))
        ids = data[0].split() if status == "OK" and data and data[0] else []

        parts = []
        for i in range(0, len(ids), FETCH_CHUNK):
            status, data = imap.fetch(
                b",".join(ids[i : i + FETCH_CHUNK]).decode(),
                "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])",
            )
            if status == "OK":
                parts += [part for part in data if isinstance(part, tuple)]

        for part in parts:
            headers = email.message_from_bytes(part[1], policy=policy.default)
            title = title_from_subject(str(headers.get("subject", "")), prefix)
            if title is None:
                continue
            if allowed is not None:
                if parseaddr(str(headers.get("from", "")))[1].lower() not in allowed:
                    continue
            try:
                sent_at = parsedate_to_datetime(str(headers.get("date", "")))
            except (TypeError, ValueError):
                continue
            sent_at = sent_at.astimezone()  # a naive time is taken as local
            message_id = str(headers.get("message-id", "")).strip()
            if not message_id:
                message_id = f"{sent_at.isoformat()} {title}"
            found.append(MailboxReminder(message_id, title, sent_at, kind))
    return found


def store_key(message_id: str) -> str:
    """
    The key a reminder is stored under. Message-IDs contain dots, which MongoDB
    (behind Cabinet) doesn't allow in field names, so a short hash is used.
    """
    return hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:20]


def update_store(
    store: dict, reminders: Iterable[MailboxReminder], now: datetime
) -> dict:
    """
    Records newly seen reminders, the first time each one is seen archived,
    and which reminders are in the inbox now.

    `reminders` must include the whole inbox, so `in_inbox` stays current.
    """
    last_sync = store.get("last_sync")
    last_sync_at = datetime.fromisoformat(last_sync) if last_sync else None
    tracked = store.setdefault("reminders", {})
    for entry in tracked.values():
        entry["in_inbox"] = False

    for item in reminders:
        key = store_key(item.message_id)
        entry = tracked.get(key)
        if entry is None:
            entry = {
                "title": item.title,
                "sent_at": item.sent_at.isoformat(),
                "archived_at": None,
                # Whether a sync could have seen it before it was archived: it was
                # seen unarchived, or it was sent after the previous sync.
                "tracked_before_archive": bool(last_sync_at and item.sent_at >= last_sync_at),
                "in_inbox": False,
            }
            tracked[key] = entry
        if item.is_archived:
            if not entry["archived_at"]:
                entry["archived_at"] = now.isoformat()
        elif not entry["archived_at"]:
            entry["tracked_before_archive"] = True
        if item.folder == INBOX:
            entry["in_inbox"] = True

    store.setdefault("tracking_since", now.isoformat())
    store["last_sync"] = now.isoformat()
    return store


def _day(timestamp: str, tz: Optional[ZoneInfo]) -> date:
    return datetime.fromisoformat(timestamp).astimezone(tz).date()


def tracking_start(store: dict, tz: Optional[ZoneInfo] = None) -> Optional[date]:
    """The day of the first sync, from which outcomes are known."""
    since = store.get("tracking_since")
    return _day(since, tz) if since else None


def outcome(entry: dict, start: Optional[date], tz: Optional[ZoneInfo] = None) -> str:
    """
    DONE, LATE, OPEN or UNKNOWN for a stored reminder, given the day
    tracking started.
    """
    sent_day = _day(entry["sent_at"], tz)
    if start is None or sent_day < start:
        # Whether these were archived the same day can't be known.
        return UNKNOWN
    archived_at = entry.get("archived_at")
    if not archived_at:
        return OPEN
    # First seen archived on the day it was sent, so archived that day.
    return DONE if _day(archived_at, tz) == sent_day else LATE


def _entries(store: dict) -> List[dict]:
    return [e for e in store.get("reminders", {}).values() if not is_test(e["title"])]


def daily_stats(
    store: dict, start: date, end: date, tz: Optional[ZoneInfo] = None
) -> List[DayStats]:
    """
    Counts sent reminders and those archived the same day, for each day from
    start to end, inclusive. Days with nothing sent are included so gaps show up.
    Days run midnight to midnight in `tz` (default: the system timezone).
    """
    sent: Counter = Counter()
    completed: Counter = Counter()
    unknown: Counter = Counter()
    tracked_from = tracking_start(store, tz)
    for entry in _entries(store):
        day = _day(entry["sent_at"], tz)
        if not start <= day <= end:
            continue
        sent[day] += 1
        result = outcome(entry, tracked_from, tz)
        if result == DONE:
            completed[day] += 1
        elif result == UNKNOWN:
            unknown[day] += 1

    days = []
    day = start
    while day <= end:
        days.append(DayStats(day, sent[day], completed[day], unknown[day]))
        day += timedelta(days=1)
    return days


def _rate(outcomes: Iterable[str]) -> Optional[float]:
    """Same-day percentage over reminders with a known outcome."""
    known = [o for o in outcomes if o != UNKNOWN]
    if not known:
        return None
    return 100 * known.count(DONE) / len(known)


def _streaks(days: List[DayStats], today: date) -> Tuple[int, int]:
    """
    (current, best) runs of days on which every reminder was archived the same
    day. Days with nothing sent are skipped. Today only adds to the current
    streak once it is complete; while it isn't, it doesn't break it.
    """
    current = best = run = 0
    for item in days:
        if not item.sent:
            continue
        if item.is_known and item.completed == item.sent:
            run += 1
            best = max(best, run)
        elif item.day != today:
            run = 0
    current = run
    return current, best


@dataclass
class Insights:
    """Longer-term stats over every tracked reminder."""

    first_day: date
    total: int
    per_month: float
    per_day: float
    months: List[Tuple[str, int, Optional[float]]]  # (YYYY-MM, sent, same-day %)
    weekdays: List[Tuple[str, float, Optional[float]]]  # (name, avg sent, same-day %)
    busiest: Tuple[date, int]
    streak: int
    best_streak: int
    usual_archive_time: Optional[str]
    usual_delay: Optional[timedelta]
    top: List[Tuple[str, int, Optional[float]]]  # (title, sent, same-day %)
    left_late: List[Tuple[str, int, float]]  # (title, known sends, same-day %)
    open_count: int
    oldest_open: Optional[Tuple[str, int]]  # (title, days old)


def _recent_months(today: date, first_day: date) -> List[str]:
    """The last MONTHS_SHOWN months (YYYY-MM) up to today's, none before first_day's."""
    year, month = today.year, today.month
    months = []
    for _ in range(MONTHS_SHOWN):
        if (year, month) < (first_day.year, first_day.month):
            break
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return list(reversed(months))


def _format_delay(delay: timedelta) -> str:
    minutes = round(delay.total_seconds() / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def insights(store: dict, today: date, tz: Optional[ZoneInfo] = None) -> Optional[Insights]:
    """Computes longer-term stats, or None when nothing has been tracked."""
    entries = _entries(store)
    if not entries:
        return None

    sent_days = [_day(e["sent_at"], tz) for e in entries]
    tracked_from = tracking_start(store, tz)
    results = [outcome(e, tracked_from, tz) for e in entries]
    first_day = min(sent_days)
    span = (today - first_day).days + 1

    by_month: Dict[str, List[str]] = {}
    for day, result in zip(sent_days, results):
        by_month.setdefault(day.strftime("%Y-%m"), []).append(result)
    months = [
        (m, len(by_month.get(m, [])), _rate(by_month.get(m, [])))
        for m in _recent_months(today, first_day)
    ]

    weekday_count = Counter((first_day + timedelta(days=i)).weekday() for i in range(span))
    by_weekday: Dict[int, List[str]] = {}
    for day, result in zip(sent_days, results):
        by_weekday.setdefault(day.weekday(), []).append(result)
    weekdays = [
        (
            WEEKDAYS[i],
            len(by_weekday.get(i, [])) / weekday_count[i] if weekday_count[i] else 0.0,
            _rate(by_weekday.get(i, [])),
        )
        for i in range(7)
    ]

    busiest = Counter(sent_days).most_common(1)[0]
    streak, best_streak = _streaks(daily_stats(store, first_day, today, tz), today)

    # Archive times are only close for reminders a sync saw before they were archived.
    timed = [
        e
        for e, result in zip(entries, results)
        if result in (DONE, LATE) and e.get("tracked_before_archive")
    ]
    usual_archive_time = usual_delay = None
    if timed:
        clock = [
            datetime.fromisoformat(e["archived_at"]).astimezone(tz) for e in timed
        ]
        minutes = statistics.median(t.hour * 60 + t.minute for t in clock)
        usual_archive_time = (
            datetime(2000, 1, 1) + timedelta(minutes=round(minutes))
        ).strftime("%-I:%M %p")
        usual_delay = timedelta(
            seconds=statistics.median(
                (
                    datetime.fromisoformat(e["archived_at"])
                    - datetime.fromisoformat(e["sent_at"])
                ).total_seconds()
                for e in timed
            )
        )

    by_title: Dict[str, List[str]] = {}
    for entry, result in zip(entries, results):
        by_title.setdefault(entry["title"], []).append(result)
    top = [
        (title, len(r), _rate(r))
        for title, r in sorted(by_title.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:5]
    ]
    left_late = sorted(
        (
            (title, len([o for o in r if o != UNKNOWN]), rate)
            for title, r in by_title.items()
            if len([o for o in r if o != UNKNOWN]) >= 3
            and (rate := _rate(r)) is not None
            and rate < 100
        ),
        key=lambda t: (t[2], -t[1], t[0]),
    )[:3]

    open_entries = [e for e in entries if e.get("in_inbox")]
    oldest_open = None
    if open_entries:
        oldest = min(open_entries, key=lambda e: e["sent_at"])
        oldest_open = (oldest["title"], (today - _day(oldest["sent_at"], tz)).days)

    return Insights(
        first_day=first_day,
        total=len(entries),
        per_month=len(entries) / (span / DAYS_PER_MONTH),
        per_day=len(entries) / span,
        months=months,
        weekdays=weekdays,
        busiest=busiest,
        streak=streak,
        best_streak=best_streak,
        usual_archive_time=usual_archive_time,
        usual_delay=usual_delay,
        top=top,
        left_late=left_late,
        open_count=len(open_entries),
        oldest_open=oldest_open,
    )


def _pct(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.0f}%"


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
            percent = _pct(item.percent)
        else:
            bar = f"[dim]{'▒' * round(item.sent * scale)}[/dim]"
            done_text, percent = "?", "?"
        table.add_row(label, str(item.sent), done_text, percent, bar)

    # Done and % only cover days where every outcome is known.
    known = [d for d in days if d.is_known]
    known_sent = sum(d.sent for d in known)
    total_done = sum(d.completed for d in known)
    total_pct = f"{100 * total_done / known_sent:.0f}%" if known_sent else "—"
    done_text = str(total_done) if known_sent else "—"
    table.add_section()
    table.add_row("Total", str(sum(d.sent for d in days)), done_text, total_pct, "")

    console.print(table)
    if scale != 1:
        console.print(f"[dim]Each bar character is about {1 / scale:.1f} reminders.[/dim]")


def render_insights(console: Console, data: Insights) -> None:
    """Prints the longer-term stats."""
    months = Table(title=f"By month (last {MONTHS_SHOWN})")
    months.add_column("Month")
    months.add_column("Sent", justify="right")
    months.add_column("Same day", justify="right")
    for month, sent, rate in data.months:
        label = datetime.strptime(month, "%Y-%m").strftime("%b %Y")
        months.add_row(label, str(sent), _pct(rate))

    weekdays = Table(title="By day of week")
    weekdays.add_column("Day")
    weekdays.add_column("Avg sent", justify="right")
    weekdays.add_column("Same day", justify="right")
    for name, average, rate in data.weekdays:
        weekdays.add_row(name, f"{average:.1f}", _pct(rate))

    console.print()
    console.print(months)
    console.print(weekdays)

    def plural(count: int, word: str) -> str:
        return f"{count} {word}{'' if count == 1 else 's'}"

    def sent_and_rate(sent: int, rate: Optional[float]) -> str:
        text = f"{sent} sent"
        return text if rate is None else f"{text}, {rate:.0f}% same day"

    # (heading, [sub-bullets]); titles are escaped so brackets in them print as-is.
    sections: List[Tuple[str, List[str]]] = [
        (
            f"Since {data.first_day.strftime('%b %d, %Y')}: {plural(data.total, 'reminder')}",
            [
                f"About {data.per_month:.0f} a month",
                f"About {data.per_day:.1f} a day",
                f"Busiest day: {data.busiest[0].strftime('%a %b %d, %Y')} "
                f"({data.busiest[1]} sent)",
            ],
        )
    ]
    if data.best_streak:
        sections.append(
            (
                "Same-day streak",
                [
                    f"Current: {plural(data.streak, 'day')}",
                    f"Best: {plural(data.best_streak, 'day')}",
                ],
            )
        )
    if data.usual_archive_time and data.usual_delay is not None:
        sections.append(
            (
                "When you archive",
                [
                    f"Usually around {data.usual_archive_time}",
                    f"Usually {_format_delay(data.usual_delay)} after a reminder arrives",
                ],
            )
        )
    if data.top:
        sections.append(
            (
                "Most frequent",
                [f"{escape(title)}: {sent_and_rate(sent, rate)}" for title, sent, rate in data.top],
            )
        )
    if data.left_late:
        sections.append(
            (
                "Most often left past their day",
                [
                    f"{escape(title)}: {rate:.0f}% same day ({sent} sent)"
                    for title, sent, rate in data.left_late
                ],
            )
        )
    if data.oldest_open:
        title, age = data.oldest_open
        sections.append(
            (
                f"In your inbox now: {data.open_count}",
                [
                    f"Oldest: {escape(title)} "
                    + ("(sent today)" if age == 0 else f"({plural(age, 'day')} old)")
                ],
            )
        )
    else:
        sections.append(("In your inbox now: none", []))

    for heading, items in sections:
        console.print()
        console.print(f"[bold]• {heading}[/bold]")
        for item in items:
            console.print(f"    ◦ {item}")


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

    def _load_store(self) -> dict:
        # Read fresh, since a scheduled sync may have written since Cabinet cached it.
        store = self.cabinet.get(*STORE_KEY, force_cache_update=True)
        return store if isinstance(store, dict) else {}

    def _save_store(self, store: dict) -> None:
        self.cabinet.put(*STORE_KEY, value=store)

    def sync(self) -> bool:
        """
        Reads the mailbox and records when reminders were first seen archived.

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
        inbox = {self._setting("inbox_folder") or "INBOX": INBOX}
        others = {
            self._setting("archive_folder") or "Archive": ARCHIVE,
            self._setting("trash_folder") or "Trash": TRASH,
        }
        prefix = (
            self.cabinet.get("remindmail", "subject_prefix", return_type=str)
            or DEFAULT_SUBJECT_PREFIX
        )
        # The subject prefix identifies reminders. `senders` narrows that down if
        # other mail could start with the same prefix.
        senders = self._setting("senders")
        if isinstance(senders, str):
            senders = [senders]

        store = self._load_store()
        now = self.now()
        last_sync = store.get("last_sync")
        if store.get("history_read") and last_sync:
            # A day earlier, so reminders sent just before the last sync are reread.
            since = datetime.fromisoformat(last_sync).date() - timedelta(days=1)
        else:
            # Read the whole mailbox once, so sent counts go back as far as it does.
            since = EARLIEST

        try:
            imap = self.connect(server, port)
            try:
                imap.login(username, password)
                # The whole inbox (it's small), so we know what's still open.
                reminders = fetch_reminders(imap, inbox, EARLIEST, prefix, senders)
                reminders += fetch_reminders(imap, others, since, prefix, senders)
            finally:
                try:
                    imap.logout()
                except (imaplib.IMAP4.error, OSError):
                    pass
        except (imaplib.IMAP4.error, OSError) as error:
            self.console.print(f"[red]Could not read the mailbox at {server}: {error}[/red]")
            return False

        store = update_store(store, reminders, now)
        store["history_read"] = True
        self._save_store(store)
        return True

    def show(self, days: int = DEFAULT_DAYS) -> bool:
        """
        Syncs, then prints stats for the last `days` days, today included,
        followed by longer-term stats.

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
                f"{self._setting('timezone')!r} (use a name like America/Los_Angeles).[/red]"
            )
            return False
        if not self.sync():
            return False

        store = self._load_store()
        today = self.now().astimezone(tz).date()
        start = today - timedelta(days=days - 1)
        render(self.console, daily_stats(store, start, today, tz), today)

        data = insights(store, today, tz)
        if data:
            render_insights(self.console, data)
        return True
