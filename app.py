import logging
import secrets

import stripe
from anthropic import Anthropic
from flask import Flask, flash, jsonify, redirect, render_template, request, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.exceptions import HTTPException

import auth
import config
import crm_db
import db
from datetime import datetime, timedelta, timezone

import listing_generations_db as listing_db
import email_marketing_db as email_marketing_db
import sms_coach
from ask_topai import ask_topai_bp
from crm import crm_bp
from crm_constants import status_label
from lead_display import is_hidden_lead_source, public_lead_source, show_external_source_badge
from external_leads_routes import external_leads_bp
from email_marketing_routes import email_marketing_bp
from sms_campaigns import sms_campaigns_bp
from harness.routes import harness_bp
from social_routes import social_bp
from calendar_routes import calendar_bp
from harness.templates_routes import templates_bp
from harness import templates_db
from sms_prompts import build_sms_prompt
from social_content import build_social_content_snapshot
from sms_provider import (
    SmsProviderError,
    get_sms_provider,
    parse_provider_code_from_error_message,
    redact_secrets,
    sms_status_callback_url,
)
from sms_validation import (
    validate_sms_generate_payload,
    validate_sms_send_payload,
    validate_sms_test_payload,
)
from twilio_security import validate_twilio_request
from validation import validate_listing_payload, validate_script_payload
from voice_prompts import build_voice_call_prompt
from lead_service import (
    VOICE_SOURCE,
    apply_voice_call_webhook_to_lead,
    normalize_phone_e164,
    record_voice_call_started,
    upsert_crm_lead,
)
import registration_gate
import seo
from voice_provider import (
    VoiceProviderError,
    build_vapi_variable_values,
    get_voice_provider,
    log_variable_values_presence,
    normalize_voice_webhook,
    validate_vapi_variable_values,
)
from voice_validation import validate_voice_call_payload, validate_voice_persona_payload
from voice_tools import handle_vapi_tool_calls, is_vapi_tool_call_payload
from crm_constants import normalize_lead_status

config.validate_config()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config["SECRET_KEY"] = config.FLASK_SECRET_KEY
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = config.IS_PRODUCTION
app.config["PERMANENT_SESSION_LIFETIME"] = 86400 * 14

db.init_db()
app.register_blueprint(crm_bp)
app.register_blueprint(ask_topai_bp)
app.register_blueprint(external_leads_bp)
app.register_blueprint(email_marketing_bp)
app.register_blueprint(sms_campaigns_bp)
app.register_blueprint(harness_bp)
app.register_blueprint(social_bp)
app.register_blueprint(calendar_bp)
app.register_blueprint(templates_bp)
client = Anthropic(api_key=config.ANTHROPIC_API_KEY)

if config.STRIPE_SECRET_KEY:
    stripe.api_key = config.STRIPE_SECRET_KEY

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["200 per day"],
    storage_uri="memory://",
)


app.jinja_env.filters["public_lead_source"] = public_lead_source
app.jinja_env.globals["public_lead_source"] = public_lead_source
app.jinja_env.globals["is_hidden_lead_source"] = is_hidden_lead_source
app.jinja_env.globals["show_external_source_badge"] = show_external_source_badge


@app.context_processor
def inject_business_context():
    path = request.path or "/"
    user = auth.get_current_user()
    can_signup = registration_gate.registration_allowed_for_user(user)
    return {
        "business_name": config.BUSINESS_NAME,
        "product_name": config.PRODUCT_NAME,
        "legal_entity_name": config.LEGAL_ENTITY_NAME,
        "contact_email": config.CONTACT_EMAIL,
        "subscription_price": config.SUBSCRIPTION_PRICE,
        "trial_offer": config.TRIAL_OFFER,
        "billing_frequency": config.BILLING_FREQUENCY,
        "canonical_url": seo.canonical_loc(path),
        "is_public_marketing_page": seo.is_public_marketing_path(path),
        "current_user": user,
        "user_subscribed": bool(user and auth.user_has_active_subscription(user)),
        "needs_billing_attention": bool(user and auth.user_needs_billing_attention(user)),
        "registration_enabled": registration_gate.registration_is_open(),
        "registration_can_signup": can_signup,
        "registration_cta_href": "/subscribe" if can_signup else "/private-beta",
        "registration_cta_label": "Subscribe" if can_signup else "Private beta",
        "registration_promo_label": (
            "Start your 14-day free trial" if can_signup else "Private beta"
        ),
        "private_beta_supporting": registration_gate.PRIVATE_BETA_SUPPORTING,
    }


def _user_rate_limit_key():
    user = auth.get_current_user()
    if user:
        return f"user:{user['id']}"
    return get_remote_address()


@app.after_request
def set_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if config.IS_PRODUCTION:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.errorhandler(HTTPException)
def handle_http_exception(error):
    api_paths = ("/generate", "/generate-script", "/verify", "/session-status", "/webhook", "/voice", "/sms")
    if request.path.startswith(api_paths):
        return jsonify({"error": error.description}), error.code
    return error


@app.errorhandler(Exception)
def handle_unexpected_exception(error):
    import uuid as _uuid

    correlation_id = _uuid.uuid4().hex[:12]
    logger.exception("Unhandled error correlation_id=%s: %s", correlation_id, error)
    # Public HTML forms should not receive opaque JSON 500s.
    if request.path == "/sms-consent" and request.method == "POST":
        try:
            import sms_consent as sms_consent_mod

            return (
                render_template(
                    "sms_consent.html",
                    error="We could not save your inquiry right now. Please try again in a moment.",
                    success=None,
                    form_name=str(request.form.get("name") or request.form.get("first_name") or "")[:120],
                    form_first_name=str(request.form.get("first_name") or "")[:60],
                    form_last_name=str(request.form.get("last_name") or "")[:60],
                    form_email=str(request.form.get("email") or "")[:200],
                    form_phone=str(request.form.get("phone") or "")[:32],
                    form_message=str(request.form.get("message") or "")[:2000],
                    form_sms_consent=str(request.form.get("sms_consent") or "").lower()
                    in {"1", "true", "on", "yes"},
                    form_campaign_source=str(request.form.get("campaign_source") or "")[:120],
                    sms_support_display=sms_consent_mod.SMS_SUPPORT_DISPLAY,
                    sms_consent_checkbox_text=sms_consent_mod.SMS_CONSENT_CHECKBOX_TEXT,
                ),
                500,
            )
        except Exception:
            logger.exception("Failed to render SMS consent error page")
    wants_html = (
        request.path.startswith("/crm/")
        or request.path.startswith("/app")
        or request.path.startswith("/tutorial")
        or request.path.startswith("/dashboard")
        or "text/html" in (request.headers.get("Accept") or "")
    )
    if wants_html and not request.path.startswith(("/api/", "/generate", "/sms/", "/voice/", "/webhook")):
        return (
            render_template(
                "error.html",
                message=(
                    "Something went wrong loading this page. "
                    f"Reference: {correlation_id}. Please try again."
                ),
            ),
            500,
        )
    payload = {
        "error": "Something went wrong. Please try again.",
        "correlation_id": correlation_id,
    }
    if request.path.startswith("/sms/"):
        payload["stage"] = "database"
        payload["error_category"] = "unhandled_exception"
        payload["error"] = (
            "TopAI could not complete the SMS request. "
            f"Reference: {correlation_id}."
        )
    return jsonify(payload), 500


def build_listing_prompt(data):
    features = data.get("features", "").strip()
    feature_line = f"\n- Additional features: {features}" if features else ""
    return f"""You are an expert real estate copywriter. Generate compelling, professional content for this property listing.

PROPERTY DETAILS:
- Address: {data.get("address", "N/A")}
- Price: ${data.get("price", "N/A")}
- Bedrooms: {data.get("beds", "N/A")}
- Bathrooms: {data.get("baths", "N/A")}
- Square footage: {data.get("sqft", "N/A")} sq ft
- Year built: {data.get("year_built", "N/A")}
- Garage: {data.get("garage", "None")}
- Pool: {data.get("pool", "No")}{feature_line}
- Neighborhood highlights: {data.get("neighborhood", "N/A")}

Generate exactly three sections, clearly labeled:

---LISTING DESCRIPTION---
Write a compelling MLS listing description (150-200 words). Start with a strong hook. Highlight the best features. End with a call to action. Do NOT use the word "nestled" or "stunning".

---SOCIAL POSTS---
Write 3 social media posts:
1. [INSTAGRAM] (~150 chars with 5 relevant hashtags)
2. [FACEBOOK] (2-3 sentences, conversational tone, include price)
3. [X/TWITTER] (~200 chars punchy and direct)

---PROSPECT EMAIL---
Write a short email (subject line + 3 paragraphs) to send to a prospect list announcing this listing. Professional but warm tone. Include a clear call to action to schedule a showing."""


def build_script_prompt(data):
    return f"""You are an expert real estate sales coach. Generate a professional cold call script for a real estate agent.

Plain text only. Do not use markdown, bold/asterisk markers, headings, or bullet lists.

DETAILS:
- Target area: {data.get("area", "N/A")}
- Property type: {data.get("property_type", "Single Family")}
- Seller situation: {data.get("situation", "General Farming")}
- Agent name: {data.get("agent_name", "your agent")}
- Key benefit to mention: {data.get("key_benefit", "top market prices and fast closings")}

Generate exactly three sections, clearly labeled:

---OPENING SCRIPT---
Write a natural, confident cold call opening (about 100 words). Include a strong hook, quick value proposition, and a soft question to engage the seller. Sound human, not robotic.

---OBJECTION HANDLERS---
Write responses to these 3 common objections:
1. "I'm not interested."
2. "I already have an agent." (or "I'm listed.")
3. "What's my home worth?"
Each response should be 2-4 sentences, confident but not pushy.

---VOICEMAIL SCRIPT---
Write a 20-second voicemail script that sounds natural and gets a callback. Include agent name and a specific reason to call back."""


def _extract_section(text, start_marker, end_marker):
    start = text.find(f"---{start_marker}---")
    if start == -1:
        return ""
    start += len(f"---{start_marker}---")
    if end_marker:
        end = text.find(f"---{end_marker}---", start)
        return text[start:end] if end != -1 else text[start:]
    return text[start:]


def _strip_markdown(text):
    """Remove markdown markers from generated script text.

    Script output is inserted with textContent, so markdown is never
    rendered -- bold markers like **Response:** would show literally.
    Strip the common markers instead of relying on the model to omit them.
    """
    import re

    cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", text or "")
    cleaned = re.sub(r"__([^_]+)__", r"\1", cleaned)
    cleaned = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*[-*]\s+", "", cleaned)
    return cleaned.strip()


def _message_text(message):
    """Extract the response text from an Anthropic message.

    Never index ``message.content[0].text``: the first content block can
    be a ThinkingBlock, which has no ``.text`` attribute and raises
    AttributeError (the /generate-script 500s of Nov 3-4, 2026, where the
    API returned HTTP 200 OK every time). Collect text from every
    TextBlock and ignore all other block types.
    """
    parts = []
    for block in getattr(message, "content", []) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    return "\n".join(parts)


def _spend_cap_error_response(user_id):
    """Universal spend-cap gate for the direct (non-harness) AI routes.

    Returns a ``(jsonify(...), 402)`` response when the tenant's monthly
    AI spend cap is tripped, else None. The check fails OPEN on a ledger
    read error (matching harness.costs / harness.policy) so a DB outage
    never takes the route down; a tripped cap fails SAFE — the caller
    must return this response BEFORE any model call or provider send.
    """
    try:
        from harness.costs import check_spend_cap

        allowed, reason = check_spend_cap(user_id)
    except Exception:
        logger.warning("spend-cap check failed open for user %s", user_id)
        return None
    if allowed:
        return None
    return jsonify({"error": reason}), 402


def _record_generation_cost(user_id, tool, message, model, correlation_id=None):
    """Record one direct Anthropic generation's token usage (best-effort).

    Never raises: a recording failure must not break a generation that
    already succeeded. Skips rows with no usage data (e.g. mocked
    responses in tests carry no ``usage`` field).
    """
    try:
        from harness.costs import record_anthropic_message

        record_anthropic_message(
            user_id, tool, message, model=model, correlation_id=correlation_id
        )
    except Exception:
        logger.warning("generation cost recording failed tool=%s", tool)


from stripe_billing import (
    billing_config_error as _billing_config_error,
    billing_is_configured as _billing_is_configured,
    billing_summary as _billing_summary,
    build_billing_summary as _build_billing_summary,
    checkout_idempotency_key as _checkout_idempotency_key,
    complete_payment_method_update as _complete_payment_method_update,
    create_billing_portal_session as _create_billing_portal_session,
    create_payment_method_update_session as _create_payment_method_update_session,
    create_subscription_checkout_session as _create_subscription_checkout_session,
    handle_stripe_webhook_event as _handle_stripe_webhook_event,
    normalize_email as _normalize_email,
    resolve_subscribe_gate as _resolve_subscribe_gate,
    stripe_customer_for_email as _stripe_customer_for_email,
    stripe_has_active_subscription as _stripe_has_active_subscription,
    sync_user_from_stripe as _sync_user_from_stripe,
)

