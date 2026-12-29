"""Seed template library tests.

The approved seed set is inserted only when a new signup successfully
completes Stripe Checkout. Account creation alone is not enough: the
local user row is created before Checkout, and access is granted only
by the verified Stripe webhook.
"""

import html
import re
import uuid
from unittest.mock import patch

import pytest

import auth
import config
import db
from harness import templates_db
from harness.audit import record_audit


EXPECTED_SEEDS = [
    (
        "Follow-up nudge",
        "follow-up",
        "Hi {lead_name}, just checking in!",
    ),
    (
        "Buyer - Search Criteria",
        "Ask a buyer for their target area and must-haves before sending listings.",
        "Hi {lead_name}, it's {agent_name}. What areas are you considering, "
        "and what are your top two must-haves? That will help me send homes "
        "worth a closer look.",
    ),
    (
        "New lead intro",
        "new_lead_intro",
        "Hi {lead_name}, this is {agent_name} with {company_name}. Thanks for "
        "reaching out about {property_interest} — what's the best time for a "
        "quick call?",
    ),
    (
        "Appointment confirmation",
        "appointment_confirmation",
        "Hi {lead_name}, confirming our appointment {appointment_time}. Reply "
        "YES to confirm, or let me know if that time no longer works. — "
        "{agent_name}",
    ),
    (
        "Appointment reminder",
        "appointment_reminder",
        "Hi {lead_name}, a quick reminder about our appointment "
        "{appointment_time}. Looking forward to it! — {agent_name}",
    ),
    (
        "Qualification check",
        "qualification",
        "Hi {lead_name}, quick question so I can find the right fit — what's "
        "your ideal timeline for moving, and is there a budget range I should "
        "keep in mind? — {agent_name}",
    ),
    (
        "Seller intro",
        "seller_intro",
        "Hi {lead_name}, this is {agent_name} with {brokerage_name}. I'd love "
        "to hear about your home and what you're hoping for on timing and "
        "price — when's a good time to talk?",
    ),
]


@pytest.fixture(autouse=True)
def _init_db():
    db.init_db()


def _new_user(prefix="seed-signup"):
    """A post-feature /subscribe account creation.

    The durable eligibility marker is written when the account is
    created; the templates themselves wait for successful checkout.
    """
    suffix = uuid.uuid4().hex[:10]
    user_id = db.create_user(
        f"{prefix}-{suffix}@example.com",
        auth.hash_password("password123"),
    )
    record_audit(
        user_id,
        actor="system",
        action="message_templates_seed_eligible",
        tool="message_template",
        target_type="message_template",
        gate_reason="new signup account created",
    )
    return user_id


def _existing_user(prefix="seed-existing"):
    """An account created before the seed feature (no marker)."""
    suffix = uuid.uuid4().hex[:10]
    return db.create_user(
        f"{prefix}-{suffix}@example.com",
        auth.hash_password("password123"),
    )


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess["user_id"] = user_id
        user = db.get_user_by_id(user_id)
        sess["session_version"] = int((user or {}).get("session_version") or 1)


def _checkout_event(user_id, event_id=None, subscription_id="sub_seed_test"):
    return {
        "id": event_id or f"evt_seed_{uuid.uuid4().hex[:12]}",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": f"cs_seed_{uuid.uuid4().hex[:12]}",
                "mode": "subscription",
                "client_reference_id": str(user_id),
                "metadata": {"user_id": str(user_id)},
                "subscription": subscription_id,
                "customer": f"cus_seed_{user_id}_{uuid.uuid4().hex[:6]}",
            }
        },
    }


def _post_checkout_webhook(client, monkeypatch, event, subscription_status="trialing"):
    monkeypatch.setattr(config, "STRIPE_WEBHOOK_SECRET", "whsec_test_secret")
    monkeypatch.setattr(config, "SUBSCRIPTION_REQUIRED", True)
    fake_sub = {
        "id": event["data"]["object"]["subscription"],
        "status": subscription_status,
    }
    with patch("stripe.Webhook.construct_event", return_value=event), patch(
        "stripe.Subscription.retrieve", return_value=fake_sub
    ):
        return client.post(
            "/webhook/stripe",
            data=b"{}",
            headers={"Stripe-Signature": "t=1,v1=fake"},
        )


