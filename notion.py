"""Minimal Notion API client (standard library only).

Reads two things from Notion:
- a deadlines database (homework, exams, projects with a due date)
- any page by title, e.g. a course syllabus with the weekly program

Setup: create an internal integration at https://www.notion.so/profile/integrations,
share the database and course pages with it, and put the token and database ID in .env.
"""

import json
import os
import re
import urllib.error
import urllib.request
from datetime import date, timedelta

API_URL = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"

DONE_STATUSES = {"done", "completed", "complete", "finished", "submitted", "cancelled"}


class NotionError(Exception):
    pass


def _request(method: str, path: str, body: dict | None = None) -> dict:
    token = os.environ.get("NOTION_TOKEN")
    if not token:
        raise NotionError("NOTION_TOKEN is not set. Add it to the .env file.")

    request = urllib.request.Request(
        API_URL + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise NotionError(f"Notion API error {error.code}: {detail}") from error


def property_value(prop: dict) -> str:
    """Turn any Notion property into a plain string."""
    kind = prop.get("type")
    value = prop.get(kind)
    if kind in ("title", "rich_text"):
        return "".join(part.get("plain_text", "") for part in value or [])
    if kind in ("select", "status"):
        return value["name"] if value else ""
    if kind == "multi_select":
        return ", ".join(option["name"] for option in value or [])
    if kind == "date":
        return value["start"] if value else ""
    if kind == "checkbox":
        return "done" if value else ""
    if kind == "number":
        return "" if value is None else str(value)
    if kind == "url":
        return value or ""
    return ""


def is_done(row: dict) -> bool:
    return any(v.strip().lower() in DONE_STATUSES for v in row.values())


def _database_id() -> str:
    database_id = os.environ.get("NOTION_DEADLINES_DB")
    if not database_id:
        raise NotionError("NOTION_DEADLINES_DB is not set. Add it to the .env file.")
    return database_id


def _query_database(body: dict, with_ids: bool = False) -> list[dict]:
    result = _request("POST", f"/databases/{_database_id()}/query", {**body, "page_size": 100})
    rows = []
    for page in result.get("results", []):
        row = {name: property_value(prop) for name, prop in page["properties"].items()}
        if with_ids:
            row["_id"] = page["id"]
        rows.append(row)
    return rows


def due_property() -> str:
    return os.environ.get("NOTION_DUE_PROPERTY", "Due")


def is_wake_row(row: dict) -> bool:
    """A row like 'Wake up 6AM' sets the wake-up time instead of being a task."""
    if row.get("Type", "").lower() == "wake up":
        return True
    title = row.get("Name") or next(iter(row.values()), "")
    return "wake" in title.lower()


def get_deadlines(days_ahead: int) -> list[dict]:
    """Unfinished tasks due within `days_ahead` days, including overdue ones."""
    limit = (date.today() + timedelta(days=days_ahead)).isoformat()
    rows = _query_database({
        "filter": {"property": due_property(), "date": {"on_or_before": limit}},
        "sorts": [{"property": due_property(), "direction": "ascending"}],
    })
    return [
        {k: v for k, v in row.items() if v}
        for row in rows
        if not is_done(row) and not is_wake_row(row)
    ]


def get_rows_on(day: date, with_ids: bool = False) -> list[dict]:
    """All rows whose due date is `day` (filtered locally to avoid time zone edge cases)."""
    rows = _query_database({
        "filter": {"and": [
            {"property": due_property(), "date": {"on_or_after": (day - timedelta(days=1)).isoformat()}},
            {"property": due_property(), "date": {"on_or_before": (day + timedelta(days=1)).isoformat()}},
        ]},
    }, with_ids=with_ids)
    return [row for row in rows if row.get(due_property(), "").startswith(day.isoformat())]


def _block_text(block: dict) -> str:
    kind = block["type"]
    content = block.get(kind, {})
    if kind == "table_row":
        return " | ".join(
            "".join(part["plain_text"] for part in cell) for cell in content["cells"]
        )
    text = "".join(part.get("plain_text", "") for part in content.get("rich_text", []))
    prefixes = {"heading_1": "# ", "heading_2": "## ", "heading_3": "### ",
                "bulleted_list_item": "- ", "numbered_list_item": "- ", "to_do": "- [ ] "}
    if kind == "to_do" and content.get("checked"):
        return "- [x] " + text
    return prefixes.get(kind, "") + text


def _children_text(block_id: str, depth: int = 0) -> list[str]:
    lines = []
    result = _request("GET", f"/blocks/{block_id}/children?page_size=100")
    for block in result.get("results", []):
        text = _block_text(block)
        if text:
            lines.append(text)
        if block.get("has_children") and depth < 2:
            lines.extend(_children_text(block["id"], depth + 1))
    return lines


def read_page(title: str) -> str:
    """Find a page by title and return its text (headings, lists, tables)."""
    result = _request(
        "POST",
        "/search",
        {"query": title, "filter": {"property": "object", "value": "page"}, "page_size": 5},
    )
    pages = result.get("results", [])
    if not pages:
        raise NotionError(f"No page found for '{title}'. Is it shared with the integration?")

    page = pages[0]
    page_title = next(
        (property_value(p) for p in page["properties"].values() if p["type"] == "title"),
        title,
    )
    return f"# {page_title}\n\n" + "\n".join(_children_text(page["id"]))


# ---------- writing ----------

TIMEZONE = os.environ.get("TIMEZONE", "Europe/Istanbul")


def _rich_text(text: str) -> list[dict]:
    """Notion limits one text object to 2000 characters."""
    return [{"type": "text", "text": {"content": text[i:i + 2000]}} for i in range(0, len(text), 2000)]


def _date(value: str) -> dict:
    """'2026-12-12' or '2026-12-12T23:59' -> Notion date (local time zone)."""
    value = value.strip()
    if "T" in value:
        return {"start": value[:16] + ":00", "time_zone": TIMEZONE}
    return {"start": value[:10]}


def build_properties(title: str | None = None, due: str | None = None, course: str | None = None,
                     kind: str | None = None, status: str | None = None,
                     notes: str | None = None) -> dict:
    props = {}
    if title:
        props["Name"] = {"title": _rich_text(title)}
    if due:
        props[due_property()] = {"date": _date(due)}
    if course:
        props["Course"] = {"select": {"name": course}}
    if kind:
        props["Type"] = {"select": {"name": kind}}
    if status:
        props["Status"] = {"select": {"name": status}}
    if notes:
        props["Notes"] = {"rich_text": _rich_text(notes)}
    return props


def add_row(**fields) -> str:
    fields.setdefault("status", "Not started")
    page = _request("POST", "/pages", {
        "parent": {"database_id": _database_id()},
        "properties": build_properties(**fields),
    })
    return page.get("url", "")


def update_row(page_id: str, **fields) -> None:
    _request("PATCH", f"/pages/{page_id}", {"properties": build_properties(**fields)})


def find_rows(text: str) -> list[dict]:
    """Rows whose title contains `text` (case-insensitive in Notion)."""
    return _query_database(
        {"filter": {"property": "Name", "title": {"contains": text}}}, with_ids=True
    )


CODE_LANGUAGES = {"java", "python", "c", "c++", "c#", "javascript", "typescript", "sql",
                  "bash", "shell", "json", "html", "css", "racket", "scheme", "markdown"}


def _code_language(tag: str) -> str:
    tag = {"cpp": "c++", "cs": "c#", "js": "javascript", "ts": "typescript", "py": "python",
           "sh": "shell"}.get(tag.strip().lower(), tag.strip().lower())
    return tag if tag in CODE_LANGUAGES else "plain text"


def markdown_to_blocks(markdown: str) -> list[dict]:
    """Small Markdown -> Notion blocks converter (headings, lists, code, paragraphs)."""
    blocks, code, language = [], None, "plain text"
    for line in markdown.splitlines():
        if line.strip().startswith("```"):
            if code is None:
                code, language = [], _code_language(line.strip()[3:])
            else:
                blocks.append({"type": "code", "code": {
                    "rich_text": _rich_text("\n".join(code)), "language": language}})
                code = None
            continue
        if code is not None:
            code.append(line)
            continue
        stripped = line.strip()
        if not stripped:
            continue
        for prefix, kind in (("### ", "heading_3"), ("## ", "heading_2"), ("# ", "heading_1"),
                             ("- ", "bulleted_list_item"), ("* ", "bulleted_list_item")):
            if stripped.startswith(prefix):
                blocks.append({"type": kind, kind: {"rich_text": _rich_text(stripped[len(prefix):])}})
                break
        else:
            numbered = re.match(r"\d+[.)]\s+(.*)", stripped)
            if numbered:
                text = numbered.group(1)
                blocks.append({"type": "numbered_list_item", "numbered_list_item": {"rich_text": _rich_text(text)}})
            else:
                blocks.append({"type": "paragraph", "paragraph": {"rich_text": _rich_text(stripped)}})
    if code is not None:  # unclosed code block
        blocks.append({"type": "code", "code": {"rich_text": _rich_text("\n".join(code)), "language": language}})
    return blocks


def create_notes_page(title: str, markdown: str) -> str:
    parent = os.environ.get("NOTION_NOTES_PAGE")
    if not parent:
        raise NotionError("NOTION_NOTES_PAGE is not set. Add the ID of a Notion page for notes to .env.")
    blocks = markdown_to_blocks(markdown)
    page = _request("POST", "/pages", {
        "parent": {"page_id": parent},
        "properties": {"title": {"title": _rich_text(title)}},
        "children": blocks[:100],  # Notion accepts 100 blocks per request
    })
    for start in range(100, len(blocks), 100):
        _request("PATCH", f"/blocks/{page['id']}/children", {"children": blocks[start:start + 100]})
    return page.get("url", "")


def archive_row(page_id: str) -> None:
    """Delete a deadline row. Notion moves it to Trash (restorable for 30 days)."""
    _request("PATCH", f"/pages/{page_id}", {"archived": True})


# ---------- To-Do List page (daily plans) ----------

def _page_title(page: dict) -> str:
    return next((property_value(p) for p in page["properties"].values() if p["type"] == "title"), "")


def todo_page_id() -> str:
    """ID of the To-Do List page: NOTION_TODO_PAGE can be a page ID or a title."""
    return find_page(os.environ.get("NOTION_TODO_PAGE") or "To-Do List")["id"]


def _all_children(block_id: str) -> list[dict]:
    blocks, cursor = [], None
    while True:
        query = f"?page_size=100&start_cursor={cursor}" if cursor else "?page_size=100"
        result = _request("GET", f"/blocks/{block_id}/children{query}")
        blocks.extend(result.get("results", []))
        if not result.get("has_more"):
            return blocks
        cursor = result["next_cursor"]


def _plain(block: dict) -> str:
    content = block.get(block["type"], {})
    return "".join(part.get("plain_text", "") for part in content.get("rich_text", []))


def get_todos() -> list[dict]:
    """Top-level to-do items on the To-Do List page, with the heading above each."""
    items, section = [], ""
    for block in _all_children(todo_page_id()):
        kind = block["type"]
        if kind.startswith("heading_"):
            section = _plain(block)
        elif kind == "to_do":
            items.append({
                "id": block["id"], "text": _plain(block),
                "checked": block["to_do"].get("checked", False), "section": section,
            })
    return items


def add_todos(items: list[str], heading: str | None = None) -> int:
    """Append to-do items (optionally under a new heading) to the To-Do List page."""
    children = []
    if heading:
        children.append({"type": "heading_3", "heading_3": {"rich_text": _rich_text(heading)}})
    children += [
        {"type": "to_do", "to_do": {"rich_text": _rich_text(text), "checked": False}}
        for text in items
    ]
    page_id = todo_page_id()
    for start in range(0, len(children), 100):
        _request("PATCH", f"/blocks/{page_id}/children", {"children": children[start:start + 100]})
    return len(items)


def set_todo_checked(block_id: str, checked: bool) -> None:
    _request("PATCH", f"/blocks/{block_id}", {"to_do": {"checked": checked}})


def delete_block(block_id: str) -> None:
    """Remove a block from its page (it can be restored with Undo / page history)."""
    _request("DELETE", f"/blocks/{block_id}")


# ---------- folders: pages inside pages, created by the agent ----------

def find_page(title: str) -> dict:
    """A page shared with the integration, by title (exact match preferred). Returns {id, title, url}."""
    title = title.strip()
    if re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F-]{36}", title):
        page = _request("GET", f"/pages/{title}")
        return {"id": page["id"], "title": _page_title(page), "url": page.get("url", "")}
    result = _request("POST", "/search", {
        "query": title, "filter": {"property": "object", "value": "page"}, "page_size": 20,
    })
    pages = [p for p in result.get("results", []) if not p.get("archived") and not p.get("in_trash")]
    exact = [p for p in pages if _page_title(p).strip().lower() == title.lower()]
    page = (exact or pages or [None])[0]
    if page is None:
        raise NotionError(f"No page named '{title}'. Create it first, or share it with the integration.")
    return {"id": page["id"], "title": _page_title(page), "url": page.get("url", "")}


