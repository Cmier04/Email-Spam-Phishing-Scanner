import base64
import csv
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts.export_gmail_evaluation import (
    CSV_COLUMNS,
    ExportError,
    build_argument_parser,
    collect_messages,
    run,
    write_csv,
)


def encode_body(value):
    return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def gmail_message(message_id, subject=None, body=None, mime_type="text/plain"):
    headers = [] if subject is None else [{"name": "Subject", "value": subject}]
    payload = {"headers": headers, "mimeType": mime_type, "body": {}}
    if body is not None:
        payload["body"]["data"] = encode_body(body)
    return {"id": message_id, "payload": payload}


class FakeRequest:
    def __init__(self, response):
        self.response = response

    def execute(self):
        return self.response


class FakeMessages:
    def __init__(self, pages, messages):
        self.pages = pages
        self.messages = messages
        self.list_calls = []
        self.get_calls = []

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        page_token = kwargs.get("pageToken")
        return FakeRequest(self.pages.get(page_token, {"messages": []}))

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        return FakeRequest(self.messages[kwargs["id"]])


class FakeUsers:
    def __init__(self, messages_resource):
        self.messages_resource = messages_resource

    def messages(self):
        return self.messages_resource


class FakeGmailService:
    def __init__(self, pages, messages):
        self.messages_resource = FakeMessages(pages, messages)
        self.users_resource = FakeUsers(self.messages_resource)

    def users(self):
        return self.users_resource


class GmailEvaluationExportTests(unittest.TestCase):
    def test_csv_preserves_column_order_multiline_body_commas_and_unicode(self):
        rows = [
            {
                "subject": "Café, receipt ☕",
                "body": "First line, with comma\nSecond line — naïve",
                "label": "",
                "category": "",
                "source": "gmail_test",
            }
        ]

        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "evaluation.csv"
            write_csv(output, rows, CSV_COLUMNS)

            raw = output.read_text(encoding="utf-8")
            with output.open(encoding="utf-8", newline="") as csv_file:
                parsed_rows = list(csv.DictReader(csv_file))

        self.assertEqual(raw.splitlines()[0], "subject,body,label,category,source")
        self.assertIn('"Café, receipt ☕"', raw)
        self.assertIn('"First line, with comma\nSecond line — naïve"', raw)
        self.assertEqual(parsed_rows, rows)

    def test_mocked_gmail_export_parses_html_and_handles_missing_fields(self):
        service = FakeGmailService(
            {
                None: {
                    "messages": [
                        {"id": "html"},
                        {"id": "no-subject"},
                        {"id": "no-body"},
                    ],
                }
            },
            {
                "html": gmail_message(
                    "html",
                    "Unicode ✓",
                    "<p>Hello <strong>HTML</strong></p>",
                    "text/html",
                ),
                "no-subject": gmail_message("no-subject", body="Body only"),
                "no-body": gmail_message("no-body", subject="Subject only"),
            },
        )

        result = collect_messages(service, limit=3)

        self.assertEqual(len(result.rows), 3)
        self.assertEqual(result.rows[0]["body"], "Hello HTML")
        self.assertEqual(result.rows[1]["subject"], "")
        self.assertEqual(result.rows[1]["body"], "Body only")
        self.assertEqual(result.rows[2]["subject"], "Subject only")
        self.assertEqual(result.rows[2]["body"], "")
        self.assertEqual(result.rows[0]["label"], "")
        self.assertEqual(result.rows[0]["category"], "")
        self.assertEqual(result.rows[0]["source"], "gmail_test")
        self.assertNotIn("gmail_message_id", result.rows[0])
        self.assertEqual(result.manifest_rows[0]["gmail_message_id"], "html")

    def test_empty_inbox_returns_no_rows_and_writes_header_only_csv(self):
        service = FakeGmailService({None: {}}, {})
        result = collect_messages(service, limit=10)

        self.assertEqual(result.rows, [])
        self.assertEqual(result.skipped, 0)

        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "empty.csv"
            write_csv(output, result.rows, CSV_COLUMNS)
            self.assertEqual(
                output.read_text(encoding="utf-8").strip(),
                "subject,body,label,category,source",
            )

    def test_empty_messages_are_skipped_and_reported_across_pages(self):
        service = FakeGmailService(
            {
                None: {
                    "messages": [{"id": "empty"}],
                    "nextPageToken": "next",
                },
                "next": {"messages": [{"id": "usable"}]},
            },
            {
                "empty": gmail_message("empty", subject="  ", body="\n"),
                "usable": gmail_message("usable", subject="Keep me", body="Content"),
            },
        )

        result = collect_messages(service, limit=1)

        self.assertEqual(len(result.rows), 1)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(
            service.messages_resource.list_calls[1]["pageToken"], "next"
        )

    def test_query_is_passed_to_mocked_api_instead_of_forcing_inbox(self):
        service = FakeGmailService({None: {"messages": []}}, {})

        collect_messages(service, limit=5, query="label:spam newer_than:30d")

        call = service.messages_resource.list_calls[0]
        self.assertEqual(call["q"], "label:spam newer_than:30d")
        self.assertNotIn("labelIds", call)

    def test_dry_run_does_not_write_files_or_print_private_content(self):
        service = FakeGmailService(
            {None: {"messages": [{"id": "private"}]}},
            {
                "private": gmail_message(
                    "private", "Private subject", "Sensitive body contents"
                )
            },
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "not-written.csv"
            arguments = build_argument_parser().parse_args(
                ["--limit", "1", "--output", str(output), "--dry-run"]
            )
            terminal_output = io.StringIO()

            with redirect_stdout(terminal_output):
                exit_code = run(arguments, service=service)

            self.assertEqual(exit_code, 0)
            self.assertFalse(output.exists())
            self.assertIn("Would export 1 email(s)", terminal_output.getvalue())
            self.assertNotIn("Private subject", terminal_output.getvalue())
            self.assertNotIn("Sensitive body contents", terminal_output.getvalue())

    def test_existing_csv_requires_explicit_overwrite(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "existing.csv"
            output.write_text("original", encoding="utf-8")

            with self.assertRaisesRegex(ExportError, "--overwrite"):
                write_csv(output, [], CSV_COLUMNS)

            write_csv(output, [], CSV_COLUMNS, overwrite=True)
            self.assertNotEqual(output.read_text(encoding="utf-8"), "original")


if __name__ == "__main__":
    unittest.main()