@app.route("/health")
def health():
    from email_service import email_configured
    from sms_providers.factory import get_sms_provider
    from sms_providers.telnyx import TelnyxSMSProvider
    from sms_provider import TwilioSmsProvider

    active = (config.SMS_PROVIDER or "").lower().strip()
    provider = get_sms_provider()
    telnyx = TelnyxSMSProvider()
    twilio = TwilioSmsProvider()
    from sms_authorization import (
        get_telnyx_toll_free_verification_status,
        is_sms_sending_enabled,
    )

    return jsonify({
        "status": "ok",
        "email_configured": email_configured(),
        "password_reset": True,
        "sms_provider": active,
        "telnyx_configured": telnyx.is_configured(),
        "twilio_configured": twilio.is_configured(),
        "active_provider_configured": provider.is_configured(),
        "toll_free_verification_status": (
            get_telnyx_toll_free_verification_status() or "unknown"
            if active == "telnyx"
            else None
        ),
        "sms_sending_enabled": is_sms_sending_enabled(),
    }), 200


@app.route("/sitemap.xml")
def sitemap_xml():
    xml = seo.build_sitemap_xml()
    return app.response_class(
        xml,
        mimetype="application/xml; charset=utf-8",
    )


@app.route("/robots.txt")
def robots_txt():
    return app.response_class(
        seo.build_robots_txt(),
        mimetype="text/plain; charset=utf-8",
    )


@app.route("/")
def index():
    """Public marketing homepage — never auto-opens the Subscriber Access modal."""
    user = auth.get_current_user()
    if user and auth.user_has_active_subscription(user):
        return redirect(url_for("dashboard"))
    return render_template("landing.html")


@app.route("/app")
def subscriber_app():
    """Subscriber tools. Requires password sign-in (no email-only gate)."""
    user = auth.get_current_user()
    if not user:
        return redirect(url_for("login", next="/app"))
    if config.SUBSCRIPTION_REQUIRED and not auth.user_has_active_subscription(user):
        return redirect(url_for("subscribe"))
    notice = None
    if request.args.get("already_subscribed") == "1":
        notice = "Your subscription is already active."
    return render_template(
        "index.html",
        subscribe_notice=notice,
        email=user["email"],
        has_billing_portal=bool(user.get("stripe_customer_id")),
        needs_billing_attention=auth.user_needs_billing_attention(user),
        active_nav="listing",
    )


@app.route("/session-status")
def session_status():
    user = auth.get_current_user()
    if user and auth.user_has_active_subscription(user):
        return jsonify({
            "logged_in": True,
            "email": user["email"],
            "has_billing_portal": bool(user.get("stripe_customer_id")),
        })
    return jsonify({"logged_in": False})


@app.route("/verify", methods=["POST"])
@limiter.limit("10 per minute")
def verify():
    """Retired email-only access. Password sign-in is required."""
    return jsonify({
        "error": "Email-only access is no longer available. Please sign in with your password.",
        "login_url": "/login?next=/app",
    }), 410


@app.route("/login", methods=["GET", "POST"])
def login():
    if auth.get_current_user():
        return redirect(auth.safe_next_url(request.args.get("next") or "/app"))
    error = None
    password_updated = request.args.get("password_updated") == "1" or request.args.get("reset") == "1"
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        user = db.get_user_by_email(email)
        if user and auth.verify_password(user["password_hash"], password):
            auth.login_user(user["id"])
            return redirect(
                auth.safe_next_url(
                    request.args.get("next") or request.form.get("next") or "/app"
                )
            )
        error = "Invalid email or password."
    if registration_gate.registration_is_open():
        footer_text = 'No account? <a href="/subscribe">Create account</a>'
    else:
        footer_text = (
            'New registrations are in private beta. '
            '<a href="/private-beta">Private beta</a>'
        )
    return render_template(
        "auth_form.html",
        title="Sign in",
        submit_label="Log in",
        show_confirm=False,
        show_forgot=True,
        next_url=auth.safe_next_url(request.args.get("next") or "/app"),
        success=(
            "Your password has been updated. Sign in with your new password."
            if password_updated
            else None
        ),
        footer_text=footer_text,
        error=error,
    )


@app.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per minute")
def forgot_password():
    import password_reset as pr

    if auth.get_current_user():
        return redirect(url_for("subscriber_app"))
    message = None
    if request.method == "POST":
        # Always show neutral message (anti-enumeration). Also rate-limit by email key.
        email = (request.form.get("email") or "").strip().lower()
        message = pr.request_password_reset(email)
    return render_template(
        "forgot_password.html",
        message=message,
        error=None,
    )


@app.route("/reset-password", methods=["GET", "POST"])
@limiter.limit("20 per minute")
def reset_password():
    import password_reset as pr

    if auth.get_current_user():
        return redirect(url_for("subscriber_app"))
    token = (request.args.get("token") or request.form.get("token") or "").strip()
    error = None
    if request.method == "GET":
        if not pr.peek_reset_token(token):
            return render_template(
                "reset_password.html",
                token="",
                error="This password reset link is invalid or has expired.",
                invalid=True,
            )
        return render_template("reset_password.html", token=token, error=None, invalid=False)

    pwd = request.form.get("password") or ""
    confirm = request.form.get("confirm_password") or ""
    err = pr.validate_new_password(pwd, confirm)
    if err:
        return render_template("reset_password.html", token=token, error=err, invalid=False), 400
    _user_id, consume_err = pr.consume_reset_token(token, pwd)
    if consume_err:
        return render_template(
            "reset_password.html",
            token="",
            error=consume_err,
            invalid=True,
        ), 400
    # Redirect strips the reset token from the browser URL.
    return redirect(url_for("password_updated"))


@app.route("/password-updated")
def password_updated():
    """Post-reset success screen (no token in URL)."""
    if auth.get_current_user():
        return redirect(url_for("subscriber_app"))
    return render_template("password_updated.html")


@app.route("/register", methods=["GET", "POST"])
@limiter.limit("20 per minute")
def register():
    """Legacy signup URL — account creation is on /subscribe when registration is open."""
    user = auth.get_current_user()
    if registration_gate.registration_allowed_for_user(user):
        return redirect(url_for("subscribe"), code=302)
    if registration_gate.wants_json_response():
        return registration_gate.registration_closed_response()
    return redirect(url_for("private_beta"), code=302)


@app.route("/private-beta")
def private_beta():
    """Friendly closed-registration page (not a generic error)."""
    return render_template("private_beta.html")


def _subscribe_page(
    *,
    error=None,
    notice=None,
    form_email="",
    status=200,
    gate=None,
    email_locked=False,
    registration_closed=False,
):
    user = auth.get_current_user()
    need_password = not user
    gate = gate or {"can_checkout": True, "state": "none"}
    show_checkout = bool(gate.get("can_checkout", True)) and not registration_closed
    return (
        render_template(
            "subscribe.html",
            billing_ready=_billing_is_configured(),
            billing_error=_billing_config_error(),
            need_password=need_password,
            form_email=form_email or ((user or {}).get("email") or ""),
            email_locked=email_locked or bool(user),
            error=error,
            notice=notice,
            billing_frequency=config.BILLING_FREQUENCY,
            gate=gate,
            show_checkout_form=show_checkout,
            registration_closed=registration_closed,
        ),
        status,
    )


def _redirect_active_subscriber():
    flash("Your subscription is already active.", "info")
    return redirect(url_for("subscriber_app", already_subscribed=1))


@app.route("/subscribe", methods=["GET", "POST"])
@limiter.limit("20 per minute")
def subscribe():
    """Public plan + signup page. Checkout Session is created only on valid POST."""
    user = auth.get_current_user()
    gate = _resolve_subscribe_gate(user) if user else {
        "can_checkout": True,
        "state": "none",
        "message": None,
        "access_ends_on": None,
        "show_manage_billing": False,
        "show_open_tools": False,
        "redirect": None,
    }
    if user and gate.get("redirect") == "subscriber_app":
        return _redirect_active_subscriber()
    if user and not gate.get("can_checkout", True):
        cancelled = request.args.get("cancelled") == "1"
        notice = (
            "Checkout was cancelled. You can try again whenever you are ready."
            if cancelled
            else None
        )
        block_status = 409 if request.method == "POST" else 200
        return _subscribe_page(
            notice=notice or gate.get("message"),
            gate=gate,
            form_email=(user.get("email") or ""),
            email_locked=True,
            status=block_status,
        )

    # Block public registration / new Checkout before any user or Stripe mutation.
    if user and not registration_gate.registration_allowed_for_user(user):
        if registration_gate.wants_json_response():
            return registration_gate.registration_closed_response()
        return _subscribe_page(
            notice=registration_gate.PRIVATE_BETA_SUPPORTING,
            gate={
                **gate,
                "can_checkout": False,
                "state": "registration_closed",
                "message": registration_gate.PRIVATE_BETA_SUPPORTING,
                "show_manage_billing": bool(user.get("stripe_customer_id")),
                "show_open_tools": False,
            },
            form_email=(user.get("email") or ""),
            email_locked=True,
            registration_closed=True,
            status=403 if request.method == "POST" else 200,
        )

    if not user and not registration_gate.registration_is_open():
        # Anonymous visitors: allowlist is enforced on POST after email is known.
        if request.method == "GET":
            return registration_gate.registration_closed_get_response()
        email_probe = _normalize_email(request.form.get("email"))
        if not registration_gate.email_is_allowlisted(email_probe):
            return registration_gate.registration_closed_response()

    cancelled = request.args.get("cancelled") == "1"
    notice = "Checkout was cancelled. You can try again whenever you are ready." if cancelled else None

    if request.method == "GET":
        # Never create a Checkout Session on GET.
        status = 200 if _billing_is_configured() else 503
        return _subscribe_page(
            notice=notice,
            status=status,
            gate=gate,
            email_locked=bool(user),
        )

    if not _billing_is_configured():
        logger.error(
            "Subscribe POST blocked: billing_config_error=%s",
            _billing_config_error(),
        )
        return _subscribe_page(
            error="Billing is temporarily unavailable. Please try again later.",
            form_email=_normalize_email(request.form.get("email")),
            status=503,
            gate=gate,
            email_locked=bool(user),
        )

    email = _normalize_email(request.form.get("email"))
    password = request.form.get("password") or ""
    confirm = request.form.get("confirm_password") or ""

    if user:
        # Authenticated unpaid user: reuse account email (immutable), skip password.
        email = _normalize_email(user.get("email"))
        try:
            registration_gate.assert_registration_allowed(email)
        except registration_gate.RegistrationClosedError:
            return registration_gate.registration_closed_response()
        # Re-check Stripe/local gate immediately before Checkout (tabs / races).
        gate = _resolve_subscribe_gate(user)
        if gate.get("redirect") == "subscriber_app":
            return _redirect_active_subscriber()
        if not gate.get("can_checkout", True):
            return _subscribe_page(
                notice=gate.get("message"),
                gate=gate,
                form_email=email,
                email_locked=True,
                status=409,
            )
    else:
        if not email or "@" not in email:
            return _subscribe_page(error="Enter a valid email address.", form_email=email, status=400)
        try:
            registration_gate.assert_registration_allowed(email)
        except registration_gate.RegistrationClosedError:
            return registration_gate.registration_closed_response()
        existing = db.get_user_by_email(email)
        if existing:
            # Never create a duplicate user/customer for an existing email.
            return _subscribe_page(
                error=(
                    "An account with this email already exists. "
                    "Please sign in or use Forgot password to recover access."
                ),
                form_email=email,
                status=400,
            )
        if len(password) < auth.MIN_PASSWORD_LENGTH:
            return _subscribe_page(
                error=f"Password must be at least {auth.MIN_PASSWORD_LENGTH} characters.",
                form_email=email,
                status=400,
            )
        if password != confirm:
            return _subscribe_page(
                error="Passwords do not match.",
                form_email=email,
                status=400,
            )
        # Block signup when Stripe already has a blocking subscription for this email.
        if config.STRIPE_SECRET_KEY:
            try:
                existing_customer = _stripe_customer_for_email(email)
                if existing_customer:
                    from stripe_billing import list_blocking_subscriptions

                    if list_blocking_subscriptions(existing_customer.id):
                        return _subscribe_page(
                            error=(
                                "This email already has a Stripe subscription. "
                                "Please sign in to manage billing or continue checkout."
                            ),
                            form_email=email,
                            status=400,
                        )
            except stripe.StripeError:
                logger.exception("Stripe pre-signup subscription check failed")
        user_id = db.create_user(email, auth.hash_password(password))
        try:
            # Durable new-signup marker. Templates are inserted only
            # after the first subscription activates; existing tenants
            # never receive this marker and are never backfilled.
            templates_db.mark_signup_seed_eligible(user_id)
        except Exception:
            logger.exception(
                "Failed marking signup seed eligibility user_id=%s", user_id
            )
        auth.login_user(user_id)
        user = auth.get_current_user()

    try:
        checkout = _create_subscription_checkout_session(
            user,
            success_url=f"{config.APP_URL}/billing/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{config.APP_URL}/subscribe?cancelled=1",
            idempotency_key=_checkout_idempotency_key(user["id"]),
        )
    except registration_gate.RegistrationClosedError:
        return registration_gate.registration_closed_response()
    except stripe.StripeError:
        logger.exception("Stripe checkout session creation failed for user_id=%s", user.get("id"))
        return _subscribe_page(
            error="We could not start checkout right now. Please try again in a moment.",
            form_email=email,
            status=502,
            email_locked=True,
        )
    except Exception:
        logger.exception("Unexpected checkout failure for user_id=%s", user.get("id"))
        return _subscribe_page(
            error="We could not start checkout right now. Please try again in a moment.",
            form_email=email,
            status=502,
            email_locked=True,
        )

    return redirect(checkout.url, code=303)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    auth.logout_user()
    if request.method == "GET" or "text/html" in (request.headers.get("Accept") or ""):
        return redirect(url_for("index"))
    return jsonify({"ok": True})