def _seed_rows_by_name(user_id):
    return {row["name"]: row for row in templates_db.list_templates(user_id)}


def test_successful_checkout_signup_seeds_exactly_seven_approved_sms(
    app_client, monkeypatch
):
    user_id = _new_user()
    assert templates_db.list_templates(user_id) == []

    response = _post_checkout_webhook(
        app_client, monkeypatch, _checkout_event(user_id)
    )

    assert response.status_code == 200
    rows = templates_db.list_templates(user_id)
    assert len(rows) == 7
    assert {
        (row["name"], row["purpose"], row["body"]) for row in rows
    } == set(EXPECTED_SEEDS)
    for row in rows:
        assert row["user_id"] == user_id
        assert row["channel"] == "sms"
        assert row["status"] == "approved"
        assert row["created_by"] == user_id
        assert row["approved_by"] == user_id
        assert row["approved_at"]
        assert len(row["body"]) <= templates_db.MAX_BODY_CHARS
        assert templates_db.extract_slots(row["body"]) <= templates_db.SLOT_ALLOWLIST


def test_duplicate_checkout_webhooks_do_not_double_seed_or_error(
    app_client, monkeypatch
):
    user_id = _new_user()
    first_event = _checkout_event(user_id, event_id="evt_seed_duplicate_first")
    # A second delivery can carry a different event id for the same
    # completed checkout; seeding must still be a no-op.
    second_event = _checkout_event(user_id, event_id="evt_seed_duplicate_second")

    first = _post_checkout_webhook(app_client, monkeypatch, first_event)
    second = _post_checkout_webhook(app_client, monkeypatch, second_event)
    duplicate = _post_checkout_webhook(app_client, monkeypatch, first_event)

    assert first.status_code == 200
    assert second.status_code == 200
    assert duplicate.status_code == 200
    assert duplicate.get_json().get("duplicate") is True
    assert len(templates_db.list_templates(user_id)) == 7


def test_subscription_created_before_checkout_completed_still_seeds_once(
    app_client, monkeypatch
):
    """Stripe does not guarantee webhook ordering.

    If customer.subscription.created is processed first, the later
    checkout.session.completed event must still leave the new signup
    with exactly one approved seed set.
    """
    user_id = _new_user()
    monkeypatch.setattr(config, "STRIPE_WEBHOOK_SECRET", "whsec_test_secret")
    subscription_event = {
        "id": f"evt_seed_sub_created_{uuid.uuid4().hex[:10]}",
        "type": "customer.subscription.created",
        "data": {
            "object": {
                "id": "sub_seed_order_test",
                "status": "trialing",
                "customer": f"cus_seed_order_{user_id}",
                "metadata": {"user_id": str(user_id)},
            }
        },
    }
    with patch(
        "stripe.Webhook.construct_event", return_value=subscription_event
    ):
        first = app_client.post(
            "/webhook/stripe",
            data=b"{}",
            headers={"Stripe-Signature": "t=1,v1=fake"},
        )
    second = _post_checkout_webhook(
        app_client,
        monkeypatch,
        _checkout_event(user_id, subscription_id="sub_seed_order_test"),
    )

    assert first.status_code == 200
    assert second.status_code == 200
    rows = templates_db.list_templates(user_id)
    assert len(rows) == 7
    assert {row["name"] for row in rows} == {seed[0] for seed in EXPECTED_SEEDS}
    assert all(row["status"] == "approved" for row in rows)


