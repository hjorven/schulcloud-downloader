"""Macht aus den Texten von Aufgaben und Themen eigene HTML-Dateien, die mit heruntergeladen werden."""

from __future__ import annotations

import re
from datetime import datetime
from html import escape
from typing import Any

TASK_FILE = "Aufgabenstellung.html"
LESSON_FILE = "Thema.html"

_TAGS = re.compile(r"<[^>]*>")
# Die Seite wird später lokal geöffnet: Skripte aus dem Text dürfen dort nicht laufen.
_HEAD = (
    '<!doctype html>\n<html lang="de">\n<head>\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; img-src https: data:; "
    "style-src 'unsafe-inline'\">\n"
    "<title>{title}</title>\n"
    "<style>body{{font:16px/1.55 system-ui,sans-serif;max-width:760px;margin:2em auto;padding:0 1em}}"
    "img{{max-width:100%}}.meta{{color:#555}}h2{{margin-top:1.6em}}</style>\n</head>\n<body>\n"
)


def rich_text(value: Any) -> str:
    """Der Text kommt je nach Schnittstelle als Zeichenkette oder als {content, type}."""
    if isinstance(value, dict):
        value = value.get("content")
    return value if isinstance(value, str) else ""


def has_text(html: str) -> bool:
    return bool(_TAGS.sub("", html).replace("&nbsp;", " ").strip()) or "<img" in html


def format_date(stamp: Any) -> str:
    if not isinstance(stamp, str) or not stamp:
        return ""
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return stamp


def html_page(title: str, meta: list[str], body: str) -> bytes:
    parts = [_HEAD.format(title=escape(title)), f"<h1>{escape(title)}</h1>\n"]
    if meta:
        parts.append('<p class="meta">' + " · ".join(escape(m) for m in meta) + "</p>\n")
    parts.append(body)
    parts.append("\n</body>\n</html>\n")
    return "".join(parts).encode("utf-8")


def task_page(course: str, content: dict[str, Any]) -> bytes | None:
    """Seite mit der Aufgabenstellung. None, wenn die Aufgabe keinen Text hat."""
    text = rich_text(content.get("description"))
    if not has_text(text):
        return None
    meta = [f"Kurs: {course}"]
    if content.get("availableDate"):
        meta.append(f"Verfügbar ab: {format_date(content['availableDate'])}")
    if content.get("dueDate"):
        meta.append(f"Abgabe bis: {format_date(content['dueDate'])}")
    return html_page(content.get("name") or "Aufgabe", meta, text)


def lesson_page(course: str, title: str, lesson: dict[str, Any]) -> bytes | None:
    """Seite mit den Texten und Links eines Themas. None, wenn das Thema nichts davon enthält."""
    sections: list[str] = []
    for part in lesson.get("contents", []) or []:
        if part.get("hidden"):
            continue
        content = part.get("content") or {}
        heading = f"<h2>{escape(str(part['title']))}</h2>\n" if part.get("title") else ""
        text = rich_text(content.get("text"))
        url = content.get("url")
        if has_text(text):
            sections.append(heading + text)
        elif isinstance(url, str) and url.startswith(("http://", "https://")):
            label = part.get("title") or content.get("title") or url
            sections.append(heading + f'<p><a href="{escape(url)}">{escape(str(label))}</a></p>')
    links = []
    for material in lesson.get("materials", []) or []:
        url = material.get("url")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            links.append(f'<li><a href="{escape(url)}">{escape(str(material.get("title") or url))}</a></li>')
    if links:
        sections.append("<h2>Material</h2>\n<ul>\n" + "\n".join(links) + "\n</ul>")
    if not sections:
        return None
    return html_page(title, [f"Kurs: {course}"], "\n".join(sections))