@app.route("/billing")
@auth.login_required
def billing_page():
    """Customer-facing subscription / payment-method status."""
    user = auth.get_current_user()
    billing = _build_billing_summary(user)
    summary = _billing_summary(user) if config.STRIPE_SECRET_KEY else {
        "plan_name": billing.get("plan_name") or "TopAI Pro",
        "price_label": config.SUBSCRIPTION_PRICE,
        "status_label": billing.get("status_label")
        or (user.get("subscription_status") or "none").replace("_", " ").title(),
        "payment_method": {"label": "Unavailable"},
        "attention_message": billing.get("warning_message"),
        "show_update_payment_method": (user.get("subscription_status") or "") in (
            "past_due", "unpaid", "incomplete", "paused"
        ) or bool(user.get("payment_action_required")),
        "show_manage_subscription": bool(user.get("stripe_customer_id")),
        "has_stripe_customer": bool(user.get("stripe_customer_id")),
        "local_status": user.get("subscription_status") or "none",
        "needs_payment_method_update": bool(user.get("payment_action_required")),
    }
    notice = request.args.get("notice")
    error = request.args.get("error")
    return render_template(
        "billing.html",
        email=user["email"],
        has_billing_portal=bool(user.get("stripe_customer_id")),
        needs_billing_attention=auth.user_needs_billing_attention(user),
        active_nav="billing",
        billing=billing,
        summary=summary,
        notice=notice,
        error=error,
        product_name=config.PRODUCT_NAME,
        subscription_price=config.SUBSCRIPTION_PRICE,
        billing_frequency=config.BILLING_FREQUENCY,
    )


@app.route("/billing/success")
def billing_success():
    """Checkout return URL. Access is granted only by the verified Stripe webhook."""
    session_id = request.args.get("session_id")
    if session_id and config.STRIPE_SECRET_KEY:
        try:
            checkout = stripe.checkout.Session.retrieve(session_id)
            user = auth.get_current_user()
            # Persist customer linkage only — do not activate subscription here.
            if user and checkout.customer:
                db.set_stripe_customer(user["id"], checkout.customer)
        except stripe.StripeError:
            logger.exception("Failed to retrieve checkout session after success redirect")
    return render_template("billing_success.html")


@app.route("/billing/update-payment-method", methods=["POST", "GET"])
@auth.login_required
@limiter.limit("10 per minute")
def billing_update_payment_method():
    """Start Stripe Checkout mode=setup to collect a new card for this tenant only."""
    user = auth.get_current_user()
    if not config.STRIPE_SECRET_KEY:
        flash("Billing is temporarily unavailable.", "error")
        return redirect(url_for("billing_page"))
    if not user.get("stripe_customer_id"):
        # Ensure customer exists for users who somehow lack the linkage.
        try:
            from stripe_billing import ensure_stripe_customer

            ensure_stripe_customer(user)
            user = auth.get_current_user()
        except Exception:
            logger.exception("Failed ensuring Stripe customer for payment method update")
            flash("Couldn't start payment method update. Please contact support.", "error")
            return redirect(url_for("billing_page"))
    try:
        session = _create_payment_method_update_session(
            user,
            success_url=f"{config.APP_URL}/billing/payment-method/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{config.APP_URL}/billing?notice=cancelled",
        )
    except stripe.StripeError:
        logger.exception("Failed creating payment-method update Checkout session")
        flash("Couldn't start payment method update. Please try again.", "error")
        return redirect(url_for("billing_page"))
    return redirect(session.url, code=303)


@app.route("/billing/payment-method/success")
@auth.login_required
def billing_payment_method_success():
    """Return from setup Checkout. Applies defaults + retries invoice from Stripe state.

    Browser return alone never marks the invoice paid — only Stripe-reported success does.
    """
    user = auth.get_current_user()
    session_id = request.args.get("session_id")
    if not session_id or not config.STRIPE_SECRET_KEY:
        return redirect(url_for("billing_page", error="missing_session"))
    try:
        checkout = stripe.checkout.Session.retrieve(session_id, expand=["setup_intent"])
    except stripe.StripeError:
        logger.exception("Failed retrieving setup Checkout session")
        return redirect(url_for("billing_page", error="session_lookup_failed"))

    # Tenant isolation: session must belong to this user/customer.
    meta_uid = (checkout.get("metadata") or {}).get("user_id") if isinstance(checkout, dict) else (
        (getattr(checkout, "metadata", None) or {}).get("user_id")
    )
    client_ref = checkout.get("client_reference_id") if isinstance(checkout, dict) else getattr(
        checkout, "client_reference_id", None
    )
    if str(client_ref or meta_uid or "") != str(user["id"]):
        logger.warning(
            "Payment-method success session user mismatch session_user=%s auth_user=%s",
            client_ref or meta_uid,
            user["id"],
        )
        return redirect(url_for("billing_page", error="session_mismatch"))

    customer = checkout.get("customer") if isinstance(checkout, dict) else getattr(checkout, "customer", None)
    if user.get("stripe_customer_id") and customer and customer != user.get("stripe_customer_id"):
        return redirect(url_for("billing_page", error="session_mismatch"))

    try:
        result = _complete_payment_method_update(user, checkout_session=checkout)
    except PermissionError:
        return redirect(url_for("billing_page", error="session_mismatch"))
    except ValueError as exc:
        logger.info("Payment method update incomplete: %s", exc)
        return redirect(url_for("billing_page", error="setup_incomplete"))
    except stripe.StripeError:
        logger.exception("Payment method update apply/retry failed")
        return redirect(url_for("billing_page", error="update_failed"))

    if result.get("paid") or result.get("status") in ("no_open_invoice", "already_paid"):
        return redirect(url_for("billing_page", notice="payment_method_updated"))
    if result.get("status") == "payment_action_required" and result.get("hosted_invoice_url"):
        return redirect(result["hosted_invoice_url"])
    if result.get("applied"):
        return redirect(url_for("billing_page", notice="card_saved_pending"))
    return redirect(url_for("billing_page", error="setup_incomplete"))


@app.route("/billing/portal")
@auth.login_required
def billing_portal():
    """Legacy GET redirect into Stripe Customer Portal (customer ID from session user only)."""
    user = auth.get_current_user()
    url, err, _status = _create_billing_portal_session(user)
    if err == "no_customer" or err == "not_configured":
        return redirect(url_for("billing_page"))
    if err:
        return redirect(url_for("billing_page"))
    return redirect(url, code=303)


@app.route("/api/billing/create-portal-session", methods=["POST"])
@auth.login_required
def create_billing_portal_session_api():
    """Create a Stripe Billing Portal session for the authenticated user only."""
    user = auth.get_current_user()
    # Never accept stripe_customer_id from the client — look it up on the user row.
    url, err, status = _create_billing_portal_session(user)
    if err == "no_customer":
        return jsonify({
            "error": "no_customer",
            "message": (
                "No Stripe billing account is linked to your TopAI login yet. "
                "Subscribe to create one, then you can manage payment methods and invoices."
            ),
            "subscribe_url": "/subscribe",
        }), 400
    if err == "not_configured":
        return jsonify({
            "error": "not_configured",
            "message": "Billing is temporarily unavailable. Please try again later.",
        }), 503
    if err:
        return jsonify({
            "error": "portal_unavailable",
            "message": "Could not open the billing portal. Please try again.",
        }), status
    return jsonify({"url": url}), 200


@app.route("/webhook/stripe", methods=["POST"])
@limiter.exempt
def stripe_webhook():
    if not config.STRIPE_WEBHOOK_SECRET:
        return jsonify({"error": "Webhook not configured."}), 503

    payload = request.get_data()
    sig = request.headers.get("Stripe-Signature", "")

    try:
        event = stripe.Webhook.construct_event(payload, sig, config.STRIPE_WEBHOOK_SECRET)
    except ValueError:
        return jsonify({"error": "Invalid payload."}), 400
    except stripe.SignatureVerificationError:
        return jsonify({"error": "Invalid signature."}), 400

    event_id = event.get("id") or ""
    event_type = event["type"]
    # Process first, claim only after success — so a crashed handler does not
    # permanently skip Stripe retries.
    if event_id and db.stripe_webhook_event_exists(event_id):
        return jsonify({"received": True, "duplicate": True}), 200

    try:
        _handle_stripe_webhook_event(event)
    except Exception:
        logger.exception("Stripe webhook handler failed type=%s id=%s", event_type, event_id)
        return jsonify({"error": "Webhook handler failed."}), 500

    if event_id:
        db.claim_stripe_webhook_event(event_id, event_type)
    return jsonify({"received": True}), 200


@app.route("/voice/personas")
@auth.subscription_required
def voice_personas():
    user = auth.get_current_user()
    personas = db.list_voice_personas(user["id"])
    return jsonify({
        "personas": [
            {
                "id": p["id"],
                "name": p["name"],
                "persona_type": p["persona_type"],
                "tone": p["tone"],
                "goal": p["goal"],
            }
            for p in personas
        ]
    })


@app.route("/voice/personas", methods=["POST"])
@auth.subscription_required
def create_voice_persona():
    user = auth.get_current_user()
    data = request.get_json(silent=True)
    cleaned, error = validate_voice_persona_payload(data)
    if error:
        return jsonify({"error": error}), 400
    persona_id = db.create_voice_persona(user["id"], cleaned)
    persona = db.get_voice_persona(persona_id, user["id"])
    return jsonify({
        "id": persona["id"],
        "name": persona["name"],
        "persona_type": persona["persona_type"],
        "tone": persona["tone"],
        "goal": persona["goal"],
    }), 201


def _voice_call_public_dict(c):
    """Serialize a voice call for the authenticated owner (never expose raw Vapi URLs)."""
    has_recording = db.voice_call_has_recording(c)
    can_play = bool(has_recording and c.get("provider_call_id"))
    status = c.get("recording_status")
    if can_play:
        status = "available"
    elif not status and c.get("status") == "completed":
        status = "unavailable"
    return {
        "id": c["id"],
        "lead_id": c.get("lead_id"),
        "persona_name": c.get("persona_name"),
        "lead_name": c.get("lead_name"),
        "phone_number": c.get("phone_number"),
        "lead_type": c.get("lead_type"),
        "status": c.get("status"),
        "outcome": c.get("outcome"),
        "appointment_requested": bool(c.get("appointment_requested")),
        "summary": c.get("summary"),
        "has_transcript": bool(c.get("transcript")),
        "recording_status": status,
        "recording_duration_seconds": c.get("recording_duration_seconds"),
        # Auth proxy paths only — never the stored Vapi/R2 URL.
        "recording_url": f"/api/voice-calls/{c['id']}/recording" if can_play else None,
        "transcript_url": f"/api/voice-calls/{c['id']}/transcript" if c.get("transcript") else None,
        "created_at": c.get("created_at"),
        "completed_at": c.get("completed_at"),
    }


def _serve_voice_call_recording(call_id, user_id):
    call = db.get_voice_call(call_id, user_id)
    if not call:
        return jsonify({"error": "Call not found."}), 404
    if not call.get("provider_call_id"):
        return jsonify({
            "error": "Recording unavailable",
            "recording_status": call.get("recording_status") or "unavailable",
        }), 404
    if not db.voice_call_has_recording(call) and call.get("recording_status") == "not_enabled":
        return jsonify({
            "error": "Recording was not enabled for this call",
            "recording_status": "not_enabled",
        }), 404
    if not db.voice_call_has_recording(call) and call.get("recording_status") == "processing":
        return jsonify({
            "error": "Recording processing",
            "recording_status": "processing",
        }), 404
    if not db.voice_call_has_recording(call):
        return jsonify({
            "error": "Recording unavailable",
            "recording_status": call.get("recording_status") or "unavailable",
        }), 404

    try:
        download_url = get_voice_provider().get_recording_download_url(call["provider_call_id"])
    except VoiceProviderError as exc:
        logger.warning("Recording fetch failed for call %s: %s", call_id, exc)
        return jsonify({
            "error": "Recording unavailable",
            "detail": str(exc),
            "recording_status": "unavailable",
        }), 503

    return redirect(download_url, code=302)


