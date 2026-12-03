#!/usr/bin/env python3
"""Check numeric replies and extract HTML without invoking a model or renderer."""

import argparse
import json
import os
from pathlib import Path
import re
from html.parser import HTMLParser


def check_numbers(text, expected, lower=1, upper=355):
    """Validate a whole reply without repairing or truncating its numeric sequence."""
    if expected < 1 or lower > upper:
        raise ValueError("Expected count must be positive and lower must not exceed upper")
    body = text.strip()
    fence = re.fullmatch(
        r"```(?:text|numbers|plaintext)?[ \t]*\r?\n(.*?)\r?\n```", body, re.S | re.I
    )
    if fence:
        body = fence.group(1)
    values = [int(value) for value in re.findall(r"-?[0-9]+", body)]
    errors = []
    if not re.fullmatch(r"[0-9,\s]+", body):
        errors.append("ambiguous_format")
    if any(value < 0 for value in values):
        errors.append("negative_number")
    if len(values) != expected:
        errors.append("count_mismatch")
    outside = sum(not lower <= value <= upper for value in values)
    if outside:
        errors.append("out_of_range")
    return {
        "valid": not errors,
        "expected_count": expected,
        "count": len(values),
        "lower": lower,
        "upper": upper,
        "minimum": min(values) if values else None,
        "maximum": max(values) if values else None,
        "out_of_range_count": outside,
        "errors": errors,
    }


class _DocumentBoundary(HTMLParser):
    """Observe explicit document tags while ignoring tag-like script text."""

    def __init__(self):
        """Initialize parser state without executing document content."""
        super().__init__()
        self.opened = 0
        self.closed = 0

    def handle_starttag(self, tag, attrs):
        """Count actual HTML root starts rather than matching script strings."""
        if tag == "html":
            self.opened += 1

    def handle_endtag(self, tag):
        """Count explicit HTML root endings."""
        if tag == "html":
            self.closed += 1


def _complete_html(source):
    """Require one explicit HTML document boundary; this is not a syntax repairer."""
    if not re.match(r"\A\s*\ufeff?\s*(?:<!doctype\s+html\b[^>]*>\s*)?<html\b", source, re.I):
        return False
    if not re.search(r"</html>\s*\Z", source, re.I):
        return False
    parser = _DocumentBoundary()
    parser.feed(source)
    parser.close()
    return parser.opened == 1 and parser.closed == 1


def extract_html(text):
    """Return complete direct/explicit HTML candidates in order, without edits."""
    if _complete_html(text):
        return [text]
    blocks = re.finditer(
        r"^[ \t]*```html[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*(?:\r?\n|\Z)",
        text,
        re.M | re.S | re.I,
    )
    return [match.group(1) for match in blocks if _complete_html(match.group(1))]


def main(argv=None):
    """Run an offline subcommand and return a machine-readable outcome."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check-numbers", help="Validate a complete numeric reply")
    check.add_argument("--reply", type=Path, required=True)
    check.add_argument("--expected", type=int, required=True)
    check.add_argument("--lower", type=int, default=1)
    check.add_argument("--upper", type=int, default=355)
    extract = commands.add_parser("extract-html", help="Save HTML without opening or executing it")
    extract.add_argument("--reply", type=Path, required=True)
    extract.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        with args.reply.open("r", encoding="utf-8", newline="") as source:
            text = source.read()
        if args.command == "check-numbers":
            result = check_numbers(text, args.expected, args.lower, args.upper)
            code = 0 if result["valid"] else 2
        else:
            candidates = extract_html(text)
            paths = []
            if candidates:
                # A fresh directory and exclusive files prevent overwriting prior evidence.
                args.out_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
                for index, source in enumerate(candidates, 1):
                    path = args.out_dir / f"candidate-{index}.html"
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8", newline="") as output:
                        output.write(source)
                    paths.append(str(path.absolute()))
            result = {
                "status": "no_html" if not candidates else "needs_selection" if len(candidates) > 1 else "extracted",
                "candidate_count": len(candidates),
                "paths": paths,
                "executed": False,
            }
            code = 0 if candidates else 2
    except (OSError, ValueError) as error:
        result = {"status": "error", "error": str(error)}
        code = 2
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
