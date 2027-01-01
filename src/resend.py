"""Recover a single unambiguous corrected send without reviving opted-out leads."""
import re
from datetime import datetime
from src.followup_schedule import PACIFIC, due_date


def corrected_send(lead, forwards, bounced_ids, failed_addresses, occupied):
    if (lead.get("status") not in {"bounced", "sent"} or lead.get("replied_at")
            or lead.get("follow_up_sent_at") or lead.get("follow_up_template_key")
            or lead.get("last_action") == "phase6_followup_drafted"
            or not lead.get("sent_message_id")
            or (lead.get("do_not_contact_reason") and not lead["do_not_contact_reason"].startswith("bounce"))):
        return {}
    old = lead.get("best_email", "").strip().lower()
    mid = lead["sent_message_id"]
    if lead["status"] != "bounced" and mid not in bounced_ids and old not in failed_addresses:
        return {}
    try:
        sent = datetime.fromisoformat(lead["sent_at"])
    except (KeyError, ValueError):
        return {}
    if not sent.tzinfo:
        sent = sent.replace(tzinfo=PACIFIC)
    candidates = [sm for sm in forwards if sm.sent_at > sent and sm.message_id != mid]
    if len(candidates) != 1:
        return {}
    sm = candidates[0]
    address = sm.to_email.strip().lower()
    if (not old or not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+", address)
            or address == old or address in occupied or address in failed_addresses
            or sm.message_id in bounced_ids or sm.forwarded_lead != lead["id"]
            or sm.forwarded_key != lead.get("template_key") or not sm.message_id):
        return {}
    history = f"Bounced recipient {old} | {mid} | {lead['sent_at']} | {lead.get('do_not_contact_reason', '')}"
    return dict(best_email=address, sent_message_id=sm.message_id, sent_at=sm.sent_at.isoformat(),
                follow_up_at=due_date(sm.sent_at).isoformat(), status="sent",
                notes=(lead.get("notes", "") + "\n" + history).strip(),
                last_action="phase6_corrected_send", do_not_contact_reason="", email_confidence="manual")
