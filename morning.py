"""Morning wake-up notification.

Runs once in the evening (GitHub Actions, see .github/workflows/morning.yml).
It looks in the Notion deadlines database for tomorrow's wake-up row, e.g. a row
named "Wake up 6AM" dated tomorrow, or a row named "Wake up" with a date and time.
If there is none, it uses the default time (08:00).

It then schedules a push notification with ntfy (https://ntfy.sh) for exactly that
time. The message lists the deadlines coming up in the next three days.

It also reads the Notion To-Do List page. Items that start with a time, like
"14:00 Discrete Math" or "14:00-15:30 OOP HW", get their own notification at that
time. Items under a heading with another day's date (e.g. "Plan - Thu 17 Dec") are
skipped; items under a heading without a date count for every day.

A second run in the evening (--evening) sends the To-Do items that are still not
ticked, so nothing is forgotten. If everything is done, it sends nothing.

Usage:
  python morning.py              schedule tomorrow's notifications
  python morning.py --now        send today's morning notification right away (test)
  python morning.py --evening    send today's "still not done" list now
  python morning.py --dry-run    print what would be sent, send nothing
"""

import argparse
import os
import re
import sys
import urllib.request
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:  # .env is used locally; GitHub Actions passes secrets as env variables
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

import notion

TIMEZONE = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Istanbul"))
DEFAULT_WAKE_TIME = os.environ.get("DEFAULT_WAKE_TIME", "08:00")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")

