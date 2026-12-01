"""Export parsed Gmail messages for manual classifier evaluation.

Run this utility from the backend directory so it can reuse the application's
saved Gmail authorization::

    python scripts/export_gmail_evaluation.py --limit 50 --output exports/evaluation.csv
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Any, Sequence


# Direct script execution adds ``backend/scripts`` to sys.path. Add ``backend``
# as well so the existing ``app`` package is available without installation.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.gmail_service import (  # noqa: E402
    GmailServiceError,
    get_gmail_service,
    parse_message,
)


CSV_COLUMNS = ["subject", "body", "label", "category", "source"]
MANIFEST_COLUMNS = ["gmail_message_id", "subject"]
SOURCE_NAME = "gmail_test"
GMAIL_PAGE_SIZE = 500


class ExportError(Exception):
    """Raised when the evaluation export cannot be completed safely."""


@dataclass(frozen=True)
class ExportResult:
    """Messages selected for export and non-sensitive summary counts."""

    rows: list[dict[str, str]]
    manifest_rows: list[dict[str, str]]
    skipped: int


def _positive_integer(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def collect_messages(
    service: Any,
    limit: int,
    query: str | None = None,
    include_spam_trash: bool = False,
) -> ExportResult:
    """Retrieve and parse up to ``limit`` non-empty Gmail messages.

    With no query, the behavior matches the application's recent-message flow
    and reads the inbox. Supplying a Gmail query searches the account using
    that query, which permits queries such as ``label:spam``.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")

    rows: list[dict[str, str]] = []
    manifest_rows: list[dict[str, str]] = []
    skipped = 0
    page_token: str | None = None
    normalized_query = query.strip() if query else ""

    try:
        while len(rows) < limit:
            list_arguments: dict[str, Any] = {
                "userId": "me",
                "maxResults": min(GMAIL_PAGE_SIZE, limit - len(rows)),
                "includeSpamTrash": include_spam_trash,
            }
            if normalized_query:
                list_arguments["q"] = normalized_query
            else:
                list_arguments["labelIds"] = ["INBOX"]
            if page_token:
                list_arguments["pageToken"] = page_token

            response = (
                service.users().messages().list(**list_arguments).execute()
            )
            if not isinstance(response, dict):
                raise ExportError("Gmail returned a malformed message list.")

            message_references = response.get("messages") or []
            if not isinstance(message_references, list):
                raise ExportError("Gmail returned a malformed message list.")

            for reference in message_references:
                if len(rows) >= limit:
                    break
                if not isinstance(reference, dict) or not reference.get("id"):
                    skipped += 1
                    continue

                message_id = str(reference["id"])
                message = (
                    service.users()
                    .messages()
                    .get(userId="me", id=message_id, format="full")
                    .execute()
                )
                parsed = parse_message(message)
                subject = parsed["subject"]
                body = parsed["body"]

                if not subject.strip() and not body.strip():
                    skipped += 1
                    continue

                rows.append(
                    {
                        "subject": subject,
                        "body": body,
                        "label": "",
                        "category": "",
                        "source": SOURCE_NAME,
                    }
                )
                manifest_rows.append(
                    {
                        "gmail_message_id": message_id,
                        "subject": subject,
                    }
                )

            next_page_token = response.get("nextPageToken")
            if not next_page_token:
                break
            page_token = str(next_page_token)
    except ExportError:
        raise
    except Exception as exc:
        raise ExportError("Unable to retrieve messages from Gmail.") from exc

    return ExportResult(rows=rows, manifest_rows=manifest_rows, skipped=skipped)


def _validate_destination(path: Path, overwrite: bool) -> None:
    if path.exists() and not overwrite:
        raise ExportError(
            f"Output file already exists: {path}. Use --overwrite to replace it."
        )
    if path.exists() and not path.is_file():
        raise ExportError(f"Output destination is not a file: {path}")


def write_csv(
    path: Path,
    rows: list[dict[str, str]],
    columns: list[str],
    overwrite: bool = False,
) -> None:
    """Write UTF-8 CSV with standard-library quoting and newline handling."""
    _validate_destination(path, overwrite)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("w", encoding="utf-8", newline="") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
    except OSError as exc:
        raise ExportError(f"Unable to write output file: {path}") from exc


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Export real Gmail messages to an unlabeled classifier evaluation CSV."
        )
    )
    parser.add_argument(
        "--limit",
        type=_positive_integer,
        default=50,
        help="maximum number of non-empty emails to export (default: 50)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("exports/gmail_evaluation.csv"),
        help=(
            "destination evaluation CSV "
            "(default: exports/gmail_evaluation.csv)"
        ),
    )
    parser.add_argument(
        "--query",
        help=(
            "optional Gmail search query; when omitted, messages come from the inbox"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="count exportable messages without writing files",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        help="optional separate CSV containing Gmail message IDs and subjects",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="allow existing output and manifest files to be replaced",
    )
    parser.add_argument(
    "--include-spam-trash",
    action="store_true",
    help="include messages from Gmail Spam and Trash folders",
    )
    return parser


def run(arguments: argparse.Namespace, service: Any | None = None) -> int:
    output_path = arguments.output.resolve()
    manifest_path = arguments.manifest.resolve() if arguments.manifest else None

    if not arguments.dry_run:
        _validate_destination(output_path, arguments.overwrite)
        if manifest_path:
            if manifest_path == output_path:
                raise ExportError("The manifest and evaluation CSV must be different files.")
            _validate_destination(manifest_path, arguments.overwrite)

    gmail = service or get_gmail_service()
    result = collect_messages(
        gmail,
        arguments.limit,
        arguments.query,
        arguments.include_spam_trash,
    )

    if arguments.dry_run:
        print(
            f"Would export {len(result.rows)} email(s); "
            f"skipped {result.skipped} empty or malformed message(s)."
        )
        return 0

    write_csv(output_path, result.rows, CSV_COLUMNS, arguments.overwrite)
    if manifest_path:
        write_csv(
            manifest_path,
            result.manifest_rows,
            MANIFEST_COLUMNS,
            arguments.overwrite,
        )

    print(
        f"Exported {len(result.rows)} email(s) to {output_path}; "
        f"skipped {result.skipped} empty or malformed message(s)."
    )
    if manifest_path:
        print(f"Wrote review manifest to {manifest_path}.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_argument_parser().parse_args(argv)
    try:
        return run(arguments)
    except (ExportError, GmailServiceError) as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
