#!/usr/bin/env python3
"""
Phase 4: Find owner + email for qualified leads.

Processes leads with status=ready_for_owner_lookup.
On success -> status=ready_to_send
On failure -> status=needs_owner_review  (was: needs_manual_review)

Usage:
  python scripts/run_phase_4_owners.py --limit 10 --dry-run
  python scripts/run_phase_4_owners.py
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from anthropic import Anthropic
from gspread.utils import rowcol_to_a1

from src import config, sheets, owner_finder, contact_evidence

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("phase4")

POLITE_DELAY_SECONDS = 1.5

# Google Sheets allows 60 write requests / minute / user. Each batch_update
# inside the loop is one write. With POLITE_DELAY_SECONDS=1.5 between leads
# this is already under-the-limit, but on long runs with parallel workflows
# (sync, etc.) we want explicit per-write throttling. Conservative cap: 50/min.
SHEET_WRITE_THROTTLE_SEC = 1.2

# Status used when Phase 4 can't find a usable owner/email.
# Renamed from "needs_manual_review" so Phase 3 vs Phase 4 fallbacks are distinguishable.
OWNER_FALLBACK_STATUS = "needs_owner_review"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, help="Max leads to process")
    parser.add_argument("--zip", help="Only process leads in this zip")
    parser.add_argument("--dry-run", action="store_true",
                        help="Classify but don't write to sheet")
    args = parser.parse_args()

    config.validate()
    anthropic_client = Anthropic(max_retries=5)

    leads_ws = sheets.get_tab(config.TAB_LEADS)
    all_rows = leads_ws.get_all_values()
    headers = all_rows[0]

    col = {h: headers.index(h) for h in headers}
    required = [
        "status", "website", "name", "category", "city", "state", "zip",
        "owner_name", "owner_title", "owner_source_url",
        "best_email", "email_confidence", "notes", "last_action",
    ]
    missing = [c for c in required if c not in col]
    if missing:
        logger.error("Missing columns in Leads: %s", missing)
        sys.exit(1)

    todo = []
    for i, row in enumerate(all_rows[1:], start=2):
        if len(row) <= max(col.values()):
            continue
        if row[col["status"]] != "ready_for_owner_lookup":
            continue
        # A prior website-check failure can leave an approved recipient
        # in the lookup queue. Never replace that contact with a scrape.
        if row[col["email_confidence"]].strip().lower() == "manual" and row[col["best_email"]].strip():
            continue
        if args.zip and row[col["zip"]] != args.zip:
            continue
        todo.append({
            "row_idx": i,
            "name": row[col["name"]],
            "website": row[col["website"]],
            "category": row[col["category"]],
            "city": row[col["city"]],
            "phone": row[col["phone"]] if "phone" in col and col["phone"] < len(row) else "",
            "zip": row[col["zip"]] if col["zip"] < len(row) else "",
            "state": row[col["state"]],
        })

    if args.limit:
        todo = todo[:args.limit]

    logger.info("Processing %d leads", len(todo))

    confidence_counts = {"high": 0, "medium": 0, "low": 0, "unverified": 0}
    review_count = 0

    for idx, lead in enumerate(todo, start=1):
        logger.info("[%d/%d] %s", idx, len(todo), lead["name"][:60])

        try:
            result = owner_finder.find_owner(
                lead["website"],
                anthropic_client,
                name=lead.get("name", ""),
                category=lead.get("category", ""),
                city=lead.get("city", ""),
                state=lead.get("state", ""),
            )
        except Exception as e:
            logger.exception("Unexpected error on %s: %s", lead["name"], e)
            result = owner_finder.OwnerResult(
                email_confidence="unverified",
                reason=f"exception:{type(e).__name__}",
            )

        address, proof = contact_evidence.confirm(
            lead, result.best_email, result.email_source_url or result.owner_source_url, allow_replacement=True,
        )
        review = ""
        if not address:
            address, proof, review = contact_evidence.discover(lead, anthropic_client)
        if address:
            if address != result.best_email or result.email_confidence not in {"medium", "high"}:
                result.email_confidence = "medium"
            result.reason = f"email_source={proof}\n{result.reason}"
        else:
            result.reason = "\n".join(filter(None, [review, f"email_unverified:{result.best_email} | {result.reason}"]))
            result.email_confidence = "low"
        result.best_email = address
        result.reason += f"|owner_confidence:{result.owner_confidence}"
        if result.owner_confidence != "high":
            result.owner_name = result.owner_title = result.owner_source_url = ""

        confidence_counts[result.email_confidence] += 1

        # Empty email = can't send, route to manual owner review
        if not result.best_email:
            new_status = OWNER_FALLBACK_STATUS
            review_count += 1
            if result.email_confidence in {"high", "medium"}:
                logger.warning("   LLM returned %s confidence with empty email — forcing low",
                               result.email_confidence)
                result.email_confidence = "low"
        elif result.email_confidence in {"high", "medium"}:
            new_status = "ready_to_send"
        else:
            new_status = OWNER_FALLBACK_STATUS
            review_count += 1

        logger.info(
            "   owner=%r title=%r email=%r conf=%s -> %s",
            result.owner_name[:30],
            result.owner_title[:20],
            result.best_email,
            result.email_confidence,
            new_status,
        )

        if not args.dry_run:
            batch_updates = [
                {"range": rowcol_to_a1(lead["row_idx"], col["status"] + 1),
                 "values": [[new_status]]},
                {"range": rowcol_to_a1(lead["row_idx"], col["owner_name"] + 1),
                 "values": [[result.owner_name]]},
                {"range": rowcol_to_a1(lead["row_idx"], col["owner_title"] + 1),
                 "values": [[result.owner_title]]},
                {"range": rowcol_to_a1(lead["row_idx"], col["owner_source_url"] + 1),
                 "values": [[result.owner_source_url]]},
                {"range": rowcol_to_a1(lead["row_idx"], col["best_email"] + 1),
                 "values": [[result.best_email]]},
                {"range": rowcol_to_a1(lead["row_idx"], col["email_confidence"] + 1),
                 "values": [[result.email_confidence]]},
                {"range": rowcol_to_a1(lead["row_idx"], col["notes"] + 1),
                 "values": [[result.reason[:4000]]]},
                {"range": rowcol_to_a1(lead["row_idx"], col["last_action"] + 1),
                 "values": [["phase4_owner_found"]]},
            ]
            leads_ws.batch_update(batch_updates, value_input_option="USER_ENTERED")
            time.sleep(SHEET_WRITE_THROTTLE_SEC)

        time.sleep(POLITE_DELAY_SECONDS)

    logger.info("")
    logger.info("=" * 50)
    logger.info("Phase 4 complete.")
    logger.info("Confidence distribution: %s", confidence_counts)
    logger.info("Flagged for manual review: %d / %d", review_count, len(todo))


if __name__ == "__main__":
    main()
