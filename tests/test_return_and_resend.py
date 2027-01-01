from datetime import date, datetime
from email.message import EmailMessage
import sys
from unittest.mock import Mock

import pytest

from scripts import run_phase_6_sync as sync, run_phase_6_followup as job
from src import gmail_client as g, reply_schedule as rs, resend


def lead():
    return dict(id='tiny', status='sent', name='Birch Academy', best_email='wrong@example.org',
                sent_at='2026-12-28T10:00:00-08:00', sent_message_id='<old>',
                template_key='preschool__email', follow_up_at='2027-01-04', follow_up_sent_at='',
                replied_at='', last_action='', notes='manual note', do_not_contact_reason='',
                email_confidence='manual', owner_name='')


def reply(body, subject='Automatic reply', sender='no-reply@example.org', gid='auto'):
    return g.InboxReply(sender, subject, '<old>', [], datetime.fromisoformat('2026-12-28T11:00:00-08:00'),
                        gid, body, body)


def run(monkeypatch, row, sent, replies):
    headers = list(row)
    ws = Mock()
    ws.get_all_values.side_effect = lambda: [headers, [row[k] for k in headers]]

    def write(values, **kwargs):
        for v in values:
            row[v['range']] = v['values'][0][0]

    ws.batch_update.side_effect = write
    monkeypatch.setattr(sys, 'argv', ['sync'])
    monkeypatch.setattr(sync, 'rowcol_to_a1', lambda i, j: headers[j-1])
    monkeypatch.setattr(sync.sheets, 'get_tab', lambda _: ws)
    monkeypatch.setattr(sync.config, 'validate', lambda: None)
    monkeypatch.setattr(g, 'fetch_sent_messages', lambda since_days: sent)
    monkeypatch.setattr(g, 'fetch_inbox_replies', lambda **kwargs: replies)
    monkeypatch.setattr(g, 'fetch_inbox_raw_messages', lambda since_days: [])
    monkeypatch.setattr(sync, '_send_reply_alert', Mock())
    monkeypatch.setattr(sync, '_send_bounce_alert', Mock())
    sync.main()


@pytest.mark.parametrize('body,expected', [
    ('We reopen Friday, January 8.', '2027-01-11'),
    ('Closed through January 6, 2027.', '2027-01-07'),
    ('Out of office until December 30.', '2027-01-04'),
    ('We will get back to you shortly.', '2027-01-04'),
    ('Away for winter break.', '2027-01-04'),
    ('Closed until January 8. We reopen January 11.', '2027-01-04'),
])
def test_auto(monkeypatch, body, expected):
    row = lead()
    run(monkeypatch, row, [], [reply(body)])
    assert row['follow_up_at'] == expected
    assert rs.state(row)['ids'] == ['auto']
    assert row['status'] == 'sent'
    assert not rs.auto_updates(row, reply(body))
    for day in ('2027-01-04', '2027-01-07', '2027-01-11', '2027-01-12'):
        monkeypatch.setattr(job.followup_schedule, 'today', lambda: date.fromisoformat(day))
        assert bool(job._collect_due_leads({k:i for i,k in enumerate(row)}, [list(row),list(row.values())])) == (day == expected)


@pytest.mark.parametrize('body,status', [('Please send a demo', 'replied'), ('No thanks', 'do_not_contact')])
def test_person_wins(monkeypatch, body, status):
    row = lead()
    run(monkeypatch, row, [], [reply('Closed until January 8'),
                               reply(body, 'Re: Automatic reply', 'director@example.org', 'human')])
    assert row['status'] == status


def forward():
    msg = EmailMessage()
    msg['Message-ID'] = '<new@example.org>'
    msg['To'] = 'director@example.org'
    msg['Subject'] = 'New subject'
    msg.set_content('<div class="gmail_quote">---------- Forwarded message ---------'
                    '<p>Hi Michelle,</p><p>I was looking at the website for Birch and noticed</p>'
                    '<a href="https://mypontora.com/demo?utm_source=outreach&amp;utm_campaign=first_preschool_email&amp;utm_content=tiny">demo</a></div>', subtype='html')
    sm = g.SentMessage('<new@example.org>', msg['To'], msg['Subject'], datetime.fromisoformat('2026-12-29T10:00:00-08:00'),
                       'retry', **g._forwarded_campaign(msg))
    return msg, sm


