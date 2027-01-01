#!/usr/bin/env python3
"""
Phase 6 follow-up: draft threaded follow-up emails for leads due a week later.

A lead is eligible for follow-up if:
  - status == "sent"
  - follow_up_at matches today and the seventh Pacific day after sending
  - sent_message_id is present
  - has not already had a follow-up sent (follow_up_sent_at empty)

Uses the saved first-email segment to select the follow-up template from the Templates tab.
Drafts land in Gmail as proper replies (threaded via In-Reply-To).
After drafting, sends an internal summary email to Ketan.

Usage:
  python scripts/run_phase_6_followup.py --dry-run   # read Gmail, no drafts or Sheet writes
  python scripts/run_phase_6_followup.py
  python scripts/run_phase_6_followup.py --limit 10
"""

from __future__ import annotations

import argparse
import html
import logging
import sys
import time
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gspread.utils import rowcol_to_a1

from scripts import audit_drafts
from src import contact_evidence, config, sheets, drafter, gmail_client, brand_guard, website_mocks
from src import followup_schedule, reply_schedule
from src.name_cleaner import clean_school_name

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("phase6fu")

# Google Sheets allows 60 write requests / minute / user. Throttle each
# batch_update call so concurrent workflows (Phase 5, sync) don't trip the
# combined per-minute write quota.
SHEET_WRITE_THROTTLE_SEC = 1.2
FOLLOWUP_DRAFTED_ACTION = "phase6_followup_drafted"
FOLLOWUP_LEGACY_SKIP_ACTION = "phase6_followup_skipped_missing_gmail_original"


def _display_school_name(lead: dict) -> str:
    if lead.get("sent_school") and lead["sent_school"] != "your school":
        return lead["sent_school"]
    raw_name = str(lead.get("name", "")).strip()
    return clean_school_name(
        raw_name,
        city=str(lead.get("city", "")).strip(),
        state=str(lead.get("state", "")).strip(),
    ) or raw_name


def _send_summary_email(subject: str, summary_html: str) -> None:
    to_email = config.SUMMARY_EMAIL_TO.strip()
    if not to_email:
        logger.info("Follow-up summary email skipped: SUMMARY_EMAIL_TO is empty.")
        return

    ok, err = gmail_client.send_internal_notification(
        to_email=to_email,
        subject=subject,
        html_body=summary_html,
    )
    if ok:
        logger.info("Follow-up summary email sent to %s", to_email)
    else:
        logger.error("Failed to send follow-up summary email: %s", err)


def _mock_review_links(lead: dict) -> list[dict]:
    return [
        {
            "label": item.get("label") or "Website mock",
            "url": item.get("preview_url") or item.get("url", ""),
        }
        for item in website_mocks.generated_mock_preview_links(lead)
    ]


def _mock_review_cell(links: list[dict]) -> str:
    if not links:
        return "<span style='color:#7a746b;'>No mock</span>"

    link_items = "\n".join(
        "<li style='margin:4px 0;'>"
        f"<a href='{html.escape(link['url'], quote=True)}'>"
        f"{html.escape(link['label'])}</a></li>"
        for link in links
    )
    return (
        "<strong style='color:#3d5a3a;'>Review before send</strong>"
        "<ul style='margin:6px 0 0 18px;padding:0;'>"
        f"{link_items}</ul>"
    )