@app.route("/voice/calls")
@auth.subscription_required
def voice_calls():
    user = auth.get_current_user()
    calls = db.list_voice_calls(user["id"])
    return jsonify({"calls": [_voice_call_public_dict(c) for c in calls]})


@app.route("/voice/calls/<int:call_id>/recording")
@auth.subscription_required
def voice_call_recording(call_id):
    user = auth.get_current_user()
    return _serve_voice_call_recording(call_id, user["id"])


@app.route("/api/voice-calls/<int:call_id>/recording")
@auth.subscription_required
def api_voice_call_recording(call_id):
    user = auth.get_current_user()
    return _serve_voice_call_recording(call_id, user["id"])


@app.route("/api/voice-calls/<int:call_id>/transcript")
@auth.subscription_required
def api_voice_call_transcript(call_id):
    user = auth.get_current_user()
    call = db.get_voice_call(call_id, user["id"])
    if not call:
        return jsonify({"error": "Call not found."}), 404
    if not call.get("transcript"):
        return jsonify({"error": "Transcript unavailable."}), 404
    return jsonify({
        "call_id": call["id"],
        "transcript": call.get("transcript"),
        "summary": call.get("summary"),
        "completed_at": call.get("completed_at"),
        "recording_duration_seconds": call.get("recording_duration_seconds"),
    })


@app.route("/account/business-profile", methods=["GET", "PUT"])
@auth.subscription_required
def business_profile():
    user = auth.get_current_user()
    if request.method == "GET":
        profile = db.get_business_profile(user["id"]) or {
            "agent_name": "",
            "phone_number": "",
            "brokerage_name": "",
            "company_name": "",
            "timezone": "America/Denver",
        }
        return jsonify({"profile": profile})

    data = request.get_json(silent=True) or {}
    profile = db.update_business_profile(
        user["id"],
        agent_name=str(data.get("agent_name") or ""),
        phone_number=str(data.get("phone_number") or ""),
        brokerage_name=str(data.get("brokerage_name") or ""),
        company_name=str(data.get("company_name") or ""),
        timezone=str(data.get("timezone") or "") or None,
    )
    return jsonify({"ok": True, "profile": profile})


@app.route("/settings/business-profile")
@auth.subscription_required
def business_profile_settings_page():
    user = auth.get_current_user()
    profile = db.get_business_profile(user["id"]) or {
        "agent_name": "",
        "phone_number": "",
        "brokerage_name": "",
        "company_name": "",
        "timezone": "America/Denver",
    }
    return render_template(
        "business_profile_settings.html",
        email=user["email"],
        has_billing_portal=bool(user.get("stripe_customer_id")),
        needs_billing_attention=auth.user_needs_billing_attention(user),
        active_nav="business-profile",
        profile=profile,
        product_name=config.PRODUCT_NAME,
    )


@app.route("/voice/calls", methods=["POST"])
@auth.subscription_required
@limiter.limit(lambda: f"{config.VOICE_DAILY_CALL_LIMIT} per day", key_func=_user_rate_limit_key)
def start_voice_call():
    user = auth.get_current_user()
    data = request.get_json(silent=True)
    cleaned, error = validate_voice_call_payload(data)
    if error:
        return jsonify({"error": error}), 400

    persona = db.get_voice_persona(cleaned["persona_id"], user["id"])
    if not persona:
        return jsonify({"error": "Selected persona was not found."}), 404

    # Optional CRM lead enrichment — ownership checked server-side.
    if cleaned.get("lead_id"):
        lead = db.get_lead(cleaned["lead_id"], user["id"])
        if not lead:
            return jsonify({"error": "Selected lead was not found."}), 404
        cleaned["lead_name"] = cleaned.get("lead_name") or lead.get("name") or ""
        cleaned["property_interest"] = (
            cleaned.get("property_interest") or lead.get("property_interest") or ""
        )
        if not cleaned.get("lead_context"):
            note_bits = [lead.get("notes"), lead.get("next_action"), lead.get("lead_type")]
            cleaned["lead_context"] = " | ".join(bit for bit in note_bits if bit)[:1500]

    profile = db.get_business_profile(user["id"]) or {}
    variable_values = build_vapi_variable_values(profile, cleaned)
    validation_error = validate_vapi_variable_values(variable_values)
    if validation_error:
        return jsonify({"error": validation_error}), 400
    log_variable_values_presence(variable_values)

    # Shared CRM lead upsert (same as SMS) — match by user + E.164 phone.
    lead_id, _created, lead = upsert_crm_lead(
        user["id"],
        cleaned["phone_number"],
        cleaned,
        source=VOICE_SOURCE,
        initial_status="new",
        touch_call=False,
        assigned_user_id=user["id"],
    )
    cleaned["lead_id"] = lead_id

    # Phase III-3 (Q5): voice consults the outreach ledger at
    # call-start. Reason = normalized call_purpose, empty ->
    # "voice_follow_up". A hit refuses with 409 + audit + timeline
    # evidence; the provider is never called. Live verification is
    # SMS-only; the channel-agnostic property is suite-covered.
    from harness.outreach_ledger import (
        check_outreach_allowed,
        format_prior_outreach,
        record_outreach,
        update_outreach_status,
        write_duplicate_refusal_evidence,
    )

    _raw_purpose = (cleaned.get("call_purpose") or "").strip()
    voice_reason_norm = (
        crm_db.normalize_follow_up_reason(_raw_purpose)
        if _raw_purpose
        else "voice_follow_up"
    )
    voice_allowed, voice_conflicting, _voice_scope = check_outreach_allowed(
        user["id"], lead_id, voice_reason_norm
    )
    if not voice_allowed:
        write_duplicate_refusal_evidence(
            user["id"],
            lead_id,
            voice_conflicting,
            tool="outreach_ledger",
            action="voice_call_blocked",
        )
        return jsonify(
            {
                "error": (
                    "Duplicate outreach refused: "
                    f"{format_prior_outreach(voice_conflicting)}"
                ),
                "lead_id": lead_id,
            }
        ), 409

    call_id = db.create_voice_call(
        user_id=user["id"],
        persona_id=persona["id"],
        provider=config.VOICE_PROVIDER,
        direction="outbound",
        data=cleaned,
    )
    voice_ledger_id = record_outreach(
        user["id"],
        lead_id=lead_id,
        channel="voice",
        reason=_raw_purpose or "voice_follow_up",
        reason_norm=voice_reason_norm,
        phone_normalized=normalize_phone_e164(cleaned["phone_number"]),
        status="scheduled",
        voice_call_id=call_id,
    )
    prompt = build_voice_call_prompt(persona, cleaned)
    # Universal spend cap: never start a billable Vapi call on a capped tenant.
    cap_response = _spend_cap_error_response(user["id"])
    if cap_response is not None:
        if voice_ledger_id is not None:
            update_outreach_status(voice_ledger_id, status="dead_letter")
        return cap_response
    try:
        result = get_voice_provider().start_outbound_call(
            call_id, cleaned, persona, prompt, variable_values=variable_values
        )
        db.update_voice_call_provider(call_id, result["provider_call_id"], "started")
        if voice_ledger_id is not None:
            update_outreach_status(
                voice_ledger_id,
                status="sent",
                sent_at=datetime.now(timezone.utc).isoformat(),
            )
        # Vapi bills per minute; the real duration is unknown at start, so
        # record a 1-minute minimum now (placeholder rate, ESTIMATE) and
        # true up longer calls from the end-of-call webhook.
        try:
            from harness.costs import record_vapi_call

            record_vapi_call(
                user["id"],
                correlation_id=str(result.get("provider_call_id") or call_id),
            )
        except Exception:
            logger.warning("vapi cost recording failed call_id=%s", call_id)
        if normalize_lead_status(lead.get("status")) == "new":
            crm_db.set_lead_status(
                user["id"], lead_id, "attempting_contact", from_automation=True
            )
        record_voice_call_started(
            user["id"],
            lead_id,
            call_id,
            phone_number=cleaned["phone_number"],
            provider_call_id=result.get("provider_call_id"),
        )
    except VoiceProviderError as exc:
        logger.warning("Voice call failed to start: %s", type(exc).__name__)
        db.update_voice_call_provider(call_id, None, "failed")
        if voice_ledger_id is not None:
            update_outreach_status(voice_ledger_id, status="dead_letter")
        crm_db.add_lead_activity(
            lead_id,
            user["id"],
            "voice_call_failed",
            "AI call could not be placed",
            {"voice_call_id": call_id, "status": "failed"},
            actor_user_id=user["id"],
        )
        return jsonify({"error": str(exc), "lead_id": lead_id, "id": call_id}), 503

    return jsonify({
        "id": call_id,
        "lead_id": lead_id,
        "provider_call_id": result["provider_call_id"],
        "status": "started",
    }), 201