TIME_PATTERN = re.compile(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\b", re.IGNORECASE)


def parse_time_from_text(text: str) -> time | None:
    """Find a time like '6AM', '6:30', '06.30 pm' or '18:00' in a string."""
    for match in TIME_PATTERN.finditer(text):
        hour, minute, ampm = int(match.group(1)), int(match.group(2) or 0), match.group(3)
        if not ampm and not match.group(2):
            continue  # a bare number like '3' is not a time
        if ampm:
            if not 1 <= hour <= 12:
                continue
            hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return time(hour, minute)
    return None


def wake_time_from_row(row: dict) -> time | None:
    """Prefer a time in the row's title, then the time part of its date."""
    title = row.get("Name") or next(iter(row.values()), "")
    from_title = parse_time_from_text(title.lower().split("wake", 1)[-1])
    if from_title:
        return from_title

    due = row.get(notion.due_property(), "")
    if "T" in due:
        moment = datetime.fromisoformat(due.replace("Z", "+00:00"))
        return moment.astimezone(TIMEZONE).time() if moment.tzinfo else moment.time()
    return None


def find_wake_time(day: date) -> tuple[time, str]:
    """Return the wake-up time for `day` and where it came from."""
    default = time.fromisoformat(DEFAULT_WAKE_TIME)
    try:
        rows = notion.get_rows_on(day)
    except notion.NotionError as error:
        print(f"Notion unavailable, using default: {error}", file=sys.stderr)
        return default, "default (Notion unavailable)"

    for row in rows:
        if notion.is_wake_row(row):
            found = wake_time_from_row(row)
            if found:
                return found, "Notion"
    return default, "default"


MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
DAY_MONTH = re.compile(r"\b(\d{1,2})\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", re.I)
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
ITEM_TIME = re.compile(r"^\s*(\d{1,2})[:.](\d{2})")


def section_date(section: str, year: int) -> date | None:
    """The date in a heading like 'Plan - Tue 15 Dec' or '2026-12-15', if any."""
    iso = ISO_DATE.search(section)
    if iso:
        return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
    match = DAY_MONTH.search(section)
    if match:
        try:
            return date(year, MONTHS[match.group(2).lower()[:3]], int(match.group(1)))
        except ValueError:
            return None
    return None


def todos_for(day: date) -> list[str]:
    """Unticked To-Do List items that belong to `day` (or to no particular day)."""
    try:
        items = notion.get_todos()
    except notion.NotionError as error:
        print(f"To-Do List unavailable: {error}", file=sys.stderr)
        return []
    result = []
    for item in items:
        when = section_date(item["section"], day.year)
        if not item["checked"] and (when is None or when == day):
            result.append(item["text"])
    return result


def item_time(text: str) -> time | None:
    match = ITEM_TIME.match(text)
    if match and int(match.group(1)) < 24 and int(match.group(2)) < 60:
        return time(int(match.group(1)), int(match.group(2)))
    return None


def build_message(day: date) -> str:
    try:
        rows = notion.get_deadlines(3)
    except notion.NotionError:
        rows = []

    lines = []
    for row in rows[:6]:
        title = row.get("Name", "Untitled")
        due = row.get(notion.due_property(), "")[:10]
        course = f"[{row['Course']}] " if row.get("Course") else ""
        flag = " (OVERDUE)" if due and due < day.isoformat() else ""
        lines.append(f"- {course}{title}: {due}{flag}")

    todos = todos_for(day)[:8]

    parts = []
    if lines:
        parts.append("Coming up:\n" + "\n".join(lines))
    if todos:
        parts.append("To-Do:\n" + "\n".join(f"- {t}" for t in todos))
    if not parts:
        return "No deadlines in the next 3 days. Open Study Agent and type 'plan'."
    return "\n\n".join(parts) + "\n\nOpen Study Agent and type 'plan'."


def send(title: str, message: str, at: datetime | None, priority: str | None = None,
         tags: str = "alarm_clock") -> None:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        sys.exit("NTFY_TOPIC is not set.")

    headers = {
        "Title": title,
        "Priority": priority or os.environ.get("NTFY_PRIORITY", "5"),  # 5 = max: loud
        "Tags": tags,
    }
    if at:
        headers["At"] = str(int(at.timestamp()))  # ntfy delivers it at this moment

    request = urllib.request.Request(
        f"{NTFY_SERVER}/{topic}", data=message.encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        response.read()


def evening(now: datetime, dry_run: bool) -> None:
    """Send the To-Do items that are still not ticked today."""
    left = todos_for(now.date())
    if not left:
        print("Everything on today's To-Do List is done. Nothing sent.")
        return
    title = f"Still not done today: {len(left)}"
    message = "\n".join(f"- {t}" for t in left[:10]) + "\n\nTick them in Notion or move them to tomorrow."
    print(f"{title}\n{message}")
    if not dry_run:
        send(title, message, None, priority="4", tags="hourglass")
        print("Sent to ntfy.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--now", action="store_true", help="send today's notification now")
    parser.add_argument("--evening", action="store_true", help="send today's unfinished items now")
    parser.add_argument("--dry-run", action="store_true", help="print only, send nothing")
    args = parser.parse_args()

    now = datetime.now(TIMEZONE)
    if args.evening:
        evening(now, args.dry_run)
        return
    day = now.date() if args.now else now.date() + timedelta(days=1)

    wake, source = find_wake_time(day)
    wake_at = datetime.combine(day, wake, tzinfo=TIMEZONE)
    title = f"Good morning! Wake up ({wake.strftime('%H:%M')})"
    message = build_message(day)
    deliver_at = None if args.now or wake_at <= now else wake_at

    print(f"Day: {day}  Wake-up: {wake.strftime('%H:%M')} ({source})")
    print(f"Delivery: {'now' if deliver_at is None else deliver_at.isoformat()}")
    print(f"{title}\n{message}")
    if not args.dry_run:
        send(title, message, deliver_at)
        print("Sent to ntfy.")

    # one notification per To-Do item that starts with a time
    for text in todos_for(day):
        at_time = item_time(text)
        if not at_time:
            continue
        at = datetime.combine(day, at_time, tzinfo=TIMEZONE)
        if at <= now:
            continue
        print(f"Timed: {at.strftime('%H:%M')}  {text}")
        if not args.dry_run:
            send("Time for:", text, at, priority="4", tags="bell")


if __name__ == "__main__":
    main()