def _build_summary_html(
    drafts: list[dict],
    failures: list[dict],
    skipped: list[dict],
) -> str:
    rows_html = "\n".join(
        f"<tr><td style='padding:8px;border-bottom:1px solid #e6dfd0;'>{html.escape(d['school'])}</td>"
        f"<td style='padding:8px;border-bottom:1px solid #e6dfd0;'>{html.escape(d['email'])}</td>"
        f"<td style='padding:8px;border-bottom:1px solid #e6dfd0;'>{html.escape(d['subject'])}</td>"
        f"<td style='padding:8px;border-bottom:1px solid #e6dfd0;'>{_mock_review_cell(d.get('mock_links', []))}</td></tr>"
        for d in drafts
    )
    rows_html = rows_html or (
        "<tr><td colspan='4' style='padding:8px;'><em>No follow-up drafts created</em></td></tr>"
    )

    failure_html = ""
    if failures:
        fail_list = "\n".join(
            f"<li>{html.escape(f['school'])}: {html.escape(f['error'])}</li>"
            for f in failures
        )
        failure_html = f"<h3 style='color:#9a2a1d;'>Failures</h3><ul>{fail_list}</ul>"

    skipped_html = ""
    if skipped:
        skipped_list = "\n".join(
            f"<li>{html.escape(s['school'])} ({html.escape(s['email'])}): {html.escape(s['reason'])}</li>"
            for s in skipped
        )
        skipped_html = f"<h3 style='color:#c47a18;'>Skipped</h3><ul>{skipped_list}</ul>"

    return f"""
    <html><body style="font-family:-apple-system,sans-serif;max-width:760px;margin:20px auto;">
      <h2 style="color:#3d5a3a;">{config.BRAND_NAME} — {len(drafts)} follow-up draft(s) ready</h2>
      <p>Generated {datetime.now().strftime('%A %b %d at %I:%M %p')}.
         Review and send from <a href="{gmail_client.GMAIL_DRAFTS_WEB_URL}">Gmail Drafts</a>.</p>
      <p style="font-size:13px;color:#54504a;">
         Mock review links below are clean preview links, so your checks do not write to Click_Log.
         The customer-facing draft links stay tracked.
      </p>
      <table style="border-collapse:collapse;width:100%;font-size:14px;">
        <thead><tr style="background:#f3ede1;">
          <th style="padding:8px;text-align:left;">School</th>
          <th style="padding:8px;text-align:left;">Email</th>
          <th style="padding:8px;text-align:left;">Subject</th>
          <th style="padding:8px;text-align:left;">Mock review</th>
        </tr></thead>
        <tbody>{rows_html}</tbody>
      </table>
      {failure_html}
      {skipped_html}
      <p style="margin-top:24px;color:#54504a;font-size:13px;">
        Follow-up drafts were created but NOT sent. Open Gmail and click send on the ones you approve.
      </p>
    </body></html>
    """


def _followup_already_handled(last_action: str) -> bool:
    return last_action.strip() in {
        FOLLOWUP_DRAFTED_ACTION,
        FOLLOWUP_LEGACY_SKIP_ACTION,
    }