@app.route("/sms/messages")
@auth.subscription_required
def sms_messages():
    user = auth.get_current_user()
    filtered_lead_id = None
    lead_id_raw = request.args.get("lead_id")
    if lead_id_raw not in (None, ""):
        try:
            filtered_lead_id = int(lead_id_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid lead_id."}), 400
        if not db.get_lead(filtered_lead_id, user["id"]):
            return jsonify({"error": "Lead not found."}), 404
    messages = db.list_sms_messages(
        user["id"], visible_only=True, lead_id=filtered_lead_id
    )
    provider = get_sms_provider()
    latest = db.latest_failed_sms_error(user["id"])
    latest_code = parse_provider_code_from_error_message(
        (latest or {}).get("error_message")
    )
    if hasattr(provider, "configuration_status"):
        status = provider.configuration_status(
            latest_error_code=latest_code,
            latest_error_message=(latest or {}).get("error_message"),
        )
    else:
        status = provider.get_sender_information()
    status["sms_provider"] = getattr(provider, "name", config.SMS_PROVIDER)
    status["provider"] = status.get("provider") or status["sms_provider"]
    from sms_authorization import (
        TOLL_FREE_VERIFICATION_UI_MSG,
        _resolved_transport_is_mock,
        get_telnyx_toll_free_verification_status,
        is_sms_sending_enabled,
        is_telnyx_toll_free_verified,
    )

    sending_enabled = bool(status.get("sms_sending_enabled", is_sms_sending_enabled()))
    status["sms_sending_enabled"] = sending_enabled
    if _resolved_transport_is_mock():
        # Mock transport: no real Telnyx send happens, so toll-free
        # verification is vacuous — the same waiver pattern as
        # check_telnyx_toll_free_send_allowed and is_sms_sending_enabled.
        # The composer JS needs BOTH parts to enable Send: blocked False
        # AND a 'verified' signal (templates/index.html, loadSmsMessages).
        # On production the resolved transport is real Telnyx, so this
        # branch cannot fire there.
        verification_status = "verified"
        status["toll_free_verification_status"] = "verified"
        status["toll_free_verified"] = True
        verification_blocked = False
    else:
        verification_status = status.get("toll_free_verification_status")
        if verification_status is None and (config.SMS_PROVIDER or "").lower() == "telnyx":
            verification_status = get_telnyx_toll_free_verification_status() or "unknown"
            status["toll_free_verification_status"] = verification_status
        verification_blocked = (
            (config.SMS_PROVIDER or "").lower() == "telnyx"
            and not is_telnyx_toll_free_verified()
        )
    return jsonify({
        "send_configured": bool(status.get("send_configured", provider.is_configured())),
        "sms_sending_enabled": sending_enabled,
        "toll_free_verification_status": verification_status,
        "toll_free_verification_blocked": verification_blocked,
        "verification_block_message": (
            TOLL_FREE_VERIFICATION_UI_MSG if verification_blocked else None
        ),
        "coach_configured": sms_coach.is_configured(),
        "sms_provider": status["sms_provider"],
        "provider_status": status,
        # Legacy key retained for older clients; UI prefers provider_status.
        "twilio_status": status if status.get("provider") == "twilio" else None,
        "filtered_lead_id": filtered_lead_id,
        "messages": [
            {
                "id": m["id"],
                "lead_id": m.get("lead_id"),
                "persona_name": m.get("persona_name"),
                "lead_name": m.get("lead_name"),
                "phone_number": m.get("phone_number"),
                "lead_type": m.get("lead_type"),
                "direction": m.get("direction"),
                "status": m.get("status"),
                "message_body": m.get("message_body"),
                "error_message": m.get("error_message"),
                "created_at": m.get("created_at"),
                "sent_at": m.get("sent_at"),
            }
            for m in messages
        ],
    })


@app.route("/sms/status")
@auth.subscription_required
def sms_status():
    """Account-owner SMS configuration / latest send error (no secrets)."""
    user = auth.get_current_user()
    provider = get_sms_provider()
    latest = db.latest_failed_sms_error(user["id"])
    latest_code = parse_provider_code_from_error_message(
        (latest or {}).get("error_message")
    )
    if hasattr(provider, "configuration_status"):
        payload = provider.configuration_status(
            latest_error_code=latest_code,
            latest_error_message=(latest or {}).get("error_message"),
        )
    else:
        payload = provider.get_sender_information()
        payload["latest_error_code"] = latest_code
        payload["latest_error_message"] = (latest or {}).get("error_message")
    payload["provider"] = getattr(provider, "name", config.SMS_PROVIDER)
    payload["sms_provider"] = payload["provider"]
    payload["trial_mode"] = bool(getattr(config, "TELNYX_TRIAL_MODE", False)) and (
        (config.SMS_PROVIDER or "").lower() == "telnyx"
    )
    payload["trial_message"] = (
        "Telnyx trial mode is active. Messages can only be sent to the verified test phone number."
        if payload.get("trial_mode")
        else None
    )
    latest_outbound = None
    for m in db.list_sms_messages(user["id"], limit=20) or []:
        if (m.get("direction") or "outbound") == "outbound":
            latest_outbound = m
            break
    payload["latest_send_status"] = (latest_outbound or {}).get("status") or "none"
    # Never echo secrets even if misconfigured upstream.
    for secret_key in (
        "api_key",
        "public_key",
        "auth_token",
        "account_sid",
        "messaging_service_sid",
    ):
        payload.pop(secret_key, None)
    return jsonify(payload)


@app.route("/sms/leads")
@auth.subscription_required
def sms_leads():
    user = auth.get_current_user()
    leads = db.list_leads(user["id"])
    return jsonify({
        "leads": [
            {
                "id": lead["id"],
                "name": lead.get("name"),
                "phone_number": lead.get("phone_number"),
                "lead_type": lead.get("lead_type"),
                "property_interest": lead.get("property_interest"),
                "status": lead.get("status"),
                "next_action": lead.get("next_action"),
                "follow_up_at": lead.get("follow_up_at"),
                "message_count": lead.get("message_count") or 0,
                "updated_at": lead.get("updated_at"),
            }
            for lead in leads
        ]
    })


@app.route("/sms/leads/<int:lead_id>")
@auth.subscription_required
def sms_lead_detail(lead_id):
    user = auth.get_current_user()
    lead = db.get_lead(lead_id, user["id"])
    if not lead:
        return jsonify({"error": "Lead not found."}), 404
    return jsonify({"lead": lead})


@app.route("/api/crm/leads/<int:lead_id>/outreach-ledger")
@auth.subscription_required
def crm_lead_outreach_ledger(lead_id):
    """Read-only outreach ledger for one lead (Phase III-3, §8.1).

    Returns the tenant-scoped ledger rows for the lead, newest first —
    the same evidence the duplicate guard consults. No new page; the
    timeline entries carry the refusal evidence.
    """
    from harness.outreach_ledger import list_outreach_for_lead

    user = auth.get_current_user()
    lead = db.get_lead(lead_id, user["id"])
    if not lead:
        return jsonify({"error": "Lead not found."}), 404
    return jsonify({
        "lead_id": lead_id,
        "rows": list_outreach_for_lead(user["id"], lead_id),
    })


@app.route("/sms/leads/<int:lead_id>/messages")
@auth.subscription_required
def sms_lead_messages(lead_id):
    user = auth.get_current_user()
    lead = db.get_lead(lead_id, user["id"])
    if not lead:
        return jsonify({"error": "Lead not found."}), 404
    messages = db.list_lead_messages(user["id"], lead_id, visible_only=True)
    return jsonify({
        "lead": {
            "id": lead["id"],
            "name": lead.get("name"),
            "phone_number": lead.get("phone_number"),
            "status": lead.get("status"),
            "next_action": lead.get("next_action"),
            "follow_up_at": lead.get("follow_up_at"),
        },
        "messages": [
            {
                "id": m["id"],
                "direction": m.get("direction"),
                "status": m.get("status"),
                "message_body": m.get("message_body"),
                "created_at": m.get("created_at"),
                "sent_at": m.get("sent_at"),
            }
            for m in messages
        ],
    })


@app.route("/sms/inbox")
@auth.subscription_required
def sms_inbox():
    import json as _json

    user = auth.get_current_user()
    insights = db.list_pending_insights(user["id"])
    items = []
    for item in insights:
        raw = {}
        try:
            raw = _json.loads(item.get("raw_json") or "{}")
        except (TypeError, _json.JSONDecodeError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        items.append({
            "kind": "escalation",
            "id": item["id"],
            "lead_id": item["lead_id"],
            "lead_name": item.get("lead_name"),
            "phone_number": item.get("phone_number"),
            "lead_status": item.get("lead_status"),
            "inbound_body": item.get("inbound_body"),
            "summary": item.get("summary"),
            "intent": item.get("intent"),
            "next_best_step": item.get("next_best_step") or raw.get("recommended_next_action"),
            "recommended_action": item.get("recommended_action") or raw.get("recommended_next_action"),
            "suggested_reply": item.get("suggested_reply") or raw.get("draft_reply"),
            "home_value_pitch": item.get("home_value_pitch") or raw.get("home_value_pitch"),
            "confidence_score": item.get("confidence_score") if item.get("confidence_score") is not None else raw.get("confidence"),
            "requires_manual_review": True,
            "escalation_topics": [
                t for t in str(item.get("escalation_topics") or "").split(",") if t
            ],
            "suggested_message_id": item.get("suggested_message_id"),
            "created_at": item.get("created_at"),
        })
    for row in crm_db.list_recent_ai_sms_activity(user["id"], limit=15):
        items.append(row)
    return jsonify({
        "coach_configured": sms_coach.is_configured(),
        "items": items,
    })


@app.route("/sms/suggestions/<int:insight_id>/dismiss", methods=["POST"])
@auth.subscription_required
def dismiss_sms_suggestion(insight_id):
    user = auth.get_current_user()
    insight = db.get_insight(insight_id, user["id"])
    if not insight:
        return jsonify({"error": "Suggestion not found."}), 404
    db.update_insight_status(insight_id, user["id"], "dismissed")
    if insight.get("suggested_message_id"):
        db.update_sms_message_send_result(
            insight["suggested_message_id"],
            status="dismissed",
            error_message="Dismissed by agent.",
        )
    return jsonify({"ok": True, "status": "dismissed"})


@app.route("/sms/suggestions/<int:insight_id>/send", methods=["POST"])
@auth.subscription_required
@limiter.limit(lambda: f"{config.SMS_DAILY_LIMIT} per day", key_func=_user_rate_limit_key)
def send_sms_suggestion(insight_id):
    """Escalated AI reply that still requires an agent send. Routine replies auto-send."""
    user = auth.get_current_user()
    data = request.get_json(silent=True) or {}
    if not data.get("compliance_confirmed"):
        return jsonify({"error": "Certify contact SMS consent before sending."}), 400

    insight = db.get_insight(insight_id, user["id"])
    if not insight:
        return jsonify({"error": "Suggestion not found."}), 404

    existing_ai = db.get_sent_ai_outbound_for_inbound(insight.get("inbound_message_id"))
    if existing_ai:
        db.consume_pending_suggestion_after_auto_reply(
            user["id"],
            insight_id,
            insight.get("suggested_message_id"),
        )
        lead = db.get_lead(insight["lead_id"], user["id"]) or {}
        return jsonify({
            "ok": True,
            "already_sent": True,
            "id": existing_ai.get("id"),
            "lead_id": insight.get("lead_id"),
            "status": existing_ai.get("status"),
            "provider_message_id": existing_ai.get("provider_message_id"),
            "message_body": existing_ai.get("message_body"),
            "consent_status": "confirmed",
            "opt_out_status": lead.get("opt_out_status") or "active",
            "sent_at": existing_ai.get("sent_at") or existing_ai.get("created_at"),
        }), 200

    if insight.get("status") != "pending":
        return jsonify({"error": "Suggestion not found or already handled."}), 404

    if insight.get("requires_manual_review") and not data.get("force_send_after_review"):
        return jsonify({
            "error": (
                "This reply was escalated for manual handling "
                "(legal, financing, negotiation, fair housing, complaint, or uncertain facts). "
                "Review carefully, then confirm send again."
            ),
            "requires_manual_review": True,
            "escalation_topics": [
                t for t in str(insight.get("escalation_topics") or "").split(",") if t
            ],
        }), 409

    message_body = str(data.get("message_body") or insight.get("suggested_reply") or "").strip()[:480]
    if not message_body:
        return jsonify({"error": "Suggested reply is empty."}), 400

    use_pitch = bool(data.get("use_home_value_pitch"))
    if use_pitch and insight.get("home_value_pitch"):
        message_body = str(insight["home_value_pitch"]).strip()[:480]

    lead = db.get_lead(insight["lead_id"], user["id"])
    if not lead:
        return jsonify({"error": "Lead not found."}), 404
    if (lead.get("opt_out_status") or "active") == "opted_out":
        return jsonify({"error": "This lead opted out. Do not send SMS."}), 403
    if not data.get("compliance_confirmed"):
        return jsonify({"error": "Confirm contact SMS consent certification before sending."}), 400

    from sms_outbound import send_authorized_sms

    suggested_id = insight.get("suggested_message_id")
    if suggested_id:
        db.update_sms_message_send_result(suggested_id, status="draft", error_message=None)
        db.update_sms_message_body(suggested_id, user["id"], message_body, direction="outbound")

    result, err, status = send_authorized_sms(
        user["id"],
        lead["id"],
        message_body,
        source_page="sms_suggestion",
        compliance_confirmed=True,
        message_id=suggested_id,
        schedule_if_quiet=bool(data.get("schedule_if_quiet") or data.get("schedule_quiet_hours")),
    )
    if err:
        return jsonify({"error": err, **(result or {})}), status

    db.update_insight_status(insight_id, user["id"], "sent")
    db.record_tool_usage(user["id"], "ai_sms", "suggestion_sent")
    return jsonify({
        "ok": True,
        **result,
        "consent_status": "confirmed",
        "opt_out_status": lead.get("opt_out_status") or "active",
        "sent_at": datetime.now(timezone.utc).isoformat(),
    }), 201


@app.route("/sms/generate", methods=["POST"])
@auth.subscription_required
@limiter.limit("20 per minute", key_func=_user_rate_limit_key)
def generate_sms():
    user = auth.get_current_user()
    data = request.get_json(silent=True)
    cleaned, error = validate_sms_generate_payload(data)
    if error:
        return jsonify({"error": error}), 400

    persona = db.get_voice_persona(cleaned["persona_id"], user["id"])
    if not persona:
        return jsonify({"error": "Selected persona was not found."}), 404

    # Universal spend cap: never burn a model call on a capped tenant.
    correlation_id = f"web-{secrets.token_hex(8)}"
    cap_response = _spend_cap_error_response(user["id"])
    if cap_response is not None:
        return cap_response

    try:
        message = client.messages.create(
            model=config.CLAUDE_MODEL,
            max_tokens=300,
            messages=[{"role": "user", "content": build_sms_prompt(persona, cleaned)}],
        )
        _record_generation_cost(
            user["id"], "sms_generation", message, config.CLAUDE_MODEL,
            correlation_id=correlation_id,
        )
        body = _message_text(message).strip().strip('"').strip("'")
        db.record_tool_usage(user["id"], "ai_sms", "generated")
        return jsonify({"message_body": body})
    except Exception:
        logger.exception("SMS generation failed")
        return jsonify({"error": "Could not generate SMS. Please try again."}), 500


def _draft_verified_facts(user_id, lead):
    """VERIFIED FACTS block for a custom-reply draft (criterion 6).

    Only facts the app actually holds. There is no live
    listing-availability source, so home availability is always unknown.
    Best-effort: appointment reads never block the draft.
    """
    from sms_prompts import build_verified_facts_block

    open_requests = []
    confirmed_requests = []
    try:
        from harness.appointment_requests import (
            list_pending_requests,
            list_requests_for_lead,
        )

        open_requests = list_pending_requests(user_id, lead["id"])
        confirmed_requests = [
            r
            for r in list_requests_for_lead(user_id, lead["id"])
            if (r or {}).get("status") == "confirmed"
        ]
    except Exception as exc:
        logger.warning("custom reply draft appointment facts unavailable: %s", exc)
    try:
        timezone_name = db.get_user_timezone(user_id)
    except Exception:
        timezone_name = None
    return build_verified_facts_block(
        open_requests,
        confirmed_requests,
        lead.get("property_interest"),
        timezone_name=timezone_name or "America/Denver",
    )


@app.route("/sms/draft-reply", methods=["POST"])
@auth.subscription_required
@limiter.limit("20 per minute", key_func=_user_rate_limit_key)
def draft_sms_reply():
    """Draft a reply to a lead's incoming SMS with Claude (drafting only).

    Custom SMS reply drafts (Ren's spec): the agent reviews, edits, and
    sends the draft through the existing composer Send path. This endpoint
    writes NOTHING to the database — no message, approval, template,
    ledger, or lead row — so generating a draft can never send, save, or
    approve anything. The only persistence is the Anthropic cost recording
    inside ``sms_coach.analyze_inbound_reply`` (the single recording
    point for a coach call). Drafting is allowed for an opted-out lead
    (it sends nothing); the response flags ``opted_out`` so the UI can
    warn that the reply cannot be sent, and the existing send path
    refuses the send server-side.
    """
    user = auth.get_current_user()
    data = request.get_json(silent=True) or {}
    try:
        lead_id = int(data.get("lead_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Select a lead to draft a reply for."}), 400
    lead = db.get_lead(lead_id, user["id"])
    if not lead:
        return jsonify({"error": "Lead not found."}), 404
    messages = db.list_lead_messages(user["id"], lead_id)
    inbound = None
    inbound_message_id = data.get("inbound_message_id")
    if inbound_message_id is not None:
        try:
            inbound_message_id = int(inbound_message_id)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid message."}), 400
        for msg in messages:
            if msg["id"] == inbound_message_id:
                inbound = msg
                break
        if inbound is None or (inbound.get("direction") or "").lower() != "inbound":
            return jsonify(
                {"error": "Selected message is not an incoming SMS for this lead."}
            ), 400
    else:
        for msg in reversed(messages):
            if (msg.get("direction") or "").lower() == "inbound":
                inbound = msg
                break
    if inbound is None:
        return jsonify({"error": "No incoming message to reply to."}), 400
    inbound_text = inbound.get("message_body") or ""

    # Best-effort context (Phase III-5 pattern): approved templates +
    # read-only recall. A failure here must not block the draft.
    approved_templates = []
    recall_context = ""
    try:
        from harness.memory import build_recall_context
        from harness.templates_db import list_approved_templates

        approved_templates = list_approved_templates(user["id"], channel="sms")
        recall_context = build_recall_context(user["id"], lead_id)
    except Exception as exc:
        logger.warning("custom reply draft context unavailable: %s", exc)

    from sms_prompts import build_inbound_reply_analysis_prompt

    prompt = build_inbound_reply_analysis_prompt(
        lead,
        messages,
        inbound_text,
        approved_templates=approved_templates,
        recall_context=recall_context,
        draft_only=True,
        verified_facts=_draft_verified_facts(user["id"], lead),
    )

    # Spend-cap reservation (sms_inbound.py pattern): reserve an
    # upper-bound estimate before the model call; a refused reservation
    # is a 402 with no model call. The reservation is released after the
    # coach call (and its cost recording) in the finally below.
    correlation_id = f"draft-reply-{secrets.token_hex(8)}"
    reservation_made = False
    try:
        from harness.costs import (
            SPEND_CAP_REACHED_MESSAGE,
            estimate_anthropic_call_micros,
            reserve_spend,
        )

        if not reserve_spend(
            user["id"],
            estimate_anthropic_call_micros(config.CLAUDE_MODEL, len(prompt)),
            correlation_id,
        ):
            return jsonify({"error": SPEND_CAP_REACHED_MESSAGE}), 402
        reservation_made = True
    except Exception:
        reservation_made = False  # fail open on reservation errors
    try:
        analysis = sms_coach.analyze_inbound_reply(
            prompt,
            user_id=user["id"],
            correlation_id=correlation_id,
        )
    except sms_coach.SmsCoachError:
        logger.warning("custom reply draft failed lead_id=%s", lead_id)
        return jsonify({"error": "Could not draft a reply. Please try again."}), 500
    finally:
        if reservation_made:
            try:
                from harness.costs import release_reservation

                release_reservation(user["id"], correlation_id)
            except Exception:
                pass

    # template_id/template_name are informational only (which approved
    # template the draft used, if any) — they never authorise anything.
    template_id = analysis.get("template_id")
    template_name = None
    if template_id is not None:
        try:
            from harness.templates_db import get_template

            tpl = get_template(user["id"], template_id)
            if tpl and tpl.get("status") == "approved":
                template_name = tpl.get("name")
            else:
                template_id = None
        except Exception:
            template_id = None
    return jsonify(
        {
            "lead_id": lead_id,
            "inbound_message_id": inbound["id"],
            "draft_reply": analysis.get("draft_reply") or "",
            "template_id": template_id,
            "template_name": template_name,
            "escalation_topics": analysis.get("escalation_topics") or [],
            "sensitive_topic": bool(analysis.get("sensitive_topic")),
            "requires_manual_review": bool(analysis.get("requires_manual_review")),
            "opted_out": (lead.get("opt_out_status") or "active") == "opted_out",
        }
    )


@app.route("/sms/messages", methods=["POST"])
@auth.subscription_required
@limiter.limit(lambda: f"{config.SMS_DAILY_LIMIT} per day", key_func=_user_rate_limit_key)
def send_sms_message():
    user = auth.get_current_user()
    data = request.get_json(silent=True)
    cleaned, error = validate_sms_send_payload(data)
    if error:
        return jsonify({
            "error": error,
            "stage": "validation",
            "error_category": "validation",
            "to_number": (data or {}).get("phone_number"),
        }), 400

    persona = db.get_voice_persona(cleaned["persona_id"], user["id"])
    if not persona:
        return jsonify({
            "error": "Selected persona was not found.",
            "stage": "validation",
            "error_category": "not_found",
        }), 404

    from lead_service import SMS_SOURCE, normalize_phone_e164
    from sms_outbound import send_authorized_sms

    normalized_to = normalize_phone_e164(cleaned["phone_number"])
    cleaned["phone_number"] = normalized_to
    try:
        lead_id, _created, _lead = upsert_crm_lead(
            user["id"],
            normalized_to,
            cleaned,
            source=SMS_SOURCE,
            touch_sms=True,
            assigned_user_id=user["id"],
        )
    except Exception:
        import uuid as _uuid

        correlation_id = _uuid.uuid4().hex[:12]
        logger.exception(
            "SMS lead upsert failed correlation_id=%s user_id=%s to=%s",
            correlation_id,
            user["id"],
            normalized_to,
        )
        return jsonify({
            "error": (
                "TopAI could not prepare the SMS send. "
                f"Reference: {correlation_id}."
            ),
            "stage": "database",
            "error_category": "database_error",
            "correlation_id": correlation_id,
            "to_number": normalized_to,
            "send_status": "failed",
        }), 500

    provider = get_sms_provider()
    if not cleaned.get("send_now"):
        message_id = db.create_sms_message(
            user_id=user["id"],
            persona_id=persona["id"],
            provider=config.SMS_PROVIDER,
            data=cleaned,
            status="draft",
            lead_id=lead_id,
            direction="outbound",
            consent_status="unknown",
            opt_out_status="active",
        )
        db.record_tool_usage(user["id"], "ai_sms", "saved")
        from sms_authorization import is_sms_sending_enabled

        return jsonify({
            "id": message_id,
            "lead_id": lead_id,
            "status": "draft",
            "message_body": cleaned["message_body"],
            "to_number": normalized_to,
            "send_configured": provider.is_configured(),
            "sms_sending_enabled": is_sms_sending_enabled(),
        }), 201

    from sms_authorization import check_telnyx_toll_free_send_allowed

    toll_ok, toll_err = check_telnyx_toll_free_send_allowed()
    if not toll_ok:
        return jsonify({
            "error": toll_err,
            "stage": "validation",
            "error_category": "toll_free_verification",
            "to_number": normalized_to,
            "send_status": "failed",
        }), 403

    result, err, status = send_authorized_sms(
        user["id"],
        lead_id,
        cleaned["message_body"],
        source_page="ai_sms_compose",
        compliance_confirmed=True,
        persona_id=persona["id"],
        schedule_if_quiet=bool(
            (data or {}).get("schedule_if_quiet") or (data or {}).get("schedule_quiet_hours")
        ),
    )
    if err:
        body = {"error": err, **(result or {})}
        body.setdefault("to_number", normalized_to)
        return jsonify(body), status
    db.record_tool_usage(user["id"], "ai_sms", "sent")
    return jsonify({
        **result,
        "send_configured": True,
        "sms_sending_enabled": True,
        "to_number": (result or {}).get("to_number") or normalized_to,
    }), status


@app.route("/sms/test", methods=["POST"])
@auth.subscription_required
@limiter.limit("5 per minute", key_func=_user_rate_limit_key)
def sms_test_send():
    """Manual test send, gated by the harness policy and delivered via a
    durable job. Nothing sends inline in this handler: it validates the
    payload, creates a draft message row, enqueues one
    ``manual_sms_send`` job and returns 202 with the job id. The worker
    re-checks the gate (mode, consent, suppression, quiet hours, rate
    limits, spend cap) immediately before any send; in Drafts Only (or
    paused) the job drafts and sends nothing. A manual double-submit
    (same destination + text within the same minute) enqueues once —
    the idempotency key dedupes it to the first job.
    """
    user = auth.get_current_user()
    data = request.get_json(silent=True)
    cleaned, error = validate_sms_test_payload(data)
    if error:
        return jsonify({"ok": False, "error": error}), 400

    from sms_authorization import check_telnyx_toll_free_send_allowed, check_telnyx_trial_destination

    toll_ok, toll_err = check_telnyx_toll_free_send_allowed()
    if not toll_ok:
        return jsonify({"ok": False, "error": toll_err}), 403

    existing_lead = db.get_lead_by_phone(user["id"], cleaned["to"])
    if existing_lead:
        if not data.get("compliance_confirmed"):
            return jsonify({
                "ok": False,
                "error": "Confirm contact SMS consent certification before sending to a CRM lead.",
            }), 400
        lead_id = existing_lead["id"]
        lead_name = existing_lead.get("name") or "SMS Test"
        lead_type = existing_lead.get("lead_type")
    else:
        # Trial destinations only for non-lead test numbers; leads are
        # real contacts and are not trial-checked (as before).
        trial_ok, trial_err = check_telnyx_trial_destination(cleaned["to"])
        if not trial_ok:
            return jsonify({"ok": False, "error": trial_err, "provider": "telnyx"}), 403
        lead_id = None
        lead_name = "SMS Test"
        lead_type = "test"

    message_id = db.create_sms_message(
        user_id=user["id"],
        persona_id=None,
        provider=config.SMS_PROVIDER,
        data={
            "lead_name": lead_name,
            "phone_number": cleaned["to"],
            "lead_type": lead_type,
            "message_body": cleaned["message"],
            "desired_outcome": "verify SMS connectivity",
        },
        status="draft",
        lead_id=lead_id,
        direction="outbound",
        consent_status="confirmed" if lead_id else "unknown",
        opt_out_status=(existing_lead or {}).get("opt_out_status") or "active",
    )

    # Enqueue the send; fail closed (503, nothing sent, nothing silently
    # dropped) when the durable queue itself is unavailable.
    import hashlib

    from harness.jobs import enqueue_job

    minute_bucket = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
    message_hash = hashlib.sha256(cleaned["message"].encode("utf-8")).hexdigest()[:16]
    idempotency_key = (
        f"manual-sms:{user['id']}:{cleaned['to']}:{message_hash}:{minute_bucket}"
    )
    try:
        job_id = enqueue_job(
            user["id"],
            "manual_sms_send",
            {
                "message_id": message_id,
                "lead_id": lead_id,
                "to": cleaned["to"],
                "compliance_confirmed": bool(data.get("compliance_confirmed")),
                "source_page": "sms_test",
            },
            idempotency_key=idempotency_key,
            correlation_id=f"sms-test:{message_id}",
        )
    except Exception:
        logger.exception("SMS test send enqueue failed tenant=%s", user["id"])
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Could not queue the send. Nothing was sent; please try again.",
                }
            ),
            503,
        )
    return (
        jsonify(
            {
                "ok": True,
                "queued": True,
                "job_id": job_id,
                "message_id": message_id,
                "to": cleaned["to"],
            }
        ),
        202,
    )


