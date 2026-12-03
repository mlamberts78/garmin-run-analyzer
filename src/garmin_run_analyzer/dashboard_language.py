from __future__ import annotations

import json
import re
from contextvars import ContextVar
from functools import lru_cache
from html import escape, unescape
from html.parser import HTMLParser
from http.cookies import CookieError, SimpleCookie
from importlib.resources import files
from urllib.parse import parse_qsl, urlencode, urlsplit

COOKIE_NAME = "gra_language"
language: ContextVar[str] = ContextVar("dashboard_language", default="nl")
request_path: ContextVar[str] = ContextVar("dashboard_request_path", default="/")
LANGUAGES = {"nl", "en"}
PLACEHOLDER = re.compile(r"\{(\d+)\}")
ATTRIBUTES = re.compile(r"""(\b(?:aria-label|data-label|data-confirm|placeholder)=)(["'])(.*?)\2""")
VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "source",
        "track",
        "wbr",
    }
)
VERBATIM_TAGS = frozenset({"code", "pre", "script", "style", "textarea"})


def select_language(path: str, cookies: str, *, get: bool) -> tuple[str, str | None]:
    try:
        selected = dict(parse_qsl(urlsplit(path).query)).get("lang") if get else None
    except ValueError:
        selected = None
    if selected is not None and selected in LANGUAGES:
        return selected, selected
    try:
        preference = SimpleCookie(cookies).get(COOKIE_NAME)
    except CookieError:
        preference = None
    return (preference.value if preference and preference.value in LANGUAGES else "nl"), None


def language_url(selected: str) -> str:
    try:
        route = urlsplit(request_path.get())
    except ValueError:
        return f"/?lang={selected}"
    path = route.path
    if not re.fullmatch(r"/[A-Za-z0-9._/-]*", path) or path.startswith("//"):
        path = "/"
    query = [
        (key, value)
        for key, value in parse_qsl(route.query, keep_blank_values=True)
        if key != "lang"
    ]
    return f"{path}?{urlencode([*query, ('lang', selected)])}"


@lru_cache(maxsize=1)
def english_catalog() -> tuple[dict[str, str], list[tuple[str, re.Pattern[str], str]]]:
    messages = json.loads(
        files(__package__).joinpath("dashboard.en.json").read_text(encoding="utf-8")
    )
    exact = {}
    patterns = []
    for source, target in messages.items():
        parts = PLACEHOLDER.split(source)
        if len(parts) == 1:
            exact[source] = target
            continue
        anchor = max(parts[::2], key=len)
        if not anchor:
            continue
        pattern = "".join(
            rf"(?P<v{part}>.+?)" if index % 2 else re.escape(part)
            for index, part in enumerate(parts)
        )
        patterns.append((anchor, re.compile(pattern), target))
    return exact, patterns


def interpolate(target: str, values: re.Match[str], exact: dict[str, str]) -> str:
    def replacement(placeholder: re.Match[str]) -> str:
        value = values[f"v{placeholder[1]}"]
        return exact.get(value, value)

    return PLACEHOLDER.sub(replacement, target)


def translate(value: str) -> str:
    if language.get() == "nl" or not value.strip():
        return value
    key = " ".join(value.split())
    exact, patterns = english_catalog()
    result = exact.get(key)
    if result is None and len(key) <= 800:
        for anchor, pattern, target in patterns:
            if anchor not in key:
                continue
            match = pattern.fullmatch(key)
            if match:
                result = interpolate(target, match, exact)
                break
    if result is None:
        return value
    return value[: len(value) - len(value.lstrip())] + result + value[len(value.rstrip()) :]


class DashboardTranslation(HTMLParser):
    """Translate UI text and labels while preserving markup and athlete-authored content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.output: list[str] = []
        self.pending: list[str] = []
        self.tags: list[tuple[str, bool]] = []

    def flush_text(self) -> None:
        if not self.pending:
            return
        raw = "".join(self.pending)
        self.pending.clear()
        decoded = unescape(raw)
        translated = decoded if self.tags and self.tags[-1][1] else translate(decoded)
        self.output.append(raw if decoded == translated else escape(translated, quote=False))

    def start_tag(self, tag: str, attrs: list[tuple[str, str | None]], *, closed: bool) -> None:
        self.flush_text()
        protected = (
            tag in VERBATIM_TAGS
            or ("translate", "no") in attrs
            or bool(self.tags and self.tags[-1][1])
        )
        markup = self.get_starttag_text() or ""
        if not protected:

            def attribute(match: re.Match[str]) -> str:
                original = unescape(match[3])
                translated = translate(original)
                if translated == original:
                    return match[0]
                return f"{match[1]}{match[2]}{escape(translated)}{match[2]}"

            markup = ATTRIBUTES.sub(attribute, markup)
        self.output.append(markup)
        if not closed and tag not in VOID_TAGS:
            self.tags.append((tag, protected))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.start_tag(tag, attrs, closed=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.start_tag(tag, attrs, closed=True)

    def handle_endtag(self, tag: str) -> None:
        self.flush_text()
        for index in reversed(range(len(self.tags))):
            if self.tags[index][0] == tag:
                del self.tags[index:]
                break
        self.output.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self.pending.append(data)

    def handle_entityref(self, name: str) -> None:
        self.pending.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.pending.append(f"&#{name};")

    def handle_decl(self, decl: str) -> None:
        self.flush_text()
        self.output.append(f"<!{decl}>")

    def handle_comment(self, data: str) -> None:
        self.flush_text()
        self.output.append(f"<!--{data}-->")


def translate_page(body: str) -> str:
    if language.get() == "nl":
        return body
    parser = DashboardTranslation()
    parser.feed(body)
    parser.close()
    parser.flush_text()
    return "".join(parser.output)