def root_page() -> dict:
    """The top folder the agent works in (NOTION_ROOT_PAGE: title or ID, default 'Study Agent')."""
    name = (os.environ.get("NOTION_ROOT_PAGE") or "Study Agent").strip()
    try:
        return find_page(name)
    except NotionError as error:
        raise NotionError(
            f"The root page '{name}' was not found. In Notion, create a page called '{name}', "
            "open its ••• menu → Connections → add the Study-Agent connection."
        ) from error


def child_pages(page_id: str) -> list[dict]:
    """Sub-pages ("folders") directly inside a page."""
    return [
        {"id": b["id"], "title": b["child_page"]["title"]}
        for b in _all_children(page_id) if b["type"] == "child_page"
    ]


def create_page(title: str, parent_title: str | None = None, icon: str | None = None) -> tuple[dict, bool]:
    """Create a sub-page under `parent_title` (default: root). Reuses an existing one with the
    same title. Returns (page, created)."""
    parent = find_page(parent_title) if parent_title else root_page()
    for child in child_pages(parent["id"]):
        if child["title"].strip().lower() == title.strip().lower():
            return {"id": child["id"], "title": child["title"], "url": ""}, False
    body = {
        "parent": {"page_id": parent["id"]},
        "properties": {"title": {"title": _rich_text(title)}},
    }
    if icon:
        body["icon"] = {"type": "emoji", "emoji": icon}
    page = _request("POST", "/pages", body)
    return {"id": page["id"], "title": title, "url": page.get("url", "")}, True


