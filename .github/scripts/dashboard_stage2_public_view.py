#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Apply the fork's presentation choices to the published Stage 2 index only."""

from html import escape
from html.parser import HTMLParser
from pathlib import Path
import re
import sys


PRIVATE_PIPELINE = re.compile(
    r"https://gitlab\.thales-invia\.fr/riscv-ci/cva6-github/-/pipelines/([1-9][0-9]*)/?"
)
PUBLIC_REPORT = "https://riscv-ci.pages.thales-invia.fr/cva6-dashboard/#r="


class PublicIndex(HTMLParser):
    """Locate edits in the original HTML without reserializing tables or inline SVG."""

    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.lines = [0] + [m.end() for m in re.finditer("\n", source)]
        self.stack = []
        self.edits = []

    def source_offset(self):
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag not in ("section", "article", "a"):
            return
        attrs = dict(attrs)
        start = self.source_offset()
        role = None
        if tag == "section" and attrs.get("aria-label", "").lower() == "reference and exclusions":
            role = "omit"
        elif tag == "article" and attrs.get("id") == "thales":
            role = "reference"
        elif tag == "a":
            href = attrs.get("href") or ""
            in_card = any(r == "reference" for _, r, _ in self.stack)
            if href == "#thales-details" and in_card:
                role = "omit"
            elif href in ("#exclusions", "#thales-details"):
                # The matrix glyph and its reason must survive the removal of its destination.
                role = "span"
                kept = "".join(
                    f' {key}="{escape(value or "", quote=True)}"'
                    for key, value in attrs.items() if key != "href"
                )
                self.edits.append((start, start + len(self.get_starttag_text()), f"<span{kept}>"))
            elif in_card:
                match = PRIVATE_PIPELINE.fullmatch(href)
                if match:
                    raw = self.get_starttag_text()
                    public_tag = raw.replace(href, PUBLIC_REPORT + match[1])
                    self.edits.append((start, start + len(raw), public_tag))
        self.stack.append((tag, role, start))

    def handle_endtag(self, tag):
        if tag not in ("section", "article", "a"):
            return
        if not self.stack or self.stack[-1][0] != tag:
            raise ValueError(f"Unbalanced {tag} in Stage 2 index")
        _, role, start = self.stack.pop()
        if role == "omit":
            self.edits.append((start, self.source.index(">", self.source_offset()) + 1, ""))
        elif role == "span":
            end = self.source_offset()
            self.edits.append((end, self.source.index(">", end) + 1, "</span>"))


def public_view(source):
    parser = PublicIndex(source)
    parser.feed(source)
    parser.close()
    if parser.stack:
        raise ValueError("Unclosed section, article or link in Stage 2 index")
    parts, end = [], 0
    for start, stop, replacement in sorted(parser.edits):
        if start >= end:  # Skip edits inside an already omitted section.
            parts.extend((source[end:start], replacement))
            end = stop
    return "".join(parts) + source[end:]


if __name__ == "__main__":
    index = Path(sys.argv[1])
    index.write_text(public_view(index.read_text(encoding="utf-8")), encoding="utf-8")