def test_incomplete_subscription_that_later_activates_seeds_once(
    app_client, monkeypatch
):
    """A first signup whose subscription starts incomplete still gets
    the starter library when that same subscription later activates."""
    user_id = _new_user()
    incomplete = _post_checkout_webhook(
        app_client,
        monkeypatch,
        _checkout_event(user_id, subscription_id="sub_seed_incomplete"),
        subscription_status="incomplete",
    )
    assert incomplete.status_code == 200
    assert templates_db.list_templates(user_id) == []

    monkeypatch.setattr(config, "STRIPE_WEBHOOK_SECRET", "whsec_test_secret")
    updated_event = {
        "id": f"evt_seed_sub_updated_{uuid.uuid4().hex[:10]}",
        "type": "customer.subscription.updated",
        "data": {
            "object": {
                "id": "sub_seed_incomplete",
                "status": "trialing",
                "customer": db.get_user_by_id(user_id)["stripe_customer_id"],
                "metadata": {"user_id": str(user_id)},
            }
        },
    }
    with patch("stripe.Webhook.construct_event", return_value=updated_event):
        updated = app_client.post(
            "/webhook/stripe",
            data=b"{}",
            headers={"Stripe-Signature": "t=1,v1=fake"},
        )

    assert updated.status_code == 200
    rows = templates_db.list_templates(user_id)
    assert len(rows) == 7
    assert all(row["status"] == "approved" for row in rows)


