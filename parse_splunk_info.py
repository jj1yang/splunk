#!/usr/bin/env python3
"""Extract Splunk roles and health from XML or a curl verbose transcript."""

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


SENSITIVE_HEADER = re.compile(
    r"^(?P<prefix>[ \t]*(?:[<>][ \t]*)?"
    r"(?:authorization|proxy-authorization|cookie|set-cookie|"
    r"x-api-key|api-key|x-auth-token)[ \t]*:)[^\r\n]*",
    re.IGNORECASE | re.MULTILINE,
)


def redact_headers(text):
    """Redact common credential headers, including folded continuation lines."""
    output = []
    sensitive = False
    for line in text.splitlines(keepends=True):
        match = SENSITIVE_HEADER.match(line)
        ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        if match:
            output.append(match.group("prefix") + " [REDACTED]" + ending)
            sensitive = True
        elif sensitive and re.match(r"^(?:[<>] )?[ \t]+\S", line):
            output.append("[REDACTED continuation]" + ending)
        else:
            output.append(line)
            sensitive = False
    return "".join(output)


def extract_info(text):
    """Ignore curl diagnostics surrounding the Atom XML feed."""
    start = re.search(r"<(?P<tag>(?:[\w.-]+:)?feed)(?=[\s>])", text)
    if start is None:
        raise ValueError("No XML feed found in input.")
    end = re.search(r"</" + re.escape(start.group("tag")) + r"\s*>", text[start.start():])
    if end is None:
        raise ValueError("Incomplete XML feed.")
    root = ET.fromstring(text[start.start():start.start() + end.end()])
    namespaces = {"s": "http://dev.splunk.com/ns/rest"}
    roles = root.find(".//s:key[@name='server_roles']", namespaces)
    health = root.find(".//s:key[@name='health_info']", namespaces)
    if roles is None or health is None:
        raise ValueError("XML is missing server_roles or health_info.")
    return {
        "server_roles": [
            (item.text or "").strip()
            for item in roles.findall("s:list/s:item", namespaces)
        ],
        "health_status": (health.text or "").strip(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", help="Input file (default: stdin).")
    parser.add_argument(
        "--show-redacted",
        action="store_true",
        help="Also print the header-redacted transcript to stderr. "
        "Body content and hostnames are not redacted.",
    )
    args = parser.parse_args()
    try:
        text = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
        sanitized = redact_headers(text)
        result = extract_info(sanitized)
    except (OSError, UnicodeError, ValueError, ET.ParseError):
        # Do not echo input, filenames, or parser fragments that may contain secrets.
        print("Error: unable to read input or extract a complete Splunk server-info feed.", file=sys.stderr)
        return 1
    if args.show_redacted:
        print(sanitized, file=sys.stderr, end="" if sanitized.endswith("\n") else "\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