@app.route("/webhooks/telnyx/messaging", methods=["POST"])
@limiter.exempt
def telnyx_messaging_webhook():
    """Telnyx Messaging Profile API V2 webhook. Ed25519 signature required in production."""
    from sms_providers.telnyx import TelnyxSMSProvider
    import telnyx_webhooks as txwh

    logger.info("TELNYX_WEBHOOK_RECEIVED path=%s", request.path)
    provider = TelnyxSMSProvider()
    if not provider.validate_webhook(request):
        logger.warning("TELNYX_WEBHOOK_REJECTED reason=invalid_signature")
        return jsonify({"ok": False, "error": "Invalid webhook signature"}), 401
    logger.info("TELNYX_WEBHOOK_VERIFIED path=%s", request.path)
    payload = request.get_json(silent=True) or {}
    try:
        result, status = txwh.handle_messaging_webhook(payload, app=app)
        return jsonify(result), status
    except Exception:
        logger.exception("Telnyx webhook failed")
        # The webhook event was marked 'failed' and stays reprocessable, so a
        # 5xx makes Telnyx retry instead of silently dropping the message.
        return jsonify({"ok": False, "error": "processing_failed"}), 500


@app.route("/webhooks/simpletexting/inbound", methods=["POST"])
@app.route("/webhooks/simpletexting/delivery", methods=["POST"])
@app.route("/webhooks/simpletexting/unsubscribe", methods=["POST"])
@limiter.exempt
def simpletexting_webhooks():
    """SimpleTexting JSON webhooks. Auth via ?token=SIMPLETEXTING_WEBHOOK_SECRET."""
    from sms_providers.simpletexting import SimpleTextingSMSProvider
    import simpletexting_webhooks as stwh

    provider = SimpleTextingSMSProvider()
    if not provider.validate_webhook(request):
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    payload = request.get_json(silent=True)
    if payload is None:
        # Also accept form for legacy forwarding
        payload = {k: request.values.get(k) for k in request.values.keys()}
    path = request.path.rstrip("/")
    try:
        if path.endswith("/inbound"):
            result, status = stwh.handle_inbound(payload, app=app)
            return jsonify(result), status
        if path.endswith("/delivery"):
            result, status = stwh.handle_delivery(payload)
            return jsonify(result), status
        if path.endswith("/unsubscribe"):
            result, status = stwh.handle_unsubscribe(payload)
            return jsonify(result), status
    except Exception:
        logger.exception("SimpleTexting webhook failed")
        return jsonify({"ok": False}), 500
    return jsonify({"ok": False, "error": "unknown"}), 404