@pytest.mark.parametrize('already_bounced', [True, False])
def test_retry(monkeypatch, already_bounced):
    row = lead()
    msg, sm = forward()
    bounce = reply('550 unknown', 'Delivery failed', 'mailer-daemon@example.org', 'failed')
    if already_bounced:
        run(monkeypatch, row, [], [bounce])
        assert row['status'] == 'bounced'
    run(monkeypatch, row, [sm], [bounce])
    assert row['status'] == 'sent'
    assert row['best_email'] == 'director@example.org'
    assert row['sent_message_id'] == '<new@example.org>'
    assert 'wrong@example.org' in row['notes']
    assert row['follow_up_at'] == '2027-01-05'
    before = row.copy()
    run(monkeypatch, row, [sm], [bounce])
    assert row == before
    details = g.sent_followup_details(msg, row)
    assert (details.subject, details.greeting, details.recipient) == ('New subject', 'Hi Michelle,', sm.to_email)


def test_unsafe_retries():
    msg, sm = forward()
    row = lead()
    assert not resend.corrected_send(row, [sm], set(), set(), set())
    row['status'] = 'bounced'
    assert not resend.corrected_send(row, [sm, sm], set(), set(), set())
    assert not resend.corrected_send(row, [sm], set(), set(), {sm.to_email})
    msg['Cc'] = 'other@example.org'
    assert not g._forwarded_campaign(msg)
    row['replied_at'] = '2026-12-29'
    assert not resend.corrected_send(row, [sm], set(), set(), set())


def test_thread_only_ignores_recorded_auto(monkeypatch):
    row = lead()
    row.update(rs.auto_updates(row, reply('Closed until January 8')))
    messages = [dict(id='first', labelIds=['SENT']), dict(id='auto')]
    monkeypatch.setattr(g, 'get_service', Mock())
    monkeypatch.setattr(g, '_list_message_ids', lambda *_: ['first'])
    monkeypatch.setattr(g, '_execute_with_retry', Mock(side_effect=[
        {'threadId':'t'}, {'messages':messages}, {'threadId':'t'}, {'messages':messages}]))
    monkeypatch.setattr(g, '_message_from_gmail_resource', lambda _: True)
    monkeypatch.setattr(g, 'sent_followup_details', lambda *_: 'matched')
    assert g.find_followup_original(row) == ('t', 'matched')
    messages.append(dict(id='human'))
    assert g.find_followup_original(row) == ('t', None)


def test_old_thread_human_after_retry(monkeypatch):
    row = lead()
    _, sm = forward()
    row['status'] = 'bounced'
    run(monkeypatch, row, [sm], [])
    run(monkeypatch, row, [], [reply('Please send details', 'Re: Question', 'office@example.org')])
    assert row['status'] == 'replied'


def test_away_without_thread_headers(monkeypatch):
    row = lead()
    auto = reply('Out of office until January 8', sender=row['best_email'])
    auto.in_reply_to = ''
    run(monkeypatch, row, [], [auto])
    assert row['follow_up_at'] == '2027-01-11'


def test_unclear_notice_preserves_confirmed_return():
    row = lead()
    row.update(rs.auto_updates(row, reply('Closed until January 8')))
    row.update(rs.auto_updates(row, reply('Away for winter break', gid='second')))
    assert row['follow_up_at'] == '2027-01-11'
    assert rs.state(row)['ids'] == ['auto', 'second']


def test_forward_uses_edited_greeting_with_unchanged_link():
    msg, sm = forward()
    msg.set_content(msg.get_content().replace('Hi Michelle,', 'Hi Carol,'), subtype='html')
    row = lead()
    row.update(status='bounced', owner_name='Michelle')
    row.update(resend.corrected_send(row, [sm], set(), set(), set()))
    assert g._forwarded_campaign(msg)['forwarded_lead'] == row['id']
    details = g.sent_followup_details(msg, row)
    assert (details.greeting, details.recipient) == ('Hi Carol,', 'director@example.org')