def _collect_due_leads(col: dict, all_rows: list[list[str]]) -> list[dict]:
    run_day = followup_schedule.today()
    due = []
    for i, row in enumerate(all_rows[1:], start=2):
        if not row:
            continue
        row = row + [""] * (len(col) - len(row))
        if row[col["status"]] != "sent":
            continue
        if not row[col["sent_message_id"]].strip():
            continue
        if row[col["follow_up_sent_at"]].strip():
            continue  # follow-up already sent
        if _followup_already_handled(row[col["last_action"]]):
            continue  # follow-up draft exists or was deliberately skipped
        lead = {h: row[idx] for h, idx in col.items() if idx < len(row)}
        if lead.get("replied_at") or lead.get("do_not_contact_reason"):
            continue
        if not followup_schedule.eligible(lead["sent_at"], lead["follow_up_at"], run_day):
            exception = reply_schedule.state(lead)
            if not (exception.get("due") == lead["follow_up_at"] == run_day.isoformat()
                    and exception.get("ids")
                    and reply_schedule.minimum_met(lead, run_day)):
                continue
        lead["_row_idx"] = i
        due.append(lead)
    due.sort(key=lambda l: l.get("sent_at", ""))
    return due


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read Gmail/Sheets and render candidates, but don't create drafts or write Sheets",
    )
    parser.add_argument("--limit", type=int,
                        help="Max follow-ups (default: DEFAULT_DAILY_EMAIL_CAP)")
    parser.add_argument("--no-summary", action="store_true",
                        help="Skip sending the follow-up summary email")
    parser.add_argument("--due-date", type=date.fromisoformat, action="append",
                        help="Restrict today’s eligible drafts further (cannot backfill)")
    args = parser.parse_args()

    config.validate()

    if not args.dry_run:
        try:
            brand_guard.assert_templates_rebranded()
        except RuntimeError as e:
            logger.error("%s", e)
            sys.exit(1)

    leads_ws = sheets.get_tab(config.TAB_LEADS)
    all_rows = leads_ws.get_all_values()
    headers = all_rows[0]
    col = {h: headers.index(h) for h in headers}

    required = [
        "status", "best_email", "name", "sent_at", "sent_message_id",
        "follow_up_at", "follow_up_sent_at", "owner_name", "last_action", "notes", "template_key",
    ]
    missing = [c for c in required if c not in col]
    if missing:
        logger.error("Missing columns in Leads: %s", missing)
        sys.exit(1)

    due = _collect_due_leads(col, all_rows)
    if args.due_date:
        dates = {day.isoformat() for day in args.due_date}
        due = [lead for lead in due if lead["follow_up_at"][:10] in dates]
    cap = args.limit if args.limit is not None else config.DEFAULT_DAILY_EMAIL_CAP

    logger.info("Follow-ups due: %d. Draft cap: %d.", len(due), cap)
    if not due or cap <= 0:
        return

    audit_context = None
    existing_drafts: list[audit_drafts.DraftInfo] = []
    if not args.dry_run:
        logger.info("Loading draft audit preflight data...")
        try:
            audit_context = audit_drafts.build_audit_context()
            existing_drafts = audit_drafts.fetch_drafts()
        except Exception as e:
            logger.exception("Draft audit preflight failed; refusing to create follow-ups: %s", e)
            sys.exit(1)
        logger.info(
            "Draft audit preflight loaded: %d existing Gmail draft(s)",
            len(existing_drafts),
        )

    drafts = []
    failures = []
    skipped = []

    for idx, lead in enumerate(due, start=1):
        if len(drafts) >= cap:
            break
        logger.info("[%d/%d] %s", idx, len(due), lead.get("name", "")[:60])

        hold = website_mocks.followup_mock_hold(lead)
        if hold:
            logger.info("  holding follow-up: %s", hold)
            skipped.append({"school": _display_school_name(lead), "email": lead.get("best_email", ""),
                            "reason": hold})
            continue

        thread_id, original = gmail_client.find_followup_original(lead)
        if not thread_id:
            logger.warning(
                "  skipping — original sent message not found in Pontora Gmail Sent"
            )
            if not args.dry_run:
                leads_ws.batch_update([
                    {"range": rowcol_to_a1(lead["_row_idx"], col["last_action"] + 1),
                     "values": [[FOLLOWUP_LEGACY_SKIP_ACTION]]},
                    {"range": rowcol_to_a1(lead["_row_idx"], col["notes"] + 1),
                     "values": [[
                         "phase6: skipped follow-up because original sent message "
                         "was not found in Pontora Gmail Sent; likely a pre-rebrand "
                         "or legacy-mailbox send"
                     ]]},
                ], value_input_option="USER_ENTERED")
                time.sleep(SHEET_WRITE_THROTTLE_SEC)
            skipped.append({
                "school": _display_school_name(lead),
                "email": lead.get("best_email", ""),
                "reason": "missing_gmail_original",
            })
            continue

        if not original:
            skipped.append({"school": _display_school_name(lead), "email": lead.get("best_email", ""),
                            "reason": "thread changed or original recipient or greeting could not be verified"})
            continue
        if len(original.recipient.partition("@")[0]) == 1 and not contact_evidence.approved_recipient(
            lead, original.recipient
        ):
            skipped.append({"school": _display_school_name(lead), "email": original.recipient,
                            "reason": "unverified one-character recipient on the original send"})
            continue
        lead = dict(lead, best_email=original.recipient, sent_school=original.school,
                    sent_greeting=original.greeting)
        segment = drafter.saved_segment(original.template_key or lead.get("template_key")) or "general"
        rendered = drafter.render_segment_follow_up(lead, segment)

        if rendered is None:
            failures.append({"school": _display_school_name(lead), "error": "render_failed"})
            continue

        original_subject = original.subject
        if original_subject:
            rendered.subject = original_subject if original_subject.lower().startswith("re:") else "Re: " + original_subject
        logger.info("  -> %s", rendered.subject[:80])

        if audit_context is not None:
            candidate = audit_drafts.candidate_draft(
                lead.get("best_email", ""),
                rendered.subject,
            )
            sources = audit_drafts.classify_draft(
                candidate,
                audit_context,
                existing_drafts=existing_drafts,
            )
            if sources:
                reason = audit_drafts.format_sources(sources)
                logger.warning("  skipping — audit preflight blocked follow-up: %s", reason)
                last_action = (
                    FOLLOWUP_DRAFTED_ACTION
                    if any(s.startswith("Drafts[") for s in sources)
                    else "phase6_followup_preflight_blocked"
                )
                leads_ws.batch_update([
                    {"range": rowcol_to_a1(lead["_row_idx"], col["last_action"] + 1),
                     "values": [[last_action]]},
                    {"range": rowcol_to_a1(lead["_row_idx"], col["notes"] + 1),
                     "values": [[f"phase6_followup_audit_preflight_blocked:{reason[:300]}"]]},
                ], value_input_option="USER_ENTERED")
                time.sleep(SHEET_WRITE_THROTTLE_SEC)
                failures.append({
                    "school": _display_school_name(lead),
                    "error": f"audit preflight blocked follow-up: {reason}",
                })
                continue

        if args.dry_run:
            drafts.append({
                "school": _display_school_name(lead),
                "email": lead.get("best_email", ""),
                "subject": rendered.subject,
                "mock_links": _mock_review_links(lead),
            })
            continue

        # Build threaded reply
        msg = gmail_client.build_threaded_reply(
            to_email=lead.get("best_email", ""),
            subject=rendered.subject,
            html_body=rendered.html_body,
            in_reply_to_message_id=lead.get("sent_message_id", ""),
        )

        gmail_client.stamp_outreach_draft(msg, lead, rendered.template_id)
        ok, err = gmail_client.upload_draft(msg, thread_id=thread_id)
        if not ok:
            logger.error("  draft upload failed: %s", err)
            leads_ws.batch_update([
                {"range": rowcol_to_a1(lead["_row_idx"], col["last_action"] + 1),
                 "values": [["phase6_followup_failed"]]},
                {"range": rowcol_to_a1(lead["_row_idx"], col["notes"] + 1),
                 "values": [[f"phase6_followup_upload_failed:{err[:300]}"]]},
            ], value_input_option="USER_ENTERED")
            time.sleep(SHEET_WRITE_THROTTLE_SEC)
            failures.append({"school": _display_school_name(lead), "error": err})
            continue

        # NOTE: we do NOT set status to awaiting_approval — that's used for
        # initial sends only. For follow-ups, we keep status=sent and record
        # follow_up_sent_at AFTER the user actually sends the draft.
        # The sync script's sent-detection will mark follow_up_sent_at when
        # it sees the outgoing message in the Sent folder.
        # For now, just flag it as "follow-up drafted" via last_action.
        leads_ws.batch_update([
            {"range": rowcol_to_a1(lead["_row_idx"], col["last_action"] + 1),
             "values": [[FOLLOWUP_DRAFTED_ACTION]]},
        ], value_input_option="USER_ENTERED")
        time.sleep(SHEET_WRITE_THROTTLE_SEC)

        drafts.append({
            "school": _display_school_name(lead),
            "email": lead.get("best_email", ""),
            "subject": rendered.subject,
            "mock_links": _mock_review_links(lead),
        })
        existing_drafts.append(
            audit_drafts.candidate_draft(
                lead.get("best_email", ""),
                rendered.subject,
            )
        )

    # Internal summary to Ketan. School-facing follow-ups remain Gmail drafts.
    if not args.dry_run and not args.no_summary and (drafts or failures or skipped):
        summary_html = _build_summary_html(drafts, failures, skipped)
        _send_summary_email(
            subject=f"{config.BRAND_NAME}: {len(drafts)} follow-up(s) ready",
            summary_html=summary_html,
        )

    logger.info("")
    logger.info("=" * 50)
    logger.info("Phase 6 follow-up complete. Drafts: %d. Skipped: %d. Failures: %d.",
                len(drafts), len(skipped), len(failures))


if __name__ == "__main__":
    main()