@app.route("/webhook/sms/inbound", methods=["POST"])
@app.route("/webhooks/twilio/sms", methods=["POST"])
@limiter.exempt
@validate_twilio_request
def sms_inbound_webhook():
    """
    Twilio inbound SMS webhook.

    Preferred production URL: POST {APP_URL}/webhooks/twilio/sms
    Legacy alias: POST {APP_URL}/webhook/sms/inbound

    Validates Twilio signature, acks immediately with empty TwiML, and never auto-sends.
    Claude coaching runs in a background thread after the ack path.
    """
    from sms_inbound import parse_inbound_form, process_inbound_sms

    payload = parse_inbound_form(request.form)
    message_sid = payload.get("message_sid")
    logger.info(
        "Inbound SMS webhook received sid=%s path=%s",
        message_sid or "none",
        request.path,
    )
    try:
        result = process_inbound_sms(payload, defer_coach=True, app=app)
        logger.info(
            "Inbound SMS webhook result sid=%s status=%s tenant=%s lead=%s duplicate=%s ignored=%s",
            message_sid or "none",
            "ok" if result.get("ok") else "ignored",
            result.get("owner_id"),
            result.get("lead_id"),
            bool(result.get("duplicate")),
            result.get("ignored"),
        )
    except Exception:
        logger.exception("Failed to process inbound SMS sid=%s", message_sid or "none")

    return _twiml_empty_response()


@app.route("/webhook/sms/status", methods=["POST"])
@limiter.exempt
@validate_twilio_request
def sms_status_webhook():
    """Twilio delivery-status webhook. Do not point Twilio here until this route is public."""
    message_sid = str(request.form.get("MessageSid") or "").strip()
    message_status = str(request.form.get("MessageStatus") or "").strip().lower()
    error_code = str(request.form.get("ErrorCode") or "").strip()

    if not message_sid:
        return jsonify({"received": True}), 200

    status_map = {
        "queued": "queued",
        "sending": "queued",
        "sent": "sent",
        "delivered": "delivered",
        "undelivered": "failed",
        "failed": "failed",
    }
    mapped = status_map.get(message_status)
    error_message = f"Delivery error {error_code}" if error_code and mapped == "failed" else None
    if mapped:
        db.update_sms_message_by_provider_id(
            message_sid,
            status=mapped,
            error_message=error_message,
        )
        if mapped == "failed":
            msg = db.get_sms_message_by_provider_id(message_sid)
            if msg and msg.get("user_id") and msg.get("lead_id"):
                crm_db.upsert_needs_attention(
                    msg["user_id"],
                    msg["lead_id"],
                    "delivery_failed",
                    priority="high",
                    source_ref_type="sms",
                    source_ref_id=msg.get("id"),
                )
                crm_db.add_lead_activity(
                    msg["lead_id"],
                    msg["user_id"],
                    "sms_delivery_failed",
                    "SMS delivery failed",
                    {"provider_message_id": message_sid, "error_code": error_code},
                )
    return jsonify({"received": True}), 200


def _twiml_empty_response():
    return (
        '<?xml version="1.0" encoding="UTF-8"?><Response></Response>',
        200,
        {"Content-Type": "text/xml; charset=utf-8"},
    )


@app.route("/webhook/voice", methods=["POST"])
@limiter.exempt
def voice_webhook():
    if config.VOICE_PROVIDER_WEBHOOK_SECRET:
        supplied = (
            request.headers.get("X-Voice-Webhook-Secret")
            or request.headers.get("X-Vapi-Secret")
            or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        )
        if supplied != config.VOICE_PROVIDER_WEBHOOK_SECRET:
            return jsonify({"error": "Invalid signature."}), 401

    payload = request.get_json(silent=True) or {}
    if is_vapi_tool_call_payload(payload):
        return jsonify(handle_vapi_tool_calls(payload)), 200

    normalized = normalize_voice_webhook(payload)
    if not normalized.get("provider_call_id") and not normalized.get("call_id"):
        return jsonify({"error": "Missing provider call ID."}), 400

    webhook_fields = {
        k: normalized.get(k)
        for k in (
            "call_id",
            "provider_call_id",
            "status",
            "outcome",
            "transcript",
            "summary",
            "recording_url",
            "stereo_recording_url",
            "recording_duration_seconds",
            "recording_status",
            "transcript_url",
            "appointment_requested",
        )
    }
    updated = db.update_voice_call_from_webhook(**webhook_fields)
    if not updated:
        logger.warning(
            "Voice webhook did not match an existing call: provider_call_id=%s call_id=%s",
            normalized.get("provider_call_id"),
            normalized.get("call_id"),
        )
        return jsonify({"received": True}), 200

    call_row = None
    if normalized.get("provider_call_id"):
        call_row = db.get_voice_call_by_provider_id(normalized["provider_call_id"])
    if not call_row and normalized.get("call_id"):
        try:
            internal_id = int(normalized["call_id"])
        except (TypeError, ValueError):
            internal_id = None
        if internal_id is not None:
            with db.get_db() as conn:
                row = conn.execute(
                    "SELECT * FROM voice_calls WHERE id = ? LIMIT 1",
                    (internal_id,),
                ).fetchone()
                call_row = dict(row) if row else None

    if call_row and call_row.get("user_id"):
        try:
            apply_voice_call_webhook_to_lead(call_row["user_id"], call_row, normalized)
        except Exception:
            logger.exception("Failed to apply voice webhook to CRM lead")
        # Vapi duration true-up: the start recorded a 1-minute minimum;
        # a longer call records the extra minutes (idempotent per
        # provider call id, so a redelivered webhook cannot double-count).
        try:
            duration = normalized.get("duration") or normalized.get(
                "recording_duration_seconds"
            )
            provider_call_id = normalized.get("provider_call_id")
            if duration and provider_call_id:
                from harness.costs import record_vapi_call_duration

                record_vapi_call_duration(
                    call_row["user_id"],
                    duration_seconds=duration,
                    correlation_id=str(provider_call_id),
                )
        except Exception:
            logger.warning("vapi duration true-up failed call_id=%s", call_row.get("id"))

    return jsonify({"received": True}), 200


@app.route("/api/external-leads/webhook/<provider_key>", methods=["POST"])
@limiter.limit("60 per minute")
def external_leads_webhook(provider_key):
    """Authenticated tenant webhook. No session auth — secret header required."""
    from external_leads.webhook import process_webhook

    secret = (
        request.headers.get("X-TopAI-Webhook-Secret")
        or request.headers.get("X-Webhook-Secret")
        or ""
    )
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    result, error, status = process_webhook(provider_key, body, secret)
    if error:
        return jsonify({"ok": False, "error": error}), status
    return jsonify(
        {
            "ok": True,
            "action": result.get("action"),
            "lead_id": result.get("lead_id"),
            "duplicate_match": result.get("duplicate_match"),
            "pending_evidence_id": result.get("pending_evidence_id"),
            "sms_consent_status": "unverified",
            "sms_sending_blocked": True,
        }
    ), status


@app.route("/sms-consent", methods=["GET", "POST"])
@limiter.limit("20 per minute", methods=["POST"])
def sms_consent():
    """Public A2P SMS consent / real estate inquiry page. No auth, gate, or auto-SMS."""
    import sms_consent as sms_consent_mod

    campaign_source = (
        request.values.get("campaign_source")
        or request.values.get("source")
        or request.values.get("utm_campaign")
        or ""
    ).strip()[:120]

    form_defaults = {
        "form_name": "",
        "form_first_name": "",
        "form_last_name": "",
        "form_email": "",
        "form_phone": "",
        "form_message": "",
        "form_sms_consent": False,
        "form_campaign_source": campaign_source,
    }
    ctx = {
        **form_defaults,
        "error": None,
        "success": None,
        "sms_support_display": sms_consent_mod.SMS_SUPPORT_DISPLAY,
        "sms_consent_checkbox_text": sms_consent_mod.SMS_CONSENT_CHECKBOX_TEXT,
    }

    if request.method == "GET":
        return render_template("sms_consent.html", **ctx)

    cleaned, error = sms_consent_mod.validate_sms_consent_form(request.form)
    ctx.update(
        {
            "form_first_name": str(request.form.get("first_name") or "")[:60],
            "form_last_name": str(request.form.get("last_name") or "")[:60],
            "form_name": str(request.form.get("name") or "")[:120],
            "form_email": str(request.form.get("email") or "")[:200],
            "form_phone": str(request.form.get("phone") or "")[:32],
            "form_message": str(request.form.get("message") or "")[:2000],
            "form_campaign_source": str(
                request.form.get("campaign_source") or campaign_source or ""
            )[:120],
            # Preserve checked state only on validation error (never default checked on fresh GET).
            "form_sms_consent": str(request.form.get("sms_consent") or "").lower()
            in {"1", "true", "on", "yes"},
        }
    )
    if error:
        ctx["error"] = error
        return render_template("sms_consent.html", **ctx), 400

    source_url = seo.canonical_loc("/sms-consent")
    try:
        inquiry_id, created_new = sms_consent_mod.create_sms_consent_inquiry(
            name=cleaned["name"],
            first_name=cleaned["first_name"],
            last_name=cleaned["last_name"],
            email=cleaned.get("email"),
            phone_number=cleaned["phone_number"],
            message=cleaned["message"],
            sms_consent=cleaned["sms_consent"],
            source_url=source_url,
            campaign_source=cleaned.get("campaign_source") or campaign_source or None,
            ip_address=(request.headers.get("X-Forwarded-For") or request.remote_addr or "")
            .split(",")[0]
            .strip(),
            user_agent=request.headers.get("User-Agent"),
        )
    except Exception:
        logger.exception("Failed to save public SMS consent inquiry")
        ctx["error"] = "We could not save your inquiry right now. Please try again in a moment."
        return render_template("sms_consent.html", **ctx), 500

    logger.info(
        "Public SMS consent inquiry saved id=%s consent=%s created_new=%s",
        inquiry_id,
        cleaned["sms_consent"],
        created_new,
    )
    support = sms_consent_mod.SMS_SUPPORT_DISPLAY
    if cleaned["sms_consent"]:
        if created_new:
            ctx["success"] = (
                "Thanks — your inquiry and SMS consent were recorded. "
                "We will not send an automated text just because you submitted this form. "
                f"SMS support number: {support}. "
                "Message frequency varies. Message and data rates may apply. "
                "Reply STOP to opt out or HELP for help."
            )
        else:
            ctx["success"] = (
                "Thanks — we already have your SMS consent on file for this number. "
                "Your inquiry details were updated. We will not send an automated text "
                f"just because you submitted this form. SMS support number: {support}."
            )
    else:
        ctx["success"] = (
            "Thanks — your inquiry was recorded. Because you did not check the SMS consent box, "
            "we will not send you SMS about this inquiry. "
            f"SMS support number: {support}."
        )
    ctx.update(form_defaults)
    ctx["form_campaign_source"] = campaign_source
    return render_template("sms_consent.html", **ctx)


@app.route("/terms")
def terms():
    return render_template("legal.html", title="Terms of Service", doc="terms")


@app.route("/privacy")
def privacy():
    return render_template("legal.html", title="Privacy Policy", doc="privacy")


@app.route("/pricing")
def pricing():
    return render_template("pricing.html")


@app.route("/features")
def features():
    return render_template("features.html")


@app.route("/how-it-works")
def how_it_works():
    return render_template("how_it_works.html")


@app.route("/tutorial")
def tutorial():
    user = auth.get_current_user()
    if not user or not auth.user_has_active_subscription(user):
        return redirect(url_for("subscriber_app"))
    return render_template(
        "tutorial.html",
        email=user["email"],
        has_billing_portal=bool(user.get("stripe_customer_id")),
        active_nav="tutorial",
    )


