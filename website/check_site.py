#!/usr/bin/env python3
"""Check local links, assets and fragments in the generated documentation."""

from html.parser import HTMLParser
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit

SITE = Path(__file__).resolve().parent / "site"


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids: set[str] = set()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if values.get("id"):
            self.ids.add(values["id"])
        if tag == "a" and values.get("name"):
            self.ids.add(values["name"])
        attribute = {"a": "href", "img": "src", "script": "src", "link": "href"}.get(tag)
        if attribute and values.get(attribute):
            self.links.append(values[attribute])


def check() -> int:
    if not (SITE / ".dpane-generated-site").is_file():
        print(f"生成済みサイトがありません: {SITE}", file=sys.stderr)
        return 1
    pages: dict[Path, Page] = {}
    for file in SITE.rglob("*.html"):
        page = Page()
        page.feed(file.read_text(encoding="utf-8"))
        pages[file.resolve()] = page
    errors = []
    checked = 0
    for file, page in pages.items():
        for link in page.links:
            parsed = urlsplit(link)
            if parsed.scheme or parsed.netloc:
                continue
            target_path = unquote(parsed.path)
            if target_path.startswith("/"):
                target = SITE / target_path.lstrip("/")
            else:
                target = file.parent / target_path if target_path else file
            target = target.resolve()
            try:
                target.relative_to(SITE.resolve())
            except ValueError:
                errors.append(f"{file.relative_to(SITE)}: サイト外: {link}")
                continue
            if target.is_dir():
                target = target / "index.html"
            if not target.is_file():
                errors.append(f"{file.relative_to(SITE)}: リンク先なし: {link}")
                continue
            if parsed.fragment and target in pages and unquote(parsed.fragment) not in pages[target].ids:
                errors.append(f"{file.relative_to(SITE)}: 見出しなし: {link}")
            checked += 1
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"内部リンク確認: {len(pages)}ページ、{checked}件 OK")
    return 0


if __name__ == "__main__":
    sys.exit(check())