def test_subscribe_account_creation_does_not_seed_until_checkout_succeeds(
    app_client, monkeypatch
):
    monkeypatch.setattr(config, "STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setattr(config, "STRIPE_PRICE_ID", "price_1TfRM1BKSi4KGHsxagBmTsgG")
    monkeypatch.setattr(config, "STRIPE_PUBLISHABLE_KEY", "pk_test_abc")
    monkeypatch.setattr(config, "SUBSCRIPTION_REQUIRED", True)
    email = f"seed-flow-{uuid.uuid4().hex[:10]}@example.com"
    fake_session = type(
        "FakeSession",
        (),
        {"url": "https://checkout.stripe.test/session/cs_seed_flow"},
    )()

    with patch(
        "app._create_subscription_checkout_session", return_value=fake_session
    ), patch("app._stripe_customer_for_email", return_value=None):
        response = app_client.post(
            "/subscribe",
            data={
                "email": email,
                "password": "SecurePass99!",
                "confirm_password": "SecurePass99!",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    user = db.get_user_by_email(email)
    assert user is not None
    assert templates_db.list_templates(user["id"]) == []

    webhook = _post_checkout_webhook(
        app_client, monkeypatch, _checkout_event(user["id"])
    )
    assert webhook.status_code == 200
    assert len(templates_db.list_templates(user["id"])) == 7


def test_invoice_paid_before_checkout_completed_still_seeds_once(
    app_client, monkeypatch
):
    """Stripe may deliver the $0 trial invoice.paid first."""
    user_id = _new_user()
    customer_id = f"cus_seed_invoice_{user_id}"
    db.set_stripe_customer(user_id, customer_id)
    monkeypatch.setattr(config, "STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setattr(config, "STRIPE_WEBHOOK_SECRET", "whsec_test_secret")
    invoice_event = {
        "id": f"evt_seed_invoice_{uuid.uuid4().hex[:10]}",
        "type": "invoice.paid",
        "data": {
            "object": {
                "id": "in_seed_trial",
                "customer": customer_id,
                "subscription": "sub_seed_invoice_first",
            }
        },
    }
    with patch("stripe.Webhook.construct_event", return_value=invoice_event), patch(
        "stripe.Subscription.retrieve",
        return_value={"id": "sub_seed_invoice_first", "status": "trialing"},
    ):
        first = app_client.post(
            "/webhook/stripe",
            data=b"{}",
            headers={"Stripe-Signature": "t=1,v1=fake"},
        )
    second = _post_checkout_webhook(
        app_client,
        monkeypatch,
        _checkout_event(user_id, subscription_id="sub_seed_invoice_first"),
    )

    assert first.status_code == 200
    assert second.status_code == 200
    rows = templates_db.list_templates(user_id)
    assert len(rows) == 7
    assert all(row["status"] == "approved" for row in rows)


def test_local_subscription_sync_before_webhook_does_not_skip_seeding(
    app_client, monkeypatch
):
    """A /subscribe gate sync can write trialing before the webhook."""
    user_id = _new_user()
    db.update_user_subscription(
        user_id,
        "trialing",
        subscription_id="sub_seed_sync_race",
        stripe_customer_id=f"cus_seed_sync_{user_id}",
    )

    response = _post_checkout_webhook(
        app_client,
        monkeypatch,
        _checkout_event(user_id, subscription_id="sub_seed_sync_race"),
    )

    assert response.status_code == 200
    assert len(templates_db.list_templates(user_id)) == 7


def test_resolve_subscribe_gate_seeds_when_local_state_already_synced(monkeypatch):
    """The gate itself rescues a marked signup if webhooks were missed."""
    import stripe_billing

    user_id = _new_user()
    customer_id = f"cus_seed_gate_{user_id}"
    db.update_user_subscription(
        user_id,
        "active",
        subscription_id="sub_seed_gate",
        stripe_customer_id=customer_id,
    )
    monkeypatch.setattr(config, "STRIPE_SECRET_KEY", "sk_test_123")
    with patch(
        "stripe_billing.list_blocking_subscriptions",
        return_value=[{"id": "sub_seed_gate", "status": "trialing"}],
    ):
        gate = stripe_billing.resolve_subscribe_gate(db.get_user_by_id(user_id))

    assert gate["state"] == "active"
    assert len(templates_db.list_templates(user_id)) == 7


def test_existing_subscriber_is_not_backfilled_on_checkout(app_client, monkeypatch):
    user_id = _existing_user("seed-existing")
    db.update_user_subscription(
        user_id,
        "canceled",
        subscription_id="sub_previously_existing",
        stripe_customer_id=f"cus_existing_{user_id}",
    )
    own = templates_db.create_template(
        user_id,
        name="My existing template",
        channel="sms",
        purpose="mine",
        body="Hi {lead_name}, this is mine.",
    )

    response = _post_checkout_webhook(
        app_client,
        monkeypatch,
        _checkout_event(user_id, subscription_id="sub_resubscribe"),
        subscription_status="active",
    )

    assert response.status_code == 200
    rows = templates_db.list_templates(user_id)
    assert [row["id"] for row in rows] == [own["id"]]
    assert rows[0]["name"] == "My existing template"
    assert rows[0]["status"] == "draft"


def test_prefeature_never_subscribed_account_is_not_seeded(
    app_client, monkeypatch
):
    """No signup marker = not a new signup, even on first activation."""
    user_id = _existing_user("seed-prefeature")

    response = _post_checkout_webhook(
        app_client, monkeypatch, _checkout_event(user_id)
    )

    assert response.status_code == 200
    assert templates_db.list_templates(user_id) == []


def test_existing_canceled_zero_template_resubscribe_is_not_seeded(
    app_client, monkeypatch
):
    """Incomplete -> active must not erase existing-tenant history."""
    user_id = _existing_user("seed-resubscribe")
    customer_id = f"cus_seed_resubscribe_{user_id}"
    db.update_user_subscription(
        user_id,
        "canceled",
        subscription_id="sub_old_existing",
        stripe_customer_id=customer_id,
    )
    monkeypatch.setattr(config, "STRIPE_WEBHOOK_SECRET", "whsec_test_secret")

    for event_type, status in (
        ("customer.subscription.created", "incomplete"),
        ("customer.subscription.updated", "trialing"),
    ):
        event = {
            "id": f"evt_seed_resub_{uuid.uuid4().hex[:10]}",
            "type": event_type,
            "data": {
                "object": {
                    "id": "sub_new_resubscribe",
                    "status": status,
                    "customer": customer_id,
                    "metadata": {"user_id": str(user_id)},
                }
            },
        }
        with patch("stripe.Webhook.construct_event", return_value=event):
            response = app_client.post(
                "/webhook/stripe",
                data=b"{}",
                headers={"Stripe-Signature": "t=1,v1=fake"},
            )
        assert response.status_code == 200

    assert templates_db.list_templates(user_id) == []


def test_existing_user_templates_page_does_not_seed(app_client):
    user_id = _existing_user("seed-existing-page")
    db.update_user_subscription(user_id, "active")
    _login(app_client, user_id)

    response = app_client.get("/harness/templates")

    assert response.status_code == 200
    assert templates_db.list_templates(user_id) == []


def test_seed_bodies_fill_with_full_data_and_fail_closed_when_slot_missing(
    app_client, monkeypatch
):
    user_id = _new_user()
    response = _post_checkout_webhook(
        app_client, monkeypatch, _checkout_event(user_id)
    )
    assert response.status_code == 200
    rows = _seed_rows_by_name(user_id)
    lead = {
        "name": "Jordan Lee",
        "property_interest": "the Maple Street home",
        "qualification_budget": "$650k",
        "qualification_timeline": "this spring",
    }
    profile = {
        "agent_name": "Ren",
        "brokerage_name": "Sky Blue Realty",
        "company_name": "TopAI Realty",
    }
    context = {
        "appointment_time": "Friday at 2:00 PM",
        "follow_up_reason": "the lead has not replied",
    }

    for name, _purpose, _body in EXPECTED_SEEDS:
        filled, reason = templates_db.fill_template(
            rows[name], lead=lead, profile=profile, context=context
        )
        assert reason is None, name
        assert filled, name
        assert "{" not in filled and "}" not in filled, name
        assert "Jordan Lee" in filled, name

    # Every seed needs the lead name; without it, none may be used.
    for name, _purpose, _body in EXPECTED_SEEDS:
        filled, reason = templates_db.fill_template(
            rows[name], lead={}, profile=profile, context=context
        )
        assert filled is None, name
        assert reason == "missing slot value: lead_name", name

    # A seed-specific missing value also fails closed rather than
    # sending a partially filled message.
    filled, reason = templates_db.fill_template(
        rows["New lead intro"],
        lead={"name": "Jordan Lee"},
        profile=profile,
        context=context,
    )
    assert filled is None
    assert reason == "missing slot value: property_interest"


def test_templates_page_renders_seed_instructions_copy(app_client):
    user_id = _existing_user("seed-instructions")
    db.update_user_subscription(user_id, "active")
    _login(app_client, user_id)

    response = app_client.get("/harness/templates")

    assert response.status_code == 200
    page = re.sub(
        r"\s+",
        " ",
        re.sub(
            r"<[^>]+>",
            " ",
            html.unescape(response.get_data(as_text=True)),
        ),
    )
    expected = [
        "How to build a template",
        "A template is a message you've approved for your AI to send.",
        "The AI uses an approved template word for word, with the {slots} "
        "filled in for each lead — it never invents a template or presents "
        "invented text as approved. Only approved templates are ever used.",
        "Name it for the situation it covers",
        "Pick the channel — SMS or voice.",
        "Write the purpose — a short note on when it's for",
        "Write the body — keep it under 480 characters.",
        "Create it as a draft, then approve it.",
        "Slots you can use",
        "{lead_name}",
        "The lead's name",
        "{agent_name}",
        "Your name, from your agent profile",
        "{brokerage_name}",
        "Your brokerage, from your agent profile",
        "{company_name}",
        "Your company, from your agent profile",
        "{property_interest}",
        "What the lead is interested in, from the lead record",
        "{appointment_time}",
        "The appointment date and time",
        "{follow_up_reason}",
        "Why this follow-up is being sent, filled in automatically",
        "{qualification_budget}",
        "The lead's budget, from qualification",
        "{qualification_timeline}",
        "The lead's timeline, from qualification",
        "Only these 9 slots are allowed — anything else in {braces} is "
        "rejected when you save.",
        "If a slot has no value for a lead, the template is simply not used "
        "for that lead and the AI falls back to its own draft.",
        "Rules",
        "Only approved templates are ever used, and only for your account "
        "and channel.",
        "Editing an approved template resets it to draft.",
        "You can have up to 20 templates.",
        "Archive ones you no longer use — an archived template can go back "
        "to draft, but not straight to approved.",
    ]
    for text in expected:
        assert text in page, text
