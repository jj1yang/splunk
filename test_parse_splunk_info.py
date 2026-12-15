"""Run with: python3 -B -m unittest -v test_parse_splunk_info."""

import contextlib
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from parse_splunk_info import extract_info, main, redact_headers


ROLES = ["cluster_search_head", "search_head", "kv_store", "shc_captain"]
XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:s="http://dev.splunk.com/ns/rest">
  <entry><content type="text/xml"><s:dict>
    <s:key name="health_info">green</s:key>
    <s:key name="server_roles"><s:list>
      <s:item>cluster_search_head</s:item>
      <s:item>search_head</s:item>
      <s:item>kv_store</s:item>
      <s:item>shc_captain</s:item>
    </s:list></s:key>
  </s:dict></content></entry>
</feed>"""
EXPECTED = {"server_roles": ROLES, "health_status": "green"}
TRANSCRIPT = (
    "* Connected to example.invalid port 8089\n"
    "> GET /services/server/info HTTP/1.1\n"
    "> Authorization: Basic synthetic-credential\n"
    "< HTTP/1.1 200 OK\n"
    "< Set-Cookie: synthetic-cookie\n\n"
    + XML
    + "\n* Connection left intact\n"
)


class ExtractInfoTests(unittest.TestCase):
    def test_raw_xml(self):
        self.assertEqual(extract_info(XML), EXPECTED)

    def test_curl_transcript(self):
        self.assertEqual(extract_info(TRANSCRIPT), EXPECTED)

    def test_prefixed_atom_feed(self):
        xml = XML.replace(
            '<feed xmlns=', '<atom:feed xmlns:atom='
        ).replace("</feed>", "</atom:feed>")
        self.assertEqual(extract_info(xml), EXPECTED)

    def test_alternate_splunk_namespace_prefix(self):
        xml = (
            XML.replace("xmlns:s=", "xmlns:rest=")
            .replace("<s:", "<rest:")
            .replace("</s:", "</rest:")
        )
        self.assertEqual(extract_info(xml), EXPECTED)

    def test_whitespace_is_stripped(self):
        xml = XML.replace(">green<", "> \n green \t <")
        xml = xml.replace(">search_head<", "> search_head \n<")
        self.assertEqual(extract_info(xml), EXPECTED)

    def test_empty_role_list(self):
        xml = XML.replace(
            XML[XML.index("<s:list>"):XML.index("</s:list>") + len("</s:list>")],
            "<s:list/>",
        )
        self.assertEqual(
            extract_info(xml), {"server_roles": [], "health_status": "green"}
        )

    def test_missing_feed(self):
        for text in ("", "curl: connection failed", "<feedback></feedback>"):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ValueError, "No XML feed"):
                    extract_info(text)

    def test_incomplete_feed(self):
        with self.assertRaisesRegex(ValueError, "Incomplete XML feed"):
            extract_info(XML.replace("</feed>", ""))

    def test_malformed_xml(self):
        with self.assertRaises(ET.ParseError):
            extract_info(XML.replace("</s:dict>", "</s:list>"))

    def test_missing_required_fields(self):
        for field in ("health_info", "server_roles"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, "missing"):
                    extract_info(XML.replace(f'name="{field}"', 'name="other"'))


class RedactHeadersTests(unittest.TestCase):
    def test_all_supported_headers_and_curl_prefixes(self):
        headers = (
            "Authorization", "Proxy-Authorization", "Cookie", "Set-Cookie",
            "X-Api-Key", "Api-Key", "X-Auth-Token",
        )
        for header in headers:
            for prefix in ("", "> ", "< ", "  "):
                with self.subTest(header=header, prefix=prefix):
                    text = f"{prefix}{header}: synthetic-secret\n"
                    self.assertEqual(
                        redact_headers(text), f"{prefix}{header}: [REDACTED]\n"
                    )

    def test_case_insensitivity_and_header_whitespace(self):
        self.assertEqual(
            redact_headers("> aUtHoRiZaTiOn \t:\tBearer synthetic-token\n"),
            "> aUtHoRiZaTiOn \t: [REDACTED]\n",
        )

    def test_line_endings_are_preserved(self):
        for ending in ("\n", "\r\n", ""):
            with self.subTest(ending=repr(ending)):
                self.assertEqual(
                    redact_headers("Cookie: synthetic-cookie" + ending),
                    "Cookie: [REDACTED]" + ending,
                )

    def test_folded_sensitive_headers(self):
        for prefix in ("", "> ", "< "):
            with self.subTest(prefix=prefix):
                text = (
                    f"{prefix}Authorization: synthetic-first\n"
                    f"{prefix} synthetic-second\n"
                    f"{prefix}\tsynthetic-third\n"
                    f"{prefix}Accept: */*\n"
                )
                self.assertEqual(
                    redact_headers(text),
                    f"{prefix}Authorization: [REDACTED]\n"
                    "[REDACTED continuation]\n"
                    "[REDACTED continuation]\n"
                    f"{prefix}Accept: */*\n",
                )

    def test_blank_line_ends_header_continuation(self):
        text = "Cookie: synthetic-cookie\n\n  body text\n"
        self.assertEqual(
            redact_headers(text), "Cookie: [REDACTED]\n\n  body text\n"
        )

    def test_unrelated_headers_and_xml_are_unchanged(self):
        text = "Content-Type: text/xml\nX-Authorization-Info: public\n\n" + XML
        self.assertEqual(redact_headers(text), text)

    def test_empty_input(self):
        self.assertEqual(redact_headers(""), "")

    def test_redacted_transcript_is_still_parseable(self):
        sanitized = redact_headers(TRANSCRIPT)
        self.assertNotIn("synthetic-credential", sanitized)
        self.assertNotIn("synthetic-cookie", sanitized)
        self.assertEqual(extract_info(sanitized), EXPECTED)


class CommandLineTests(unittest.TestCase):
    def run_main(self, args=(), text=""):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("sys.argv", ["parse_splunk_info.py", *args]),
            patch("sys.stdin", io.StringIO(text)),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            status = main()
        return status, stdout.getvalue(), stderr.getvalue()

    def test_stdin_outputs_only_json_by_default(self):
        status, stdout, stderr = self.run_main(text=TRANSCRIPT)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(stdout), EXPECTED)
        self.assertEqual(stderr, "")

    def test_show_redacted_keeps_transcript_on_stderr(self):
        status, stdout, stderr = self.run_main(
            ["--show-redacted"], TRANSCRIPT
        )
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(stdout), EXPECTED)
        self.assertEqual(stderr, redact_headers(TRANSCRIPT))
        self.assertNotIn("synthetic-credential", stdout + stderr)
        self.assertNotIn("synthetic-cookie", stdout + stderr)

    def test_read_file_without_modifying_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "transcript.txt"
            path.write_text(TRANSCRIPT, encoding="utf-8")
            status, stdout, stderr = self.run_main([str(path)])
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(stdout), EXPECTED)
            self.assertEqual(stderr, "")
            self.assertEqual(path.read_text(encoding="utf-8"), TRANSCRIPT)

    def test_invalid_input_does_not_leak_content(self):
        for text in (
            "Authorization: synthetic-secret\nnot XML",
            "<feed>",
            "<feed><synthetic-secret></feed>",
            "<feed></feed>",
        ):
            with self.subTest(text=text):
                status, stdout, stderr = self.run_main(
                    ["--show-redacted"], text
                )
                self.assertEqual(status, 1)
                self.assertEqual(stdout, "")
                self.assertTrue(stderr.startswith("Error:"))
                self.assertNotIn("synthetic-secret", stderr)

    def test_missing_file_does_not_leak_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic-private-filename"
            status, stdout, stderr = self.run_main([str(path)])
        self.assertEqual(status, 1)
        self.assertEqual(stdout, "")
        self.assertNotIn(str(path), stderr)


if __name__ == "__main__":
    unittest.main()