STYLES = {"todo": "to_do", "bullet": "bulleted_list_item", "numbered": "numbered_list_item",
          "text": "paragraph"}


def append_items(page_id: str, items: list[str], style: str = "todo",
                 heading: str | None = None) -> int:
    """Add lines to a page as checkboxes, bullets, numbers, plain text, or Markdown."""
    if style == "markdown":
        children = markdown_to_blocks("\n".join(items))
    else:
        kind = STYLES.get(style)
        if not kind:
            raise NotionError(f"Unknown style '{style}'. Use todo, bullet, numbered, text or markdown.")
        children = [{"type": kind, kind: {"rich_text": _rich_text(text)}} for text in items]
        if kind == "to_do":
            for block in children:
                block["to_do"]["checked"] = False
    if heading:
        children.insert(0, {"type": "heading_3", "heading_3": {"rich_text": _rich_text(heading)}})
    for start in range(0, len(children), 100):
        _request("PATCH", f"/blocks/{page_id}/children", {"children": children[start:start + 100]})
    return len(children) - (1 if heading else 0)


def page_items(page_id: str) -> list[dict]:
    """Checkbox, list and text lines on a page, with ids (for ticking or deleting)."""
    items, section = [], ""
    for block in _all_children(page_id):
        kind = block["type"]
        if kind.startswith("heading_"):
            section = _plain(block)
        elif kind in ("to_do", "bulleted_list_item", "numbered_list_item", "paragraph"):
            text = _plain(block)
            if text:
                items.append({"id": block["id"], "kind": kind, "text": text, "section": section,
                              "checked": block[kind].get("checked") if kind == "to_do" else None})
    return items
