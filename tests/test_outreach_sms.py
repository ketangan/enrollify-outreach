from itertools import combinations
import pytest
from src import outreach_sms as sms


def test_complete_default_and_custom():
    assert sms.compose_message(business_name="") == (
        "Hi there! I'm Ketan, and I run a business called Pontora. "
        "I'd love to help you create a website that shows customers what you offer and makes it easy to get in touch. "
        "Would you like me to send you a couple of examples of websites we've built?\n\nmypontora.com")
    assert sms.compose_message(business_name="Studio", contact_name="Ana", tone="direct",
                               reason="custom", observation="I liked Studio’s recital.",
                               custom_transition="I can help with the recital page", email=True) == (
        "Hi Ana, I'm Ketan, one of the co-founders of Pontora.\n\nI liked Studio’s recital.\n\n"
        "I can help with the recital page.\n\nI’d be happy to chat over a quick video call."
        "\n\nThanks,\nKetan\nmypontora.com")


def test_sms_legacy_observation():
    assert sms.compose_message(business_name="River Music", observation="noticed your website was unavailable",
                               tone="casual", reason="broken", options=["sbmc","website_examples"]) == (
        "Hi there! I'm Ketan from Pontora. I came across River Music and noticed your website was unavailable. "
        "I'd be happy to help you get a fresh, modern website up and running again. "
        "We helped South Bay Music Conservatory with their website and online enrollment. "
        "Would you like me to send you a link to their website?\n\nmypontora.com")


@pytest.mark.parametrize("text", ["I came across your website earlier and noticed it wasn't loading.",
    "I am a fan of your work.", "I'm impressed by your recital.", "Your art caught my eye."])
def test_observation_unchanged(text):
    assert text in sms.compose_message(business_name="Modern Art", observation=text)


@pytest.mark.parametrize("email", [True, False])
@pytest.mark.parametrize("tone", sms.TONES)
@pytest.mark.parametrize("reason", sms.REASONS)
def test_combinations(email, tone, reason):
    for n in range(len(sms.OPTION_ORDER) + 1 if email else 4):
        for options in combinations(sms.OPTION_ORDER, n):
            if sms.WIX_OPTIONS.issubset(options):
                continue
            args = dict(business_name="Oak Works", business_type="workshops", tone=tone,
                        email=email, options=options, reason=reason, custom_transition="I can help with your site.")
            message = sms.compose_message(**args)
            assert message == sms.compose_message(**dict(args, options=options[::-1]))
            assert message.startswith(sms.INTRO[tone].format(name="there"))
            assert message.endswith("\n\nThanks,\nKetan\nmypontora.com" if email else "\n\nmypontora.com")
            assert message.count("Oak Works") == message.count("mypontora.com") == 1
            assert all(word not in message for word in ("{", "children", "parents", "trial class"))
            assert message.count("South Bay Music Conservatory") == int("sbmc" in options)
            assert message.count("your budget") == int("flexible_scope" in options)
            if not email:
                assert "stop by" not in message and "video call" not in message
                assert message.count("Would you like me to send you") == 1
                assert ("a couple of examples" in message) == ("sbmc" not in options)
            if "sbmc" in options and "website_examples" in options:
                expected = "show you their site" if email else "link to their website"
                assert expected in message and "a couple of examples" not in message
            if "enrollment_and_booking" in options or {"booking","enrollment"} <= set(options):
                normalized = [x for x in options if x not in ("booking","enrollment")] + ["enrollment_and_booking"]
                assert message == sms.compose_message(**dict(args, options=normalized))


def test_status_thresholds():
    assert [sms.message_status("x"*n) for n in (0,450,451,550,551)] == [
        "Natural","Natural","Getting long","Getting long","Too salesy"]


@pytest.mark.parametrize("email", [False, True])
@pytest.mark.parametrize("plan", ["wix_free", "wix_paid"])
def test_wix_redesign_and_price_reuse(email, plan, monkeypatch):
    monkeypatch.setattr(sms.config, "WIX_ANNUAL_RANGE", "$210–360")
    args = dict(business_name="River Dance", observation="I noticed River Dance uses Wix.",
                reason="outdated", email=email, options=[plan, "booking", "flexible_scope"])
    message = sms.compose_message(**args)
    assert message.count("$210–360") == 1
    assert message.count("I noticed") == 1
    assert "fresh look" not in message
    assert "manage your schedule" in message and "quote any extra services separately" in message
    assert ("no Wix advertisements" in message) == (plan == "wix_free")
    assert ("your own domain" in message) == (plan == "wix_free")
    args["observation"] = "I saw Wix plans advertised for $210–360 a year."
    assert sms.compose_message(**args).count("$210–360") == 1


def test_free_email_complete():
    assert sms.compose_message(business_name="Studio", tone="casual", email=True, options=["wix_free"]) == (
        "Hi there! I'm Ketan from Pontora.\n\nI came across Studio and wanted to reach out.\n\n"
        "I noticed you're currently using Wix's free website setup. We could help you create a modern, "
        "professionally designed website with your own domain and no Wix advertisements, without having "
        f"to take on a {sms.config.WIX_ANNUAL_RANGE} annual Wix subscription.\n\n"
        "I’d be happy to chat over a quick video call.\n\nThanks,\nKetan\nmypontora.com")


@pytest.mark.parametrize("zipcode", ["90045", "92614", "78701", ""])
@pytest.mark.parametrize("options", [["sbmc"], ["website_examples"], ["sbmc", "website_examples"], ["enrollment"]])
@pytest.mark.parametrize("email", [True, False])
def test_single_closing(zipcode, options, email):
    body = sms.compose_message(business_name="Oak Music", business_type="music school",
                               zip_code=zipcode, options=options, email=email, reason="enrollment")
    assert body.count("?") == 1
    share_site = "sbmc" in options and not email
    assert ("link to their website" in body) == share_site
    assert ("send you a couple of examples" in body) == (not email and not share_site)
    assert body.count("stop by") + body.count("video call") == int(email)
    assert ("stop by" in body) == (zipcode == "90045" and email)
    assert "I'd be happy to share" not in body and "I can also" not in body
    assert body.count("South Bay Music Conservatory") == int("sbmc" in options)