@app.route("/dashboard")
def dashboard():
    user = auth.get_current_user()
    if not user or not auth.user_has_active_subscription(user):
        return redirect(url_for("subscriber_app"))
    user_timezone = db.get_user_timezone(user["id"])
    windows = crm_db._follow_up_windows(user["id"], timezone_name=user_timezone)
    local_date = (request.args.get("local_date") or "").strip()[:10] or windows.local_date
    metrics = db.get_dashboard_metrics(user["id"])
    pipeline = crm_db.get_pipeline_metrics(
        user["id"],
        timezone_name=user_timezone,
        windows=windows,
    )
    needs = crm_db.list_needs_attention(user["id"], local_date=local_date)[:8]
    notifications = crm_db.list_notifications(user["id"], unread_only=True, limit=8)
    # Destination filters no longer need browser offset — account TZ is used server-side.
    date_qs = ""
    return render_template(
        "dashboard.html",
        email=user["email"],
        has_billing_portal=bool(user.get("stripe_customer_id")),
        active_nav="dashboard",
        metrics=metrics,
        pipeline=pipeline,
        needs_attention=needs,
        notifications=notifications,
        status_label=status_label,
        local_date=local_date or "",
        tz_offset_minutes=None,
        date_qs=date_qs,
        user_timezone=user_timezone,
    )


@app.route("/refund-policy")
def refund_policy():
    return render_template("legal.html", title="Refund Policy", doc="refund")


@app.route("/contact")
def contact():
    return render_template("legal.html", title="Contact", doc="contact")


@app.route("/generate", methods=["POST"])
@auth.subscription_required
@limiter.limit("10 per minute", key_func=_user_rate_limit_key)
@limiter.limit("100 per day", key_func=_user_rate_limit_key)
def generate():
    data = request.get_json(silent=True)
    cleaned, error = validate_listing_payload(data)
    if error:
        return jsonify({"error": error}), 400
    user = auth.get_current_user()
    # Universal spend cap: never burn a model call on a capped tenant.
    correlation_id = f"web-{secrets.token_hex(8)}"
    if user:
        cap_response = _spend_cap_error_response(user["id"])
        if cap_response is not None:
            return cap_response
    try:
        message = client.messages.create(
            model=config.CLAUDE_MODEL,
            max_tokens=1500,
            messages=[{"role": "user", "content": build_listing_prompt(cleaned)}],
        )
        if user:
            _record_generation_cost(
                user["id"], "listing_generation", message, config.CLAUDE_MODEL,
                correlation_id=correlation_id,
            )
        raw = _message_text(message)
        listing = _extract_section(raw, "LISTING DESCRIPTION", "SOCIAL POSTS").strip()
        social = _extract_section(raw, "SOCIAL POSTS", "PROSPECT EMAIL").strip()
        email = _extract_section(raw, "PROSPECT EMAIL", None).strip()
        output_snapshot = {"listing": listing, "social": social, "email": email}
        response_body = dict(output_snapshot)
        social_content = build_social_content_snapshot(social)
        if user:
            db.record_tool_usage(user["id"], "listing_generator", "generated")
            try:
                generation = listing_db.create_generation(
                    user["id"],
                    display_address=cleaned.get("address", ""),
                    input_snapshot=cleaned,
                    output_snapshot=output_snapshot,
                    social_content=social_content,
                )
                response_body["generation_id"] = generation["id"]
                response_body["created_at"] = generation["created_at"]
                response_body["social_content"] = generation.get("social_content")
            except Exception:
                # Generated content is still returned to the user — persistence
                # failure must never destroy or hide work that already succeeded.
                logger.exception("Failed to auto-save listing generation for user %s", user["id"])
                response_body["save_warning"] = (
                    "Couldn't save this listing to your history. You can retry saving below."
                )
                response_body["save_retry_payload"] = {
                    "address": cleaned.get("address", ""),
                    "input_snapshot": cleaned,
                    "output_snapshot": output_snapshot,
                    "social_content": social_content,
                }
        return jsonify(response_body)
    except Exception:
        logger.exception("Listing generation failed")
        return jsonify({"error": "Generation failed. Please try again."}), 500


@app.route("/listings/recent", methods=["GET"])
@auth.subscription_required
def listings_recent():
    user = auth.get_current_user()
    items = listing_db.list_recent(user["id"], limit=20)
    items = email_marketing_db.annotate_campaign_status(user["id"], items)
    return jsonify({"items": items})


@app.route("/listings/archive", methods=["GET"])
def listings_archive_page():
    user = auth.get_current_user()
    if not user:
        return redirect(url_for("login", next="/listings/archive"))
    if config.SUBSCRIPTION_REQUIRED and not auth.user_has_active_subscription(user):
        return redirect(url_for("subscribe"))
    return render_template(
        "listing_archive.html",
        email=user["email"],
        has_billing_portal=bool(user.get("stripe_customer_id")),
        active_nav="listing-archive",
        product_name=config.PRODUCT_NAME,
        retention_days=config.LISTING_GENERATION_RETENTION_DAYS,
    )


@app.route("/listings/archive/search", methods=["GET"])
@auth.subscription_required
def listings_archive_search():
    user = auth.get_current_user()
    query = request.args.get("q", "")
    try:
        page = int(request.args.get("page", "1"))
    except (TypeError, ValueError):
        page = 1
    result = listing_db.search_archive(user["id"], query=query, page=page, page_size=20)
    try:
        from listing_publish import annotate_publish_status

        result["items"] = annotate_publish_status(user["id"], result["items"])
    except Exception:
        logger.exception("Failed to annotate publish status for listing archive")
    try:
        result["items"] = email_marketing_db.annotate_campaign_status(
            user["id"], result["items"]
        )
    except Exception:
        logger.exception("Failed to annotate email campaign status for listing archive")
    return jsonify(result)


def _annotate_listing_archive_items(user_id, items):
    try:
        from listing_publish import annotate_publish_status

        items = annotate_publish_status(user_id, items)
    except Exception:
        logger.exception("Failed to annotate publish status for listing archive")
    try:
        items = email_marketing_db.annotate_campaign_status(user_id, items)
    except Exception:
        logger.exception("Failed to annotate email campaign status for listing archive")
    return items


@app.route("/listings/archive/address/<path:normalized_address>", methods=["GET"])
@auth.subscription_required
def listings_archive_address_page(normalized_address):
    user = auth.get_current_user()
    versions = listing_db.list_versions_for_address(user["id"], normalized_address)
    if not versions:
        return redirect(url_for("listings_archive_page"))
    versions = _annotate_listing_archive_items(user["id"], versions)
    return render_template(
        "listing_archive_address.html",
        email=user["email"],
        has_billing_portal=bool(user.get("stripe_customer_id")),
        active_nav="listing-archive",
        product_name=config.PRODUCT_NAME,
        address=versions[0].get("display_address") or normalized_address,
        normalized_address=normalized_address,
        listings=versions,
    )


@app.route("/listings/<int:generation_id>", methods=["GET"])
@auth.subscription_required
def listings_get_one(generation_id):
    user = auth.get_current_user()
    generation = listing_db.get_by_id(user["id"], generation_id)
    if not generation:
        return jsonify({"error": "Listing not found or no longer retained."}), 404
    versions = listing_db.list_versions_for_address(user["id"], generation["normalized_address"])
    try:
        from listing_publish import annotate_publish_status

        generation = annotate_publish_status(user["id"], [generation])[0]
    except Exception:
        logger.exception("Failed to annotate publish status for listing %s", generation_id)
    try:
        generation = email_marketing_db.annotate_campaign_status(
            user["id"], [generation]
        )[0]
    except Exception:
        logger.exception(
            "Failed to annotate email campaign status for listing %s",
            generation_id,
        )
    return jsonify({
        "generation": generation,
        "versions": [
            {"id": v["id"], "created_at": v["created_at"], "display_address": v["display_address"]}
            for v in versions
        ],
    })


@app.route("/listings/<int:generation_id>", methods=["DELETE"])
@auth.subscription_required
@limiter.limit("30 per minute", key_func=_user_rate_limit_key)
def listings_delete_one(generation_id):
    user = auth.get_current_user()
    deleted = listing_db.delete_generation(user["id"], generation_id)
    if not deleted:
        return jsonify({"error": "Listing not found or no longer retained."}), 404
    return jsonify({"ok": True, "listing_id": generation_id})


@app.route("/listings/save-retry", methods=["POST"])
@auth.subscription_required
@limiter.limit("20 per minute", key_func=_user_rate_limit_key)
def listings_save_retry():
    """Persist an already-generated snapshot again — no AI call, no extra cost."""
    user = auth.get_current_user()
    data = request.get_json(silent=True) or {}
    address = (data.get("address") or "").strip()
    output_snapshot = data.get("output_snapshot")
    if not address or not output_snapshot:
        return jsonify({"error": "Missing generated content to save."}), 400
    try:
        generation = listing_db.create_generation(
            user["id"],
            display_address=address,
            input_snapshot=data.get("input_snapshot"),
            output_snapshot=output_snapshot,
            social_content=data.get("social_content"),
        )
    except Exception:
        logger.exception("Retry save of listing generation failed for user %s", user["id"])
        return jsonify({"error": "Still couldn't save. Please try again shortly."}), 500
    return jsonify({"generation_id": generation["id"], "created_at": generation["created_at"]})


@app.route("/listings/<int:generation_id>/post", methods=["POST"])
@auth.subscription_required
@limiter.limit("20 per minute", key_func=_user_rate_limit_key)
def listings_post(generation_id):
    """One-click Post: publish to the tenant's default-enabled+ready channels."""
    from listing_publish import publish_listing

    user = auth.get_current_user()
    data = request.get_json(silent=True) or {}
    try:
        result = publish_listing(
            user["id"],
            generation_id,
            operation_id=data.get("operation_id"),
            connection_ids=data.get("connection_ids"),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        logger.exception("Listing publish failed for generation %s", generation_id)
        return jsonify({"error": "Couldn't publish this post. Please try again."}), 500
    if not result["results"]:
        return jsonify({
            "error": "No social accounts are connected and enabled for one-click posting.",
            "operation_id": result["operation_id"],
            "results": [],
        }), 400
    return jsonify(result)


@app.route("/listings/<int:generation_id>/post/<provider>/retry", methods=["POST"])
@auth.subscription_required
@limiter.limit("20 per minute", key_func=_user_rate_limit_key)
def listings_post_retry(generation_id, provider):
    """Retry exactly one provider's publication without reposting the others."""
    from listing_publish import retry_publish

    user = auth.get_current_user()
    data = request.get_json(silent=True) or {}
    try:
        result = retry_publish(
            user["id"], generation_id, provider, operation_id=data.get("operation_id")
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        logger.exception("Listing publish retry failed for generation %s provider %s", generation_id, provider)
        return jsonify({"error": "Couldn't publish this post. Please try again."}), 500
    return jsonify(result)


@app.route("/listings/<int:generation_id>/post/dry-run", methods=["POST"])
@auth.subscription_required
@limiter.limit("20 per minute", key_func=_user_rate_limit_key)
def listings_post_dry_run(generation_id):
    """Staging-only social dry-run: record the exact payload each channel
    WOULD send, without calling any provider. Refuses (403) outside
    staging — see social_dry_run.is_dry_run_enabled()."""
    from social_dry_run import SocialDryRunNotAvailable, dry_run_publish

    user = auth.get_current_user()
    data = request.get_json(silent=True) or {}
    try:
        result = dry_run_publish(
            user["id"],
            generation_id,
            operation_id=data.get("operation_id"),
            connection_ids=data.get("connection_ids"),
        )
    except SocialDryRunNotAvailable as exc:
        return jsonify({"error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        logger.exception("Listing social dry-run failed for generation %s", generation_id)
        return jsonify({"error": "Couldn't dry-run this post. Please try again."}), 500
    return jsonify(result)


@app.route("/generate-script", methods=["POST"])
@auth.subscription_required
@limiter.limit("10 per minute", key_func=_user_rate_limit_key)
@limiter.limit("100 per day", key_func=_user_rate_limit_key)
def generate_script():
    data = request.get_json(silent=True)
    cleaned, error = validate_script_payload(data)
    if error:
        return jsonify({"error": error}), 400
    user = auth.get_current_user()
    # Universal spend cap: never burn a model call on a capped tenant.
    correlation_id = f"web-{secrets.token_hex(8)}"
    if user:
        cap_response = _spend_cap_error_response(user["id"])
        if cap_response is not None:
            return cap_response
    try:
        message = client.messages.create(
            model=config.SCRIPT_CLAUDE_MODEL,
            max_tokens=1200,
            messages=[{"role": "user", "content": build_script_prompt(cleaned)}],
        )
        if user:
            _record_generation_cost(
                user["id"], "script_generation", message,
                config.SCRIPT_CLAUDE_MODEL, correlation_id=correlation_id,
            )
        raw = _message_text(message)
        opening = _strip_markdown(_extract_section(raw, "OPENING SCRIPT", "OBJECTION HANDLERS"))
        objections = _strip_markdown(_extract_section(raw, "OBJECTION HANDLERS", "VOICEMAIL SCRIPT"))
        voicemail = _strip_markdown(_extract_section(raw, "VOICEMAIL SCRIPT", None))
        if user:
            db.record_tool_usage(user["id"], "cold_call_scripts", "generated")
        return jsonify({"opening": opening, "objections": objections, "voicemail": voicemail})
    except Exception:
        logger.exception("Script generation failed")
        return jsonify({"error": "Generation failed. Please try again."}), 500


if __name__ == "__main__":
    print(f"\nTopAI Real Estate Tools running -> http://localhost:{config.PORT}\n")
    app.run(host="0.0.0.0", debug=False, port=config.PORT)
