import json
import logging
import uuid
from io import BytesIO
from html import escape
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from telegram.constants import ParseMode
from tools.local.calendar_api import get_calendar_service_with_creds, fetch_upcoming_events, create_calendar_event
from tools.local.data_manager import load_json, save_json
from core.prompts import (
    build_event_parser_prompt,
    build_intent_detector_prompt,
    build_promoter_system_prompt,
)
from datetime import date, datetime, timezone
from core.coffee_hosts import (
    build_coffee_assignment,
    build_coffee_host,
    find_coffee_host_ids,
    next_coffee_host_id,
    resolve_coffee_host_id,
    save_coffee_hosts,
    send_immediate_coffee_host_reminder,
    upcoming_saturdays,
    send_manual_coffee_host_reminder,
)
from core.admin_status import build_admin_status_snapshot
from core.community_timezone import get_community_timezone
from core.manual_promos import (
    build_manual_promo,
    deliver_manual_promo,
    deliver_manual_promo_test,
    format_manual_promo_caption,
    get_manual_promo_stage,
    save_manual_promos,
    set_first_notification_schedule,
)
from core.membership_pricing import (
    format_membership_plan,
    normalize_membership_plan,
    normalize_membership_quantity,
)
from core.membership_exchange import (
    ExchangeRateError,
    MonthlyRateSnapshotExists,
    load_monthly_mxn_btc_rates,
    membership_price_mxn,
    normalize_rate_period,
    set_monthly_mxn_btc_rate,
)
from core.monthly_calendar import (
    build_monthly_calendar,
    parse_calendar_month,
    save_monthly_calendar,
)
from core.notification_preferences import (
    filter_users_by_category,
    is_notification_enabled,
)
from core.nwc_client import NwcInvoiceClient
from core.payment_qr import build_invoice_qr
from core.payment_test_state import (
    PaymentTestInvoiceConflict,
    build_payment_test_state,
    cancel_payment_test_invoice,
    get_active_payment_test_invoice,
    get_archived_payment_test_invoice,
    get_latest_payment_test_invoice,
    normalize_payment_test_amount_sats,
    record_payment_test_invoice,
    reset_payment_test_invoice,
    save_payment_test_state,
)
from core.membership_payments import (
    DECEMBER_PROMO_PERIOD,
    DECEMBER_RATE_CHOICE_CURRENT,
    DECEMBER_RATE_CHOICE_FIRST_DAY,
    MEMBERSHIP_INVOICE_EXPIRY_SECONDS,
    MembershipInvoiceRequestsPaused,
    PaymentInvoiceConflict,
    build_member,
    can_resend_payment_invoice,
    can_manage_payments,
    current_billing_period,
    deliver_member_payment_invoice,
    format_payment_period,
    get_active_payment_invoice,
    get_or_create_payment_invoice,
    format_membership_invoice_pricing,
    invoice_delivery_key,
    next_billing_period,
    next_member_id,
    quote_member_payment_invoice,
    adopt_ambiguous_payment_invoice_replacement,
    recover_false_membership_settlement,
    recover_ambiguous_payment_invoice_replacement,
    save_multi_period_payment_state,
    save_members,
    save_payment_state,
    synchronize_multi_period_payment_state,
    recheck_archived_payment_test_invoice,
)
from core.membership_invoice_policy import (
    DECEMBER_EXCEPTION,
    membership_invoice_policy_for,
)
from core.payment_delivery_policy import resolve_payment_delivery_policy
from core.imported_events import (
    assign_imported_event_flyer,
    get_events_missing_flyers,
    save_imported_events,
)
from core.linked_events import build_linked_event, validate_linked_events
from core.promoter import send_manual_event_reminder, send_manual_event_reminder_test
from core.group_notification_routing import (
    GROUP_NOTIFICATION_CATEGORIES,
    add_group_to_category,
    remove_group_from_category,
    save_group_notification_categories,
)
from core.telegram_metadata import record_group_metadata, save_telegram_metadata
from core.chat_scope import is_private_chat

# Initialize logger for this module
logger = logging.getLogger(__name__)

SENDTEST_PENDING_KEY = "admin_targeted_test_message"
SENDTEST_CONFIRMATION_TTL_SECONDS = 300
SENDTEST_MAX_MESSAGE_LENGTH = 3000

def format_manual_promo_preview(promo):
    """Format manual promo metadata and publication text for Telegram preview."""
    return (
        f"<b>{escape(str(promo.get('summary', 'Sin título')))}</b>\n\n"
        f"{format_manual_promo_caption(promo)}\n\n"
        "¿Cómo deseas enviar este promo?"
    )

def save_prompt_history(config, event, image_prompt):
    """
    Stores a generated image prompt for later admin review.
    
    Args:
        config (dict): Bot configuration dictionary.
        event (dict or str): The event object, or a legacy event title.
        image_prompt (str): The prompt used for DALL-E generation.
    """
    prompt_history = load_json(config['PROMPT_HISTORY_FILE'], [])
    if isinstance(event, dict):
        event_summary = event.get("summary", "Sin título")
        event_start = event.get("start")
    else:
        event_summary = event
        event_start = None

    entry = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "event": event_summary,
        "image_model": config.get("OPENAI_IMAGE_MODEL"),
        "image_quality": config.get("OPENAI_IMAGE_QUALITY"),
        "image_prompt": image_prompt,
    }
    if event_start is not None:
        entry["event_start"] = event_start
    prompt_history.append(entry)
    save_json(config['PROMPT_HISTORY_FILE'], prompt_history[-50:])

def format_prompt_history_entry(entry, prompt_limit=900):
    """
    Formats one prompt history record for Telegram.
    
    Args:
        entry (dict): The history record.
        prompt_limit (int): Character limit for the prompt text.
        
    Returns:
        str: Formatted HTML string.
    """
    prompt = entry.get("image_prompt", "")
    if len(prompt) > prompt_limit:
        prompt = prompt[:prompt_limit].rstrip() + "..."
    return (
        f"<b>{escape(entry.get('event', 'Sin título'))}</b>\n"
        f"Modelo: <code>{escape(entry.get('image_model', 'unknown'))}</code> / "
        f"<code>{escape(entry.get('image_quality', 'unknown'))}</code>\n"
        f"Fecha: <code>{escape(entry.get('created_at', 'unknown'))}</code>\n\n"
        f"{escape(prompt)}"
    )


def parse_manual_reminder_request(raw_args):
    """Parse and validate an admin manual reminder request."""
    parts = [part.strip() for part in raw_args.split("|")]
    if len(parts) == 3:
        if (
            parts[0].lower() == "test"
            and parts[1].lower() == "event"
            and parts[2]
        ):
            return {"type": "event_test", "event_id": parts[2]}
        return None

    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None

    reminder_type, target = parts[0].lower(), parts[1]
    if reminder_type == "coffee":
        try:
            reminder_date = date.fromisoformat(target)
        except ValueError:
            return None
        if reminder_date.weekday() != 5:
            return None
        return {"type": "coffee", "date": target}

    if reminder_type == "event":
        return {"type": "event", "event_id": target}

    return None


async def remind(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state, config):
    """Validate and send an administrator manual reminder request."""
    if update.effective_user.id != admin_id:
        return

    raw_args = update.message.text.partition(" ")[2].strip()
    request = parse_manual_reminder_request(raw_args)
    if not request:
        await update.message.reply_text(
            "Uso: /remind coffee | AAAA-MM-DD\n"
            "o: /remind event | event-id\n"
            "o: /remind test | event | event-id"
        )
        return

    if request["type"] == "coffee":
        result = await send_manual_coffee_host_reminder(
            context,
            config,
            state,
            request["date"],
        )
        if not result["found"]:
            await update.message.reply_text("❌ No hay asignación de café para esa fecha.")
            return
        await update.message.reply_text(
            f"☕ Recordatorio manual: {result['sent']} enviados, "
            f"{result['failed']} fallos, {result['skipped']} omitidos."
        )
        return

    if request["type"] == "event_test":
        result = await send_manual_event_reminder_test(
            context,
            config,
            admin_id,
            request["event_id"],
        )
        if not result["found"]:
            await update.message.reply_text("❌ Evento no encontrado en el calendario.")
            return
        if result["failures"]:
            await update.message.reply_text("❌ No se pudo enviar la prueba a tu DM.")
            return
        await update.message.reply_text(
            "🧪 MODO PRUEBA: recordatorio enviado solo a tu DM."
        )
        return

    result = await send_manual_event_reminder(
        context,
        config,
        state,
        request["event_id"],
    )
    if not result["found"]:
        await update.message.reply_text("❌ Evento no encontrado en el calendario.")
        return
    await update.message.reply_text(
        f"📅 Recordatorio manual: {result['subscribers_sent']} DMs, "
        f"{result['groups_sent']} grupos, {result['failures']} fallos."
    )

async def check_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, config):
    """
    Admin-only command that shows the most recent generated image prompt.
    """
    if update.effective_user.id != admin_id: return
    prompt_history = load_json(config['PROMPT_HISTORY_FILE'], [])
    if not prompt_history:
        await update.message.reply_text("No prompt history yet.")
        return
    await update.message.reply_text(format_prompt_history_entry(prompt_history[-1], prompt_limit=3200), parse_mode=ParseMode.HTML)

async def check_prompts(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, config):
    """
    Admin-only command that shows the last 5 generated image prompts.
    """
    if update.effective_user.id != admin_id: return
    prompt_history = load_json(config['PROMPT_HISTORY_FILE'], [])
    if not prompt_history:
        await update.message.reply_text("No prompt history yet.")
        return
    recent_prompts = prompt_history[-5:]
    prompt_message = "\n\n---\n\n".join(format_prompt_history_entry(entry, prompt_limit=500) for entry in reversed(recent_prompts))
    await update.message.reply_text(prompt_message, parse_mode=ParseMode.HTML)

async def help_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id):
    """
    Admin-only command that lists all available administrative commands.
    """
    if update.effective_user.id != admin_id: return
    await update.message.reply_text(
        "<b>Admin commands</b>\n\n"
        "/status - Show bot health and configuration\n"
        "/groups - List all broadcast groups\n"
        "/groupnotifications - Configure group notification categories\n"
        "/users - List known Telegram users\n"
        "/addgroup - Add this group to broadcast targets\n"
        "/removegroup - Remove this group from broadcast targets\n"
        "/addevent - Create a Google Calendar event (natural language)\n"
        "/editevent - Interactively edit an existing event\n"
        "/deleteevent - Interactively delete an event\n"
        "/draft - Manually generate a promo for an upcoming event\n"
        "/manualpromo - Stage an existing flyer and publication text\n"
        "/calendario [AAAA-MM] - Upload or replace the monthly calendar image\n"
        "/pendingpromo - Show currently staged promo with publish/delete buttons\n"
        "/checkprompt - Show the most recent image prompt\n"
        "/checkprompts - Show the last 5 image prompts\n"
        "/coffeehost - View or manage Saturday coffee hosts\n"
        "/coffeehost add | Name | Telegram ID\n"
        "/coffeehost remove | Name or host-id\n"
        "/payments - Revisar el estado de pagos de membresía\n"
        "<code>/paymentrate list</code> - Consultar los tipos de cambio mensuales\n"
        "<code>/paymentrate set | AAAA-MM | MXN/BTC | fuente</code> - Registrar un tipo de cambio faltante\n"
        "<code>/paymentrecover member-007 2026-11 confirm-unpaid</code> - Recuperar una liquidación falsa\n"
        "<code>/paymentrecover replacement member-007 2026-11 confirm-no-invoice</code> - Reintentar tras revisar la cartera\n"
        "<code>/paymentrecover replacement member-007 2026-11 adopt HASH</code> - Vincular una factura creada por la cartera\n"
        "/paymenttest - Crear una factura privada de prueba\n"
        "/sendtest ID | mensaje - Enviar un mensaje de prueba a un usuario\n"
        "/broadcast - Send a manual message to all subscribers\n\n"
        "💡 <i>Tip: Puedes responder a un borrador o a un evento seleccionado para editarlo con AI.</i>",
        parse_mode=ParseMode.HTML
    )


async def payment_rate(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    primary_admin_id,
    payment_admin_id,
    config,
):
    """List or seed a monthly first-day exchange-rate snapshot privately."""
    user_id = update.effective_user.id
    if not can_manage_payments(user_id, primary_admin_id, payment_admin_id):
        await update.message.reply_text(
            "❌ No tienes permisos para administrar tipos de cambio."
        )
        return
    if not is_private_chat(update):
        await update.message.reply_text(
            "❌ Usa este comando en un chat privado con el bot."
        )
        return

    raw_arguments = update.message.text.partition(" ")[2].strip()
    if not raw_arguments or raw_arguments.lower() == "list":
        snapshots = load_monthly_mxn_btc_rates(
            config.get(
                "PAYMENT_MONTHLY_EXCHANGE_RATES_FILE",
                "data/payment_monthly_exchange_rates.json",
            )
        )
        if not snapshots:
            await update.message.reply_text(
                "No hay tipos de cambio mensuales guardados.\n\n"
                "Uso para registrar uno faltante:\n"
                "<code>/paymentrate set | AAAA-MM | MXN/BTC | fuente</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        lines = ["<b>Tipos de cambio mensuales guardados</b>"]
        for period, snapshot in sorted(snapshots.items()):
            lines.append(
                f"\n<code>{escape(period)}</code>: "
                f"<code>{escape(snapshot['mxn_per_btc'])}</code> MXN/BTC"
                f"\n  Fuente: {escape(str(snapshot.get('source', 'sin fuente')))}"
                f"\n  Registro: {escape(str(snapshot.get('captured_at', 'sin fecha')))}"
                f" ({escape(str(snapshot.get('capture_method', 'desconocido')))})"
                f"\n  Registrado por: {escape(str(snapshot.get('actor_id', 'desconocido')))}"
            )
        await update.message.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
        )
        return

    parts = [part.strip() for part in raw_arguments.split("|")]
    if len(parts) != 4 or parts[0].lower() != "set":
        await update.message.reply_text(
            "Uso:\n"
            "<code>/paymentrate list</code>\n"
            "<code>/paymentrate set | AAAA-MM | MXN/BTC | fuente</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    _, period, rate, source = parts
    try:
        period = normalize_rate_period(period)
        snapshot = set_monthly_mxn_btc_rate(
            config.get(
                "PAYMENT_MONTHLY_EXCHANGE_RATES_FILE",
                "data/payment_monthly_exchange_rates.json",
            ),
            period,
            rate,
            source,
            actor_id=user_id,
        )
    except MonthlyRateSnapshotExists:
        await update.message.reply_text(
            f"❌ Ya existe un tipo de cambio guardado para {escape(period)}. "
            "No se modificó."
        )
        return
    except (ExchangeRateError, ValueError) as error:
        await update.message.reply_text(
            f"❌ No se guardó el tipo de cambio: {escape(str(error))}"
        )
        return
    except Exception:
        logger.exception("Could not save monthly membership exchange rate.")
        await update.message.reply_text(
            "❌ No se pudo guardar el tipo de cambio. No se confirmó ningún cambio."
        )
        return

    await update.message.reply_text(
        f"✅ Tipo de cambio guardado.\n"
        f"Periodo: {escape(period)}\n"
        f"Tasa: <code>{escape(snapshot['mxn_per_btc'])}</code> MXN/BTC\n"
        f"Fuente: {escape(source)}\n"
        "El registro existente no se puede sobrescribir con este comando.",
        parse_mode=ParseMode.HTML,
    )


def _payment_periods(payment_state):
    """Return payment periods from either the new or legacy state shape."""
    periods = payment_state.get("periods") if isinstance(payment_state, dict) else None
    if isinstance(periods, dict):
        return periods

    if isinstance(payment_state, dict) and payment_state.get("period"):
        return {str(payment_state["period"]): payment_state}
    return {}


def _selected_payment_period(payment_state, period=None):
    """Choose a valid payment period, preferring the current period."""
    periods = _payment_periods(payment_state)
    if not periods:
        return None
    if period is not None and str(period) in periods:
        return str(period)

    current_period = current_billing_period()
    if current_period in periods:
        return current_period
    return sorted(periods)[-1]


def _payment_period_state(payment_state, period=None):
    """Return the selected period record and its normalized period key."""
    selected_period = _selected_payment_period(payment_state, period)
    if selected_period is None:
        return {}, None
    return _payment_periods(payment_state).get(selected_period, {}), selected_period


def format_payment_review(payment_state, members, period=None):
    """Format one payment period for an authorized administrator."""
    period_state, selected_period = _payment_period_state(payment_state, period)
    period_text = escape(str(selected_period or "Sin periodo"))
    records = period_state.get("members", {})
    if not isinstance(records, dict):
        records = {}

    lines = [f"<b>Pagos de membresía: {period_text}</b>"]
    paid_lines = []
    unpaid_lines = []
    for member_id, record in sorted(records.items()):
        member = members.get(member_id, {})
        name = escape(str(member.get("name", member_id)))
        line = f"{name} (<code>{escape(str(member_id))}</code>)"
        if isinstance(record, dict) and record.get("status") == "paid":
            paid_lines.append(line)
        else:
            unpaid_lines.append(line)

    lines.append(f"\n<b>Pagados ({len(paid_lines)})</b>")
    lines.extend(f"\n✅ {line}" for line in paid_lines or ["Ninguno"])
    lines.append(f"\n\n<b>Pendientes ({len(unpaid_lines)})</b>")
    lines.extend(f"\n⏳ {line}" for line in unpaid_lines or ["Ninguno"])
    return "".join(lines)


def payment_review_keyboard(payment_state, members, period=None):
    """Build period-selector and explicit status-action buttons for payment review."""
    period_state, selected_period = _payment_period_state(payment_state, period)
    buttons = []
    periods = sorted(_payment_periods(payment_state))
    if periods:
        buttons.extend([
            [
                InlineKeyboardButton(
                    f"{'📅 ' if item == selected_period else ''}{item}",
                    callback_data=f"payment_period:{item}",
                )
            ]
            for item in periods
        ])

    records = period_state.get("members", {})
    if not isinstance(records, dict):
        records = {}

    for member_id, record in sorted(records.items()):
        member = members.get(member_id, {})
        name = str(member.get("name", member_id))
        is_paid = isinstance(record, dict) and record.get("status") == "paid"
        label = (
            f"↩ Marcar pendiente: {name}"
            if is_paid
            else f"✅ Marcar pagado: {name}"
        )
        buttons.append([
            InlineKeyboardButton(
                label,
                callback_data=f"payment_toggle:{selected_period}:{member_id}",
            )
        ])
    return InlineKeyboardMarkup(buttons) if buttons else None


async def payments(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    primary_admin_id,
    payment_admin_id,
    state,
):
    """Show the current membership payment state to authorized administrators."""
    if not can_manage_payments(
        update.effective_user.id,
        primary_admin_id,
        payment_admin_id,
    ):
        await update.message.reply_text(
            "❌ No tienes permisos para revisar pagos de membresía."
        )
        return

    await update.message.reply_text(
        format_payment_review(
            state.get("payment_state", {}),
            state.get("members", {}),
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=payment_review_keyboard(
            state.get("payment_state", {}),
            state.get("members", {}),
        ),
    )


async def handle_payment_review(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    primary_admin_id,
    payment_admin_id,
    state,
):
    """Open the payment review from an authorized follow-up button."""
    query = update.callback_query
    if not can_manage_payments(
        query.from_user.id,
        primary_admin_id,
        payment_admin_id,
    ):
        await query.answer("No tienes permisos para revisar pagos.", show_alert=True)
        return

    review_period = None
    callback_data = getattr(query, "data", "")
    if callback_data.startswith("payment_review:"):
        review_period = callback_data.removeprefix("payment_review:")
        if review_period not in _payment_periods(state.get("payment_state", {})):
            await query.answer("Ese periodo de pagos no está disponible.", show_alert=True)
            return

    await query.answer()
    await query.edit_message_text(
        format_payment_review(
            state.get("payment_state", {}),
            state.get("members", {}),
            review_period,
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=payment_review_keyboard(
            state.get("payment_state", {}),
            state.get("members", {}),
            review_period,
        ),
    )


async def handle_payment_period(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    primary_admin_id,
    payment_admin_id,
    state,
):
    """Switch the payment review to a selected billing period."""
    query = update.callback_query
    if not can_manage_payments(
        query.from_user.id,
        primary_admin_id,
        payment_admin_id,
    ):
        await query.answer("No tienes permisos para revisar pagos.", show_alert=True)
        return

    period = query.data.removeprefix("payment_period:")
    payment_state = state.get("payment_state", {})
    if period not in _payment_periods(payment_state):
        await query.answer("Ese periodo de pagos no está disponible.", show_alert=True)
        return

    await query.answer()
    await query.edit_message_text(
        format_payment_review(
            payment_state,
            state.get("members", {}),
            period,
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=payment_review_keyboard(
            payment_state,
            state.get("members", {}),
            period,
        ),
    )


async def handle_payment_status(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    primary_admin_id,
    payment_admin_id,
    state,
    config,
):
    """Toggle a member's paid status from the administrator review."""
    query = update.callback_query
    if not can_manage_payments(
        query.from_user.id,
        primary_admin_id,
        payment_admin_id,
    ):
        await query.answer("No tienes permisos para modificar pagos.", show_alert=True)
        return

    toggle_data = query.data.removeprefix("payment_toggle:")
    payment_state = state.setdefault("payment_state", {})
    if ":" in toggle_data:
        period, member_id = toggle_data.split(":", 1)
    else:
        period = payment_state.get("period")
        member_id = toggle_data.removeprefix("payment_toggle_")

    period_state, selected_period = _payment_period_state(payment_state, period)
    if selected_period is None:
        await query.answer("Ese periodo de pagos no está disponible.", show_alert=True)
        return

    records = period_state.setdefault("members", {})
    record = records.get(member_id)
    if not isinstance(record, dict):
        await query.answer("Ese miembro no está en el periodo seleccionado.", show_alert=True)
        return

    member = state.setdefault("members", {}).get(member_id, {})
    name = str(member.get("name", member_id))
    if record.get("status") == "paid":
        record["status"] = "unpaid"
        record["paid_at"] = None
        message = f"⏳ {escape(name)} quedó pendiente."
    else:
        record["status"] = "paid"
        record["paid_at"] = datetime.now(timezone.utc).isoformat()
        message = f"✅ {escape(name)} quedó marcado como pagado."

    if isinstance(payment_state.get("periods"), dict):
        save_multi_period_payment_state(config["PAYMENT_STATE_FILE"], payment_state)
    else:
        save_payment_state(config["PAYMENT_STATE_FILE"], payment_state)
    await query.answer(message)
    await query.edit_message_text(
        format_payment_review(
            payment_state,
            state.get("members", {}),
            selected_period,
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=payment_review_keyboard(
            payment_state,
            state.get("members", {}),
            selected_period,
        ),
    )


async def payment_recover(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    primary_admin_id,
    payment_admin_id,
    state,
    config,
):
    """Recover one explicitly confirmed false membership settlement privately."""
    if not can_manage_payments(
        update.effective_user.id,
        primary_admin_id,
        payment_admin_id,
    ):
        await update.message.reply_text(
            "❌ No tienes permisos para recuperar pagos de membresía."
        )
        return
    if not is_private_chat(update):
        await update.message.reply_text(
            "❌ Usa este comando en un chat privado con el bot."
        )
        return

    arguments = getattr(context, "args", []) or []
    if arguments and arguments[0].lower() == "replacement":
        if len(arguments) == 5 and arguments[3].lower() == "adopt":
            try:
                normalized_state, recovery = (
                    await adopt_ambiguous_payment_invoice_replacement(
                        state.get("payment_state", {}),
                        arguments[2],
                        arguments[1],
                        arguments[4],
                        config,
                        update.effective_user.id,
                    )
                )
            except (KeyError, ValueError, PaymentInvoiceConflict) as exc:
                await update.message.reply_text(
                    f"❌ No se adoptó la factura: {exc}"
                )
                return
            except Exception:
                logger.exception(
                    "Could not inspect an ambiguous replacement invoice for %s in %s.",
                    arguments[1],
                    arguments[2],
                )
                await update.message.reply_text(
                    "❌ No se pudo consultar la cartera. El intento sigue bloqueado."
                )
                return

            try:
                save_multi_period_payment_state(
                    config["PAYMENT_STATE_FILE"],
                    normalized_state,
                    raise_on_error=True,
                )
            except Exception:
                logger.exception(
                    "Could not persist adopted replacement for %s in %s.",
                    recovery["member_id"],
                    recovery["period"],
                )
                await update.message.reply_text(
                    "❌ No se pudo guardar la factura adoptada. No se generó otra."
                )
                return

            state["payment_state"] = normalized_state
            member = state.get("members", {}).get(recovery["member_id"], {})
            delivered = False
            if recovery["wallet_state"] == "pending":
                delivered = await deliver_member_payment_invoice(
                    context,
                    member.get("telegram_id"),
                    str(member.get("name", "Miembro")),
                    recovery["period"],
                    "replacement",
                    recovery["invoice"],
                )
                if delivered:
                    adopted_record = state["payment_state"]["periods"][
                        recovery["period"]
                    ]["members"][recovery["member_id"]]["payment_invoices"][
                        recovery["payment_hash"]
                    ]
                    adopted_record["replacement_delivery_sent_at"] = (
                        datetime.now(timezone.utc).isoformat()
                    )
                    try:
                        save_multi_period_payment_state(
                            config["PAYMENT_STATE_FILE"],
                            state["payment_state"],
                            raise_on_error=True,
                        )
                    except Exception:
                        logger.exception(
                            "Could not persist adopted invoice delivery for %s in %s.",
                            recovery["member_id"],
                            recovery["period"],
                        )
            if recovery["wallet_state"] == "pending":
                delivery_note = (
                    "Se envió al miembro."
                    if delivered
                    else "La entrega falló; el bot la reintentará automáticamente."
                )
            elif recovery["wallet_state"] == "settled":
                delivery_note = (
                    "La cartera reporta settled; el verificador validará la liquidación "
                    "antes de marcar el pago y notificar."
                )
            else:
                delivery_note = (
                    "La cartera reporta expired; el siguiente ciclo podrá crear "
                    "otro reemplazo."
                )
            await update.message.reply_text(
                "✅ Factura de reemplazo vinculada al periodo.\n"
                f"Miembro: {member.get('name', recovery['member_id'])} "
                f"({recovery['member_id']})\n"
                f"Periodo: {recovery['period']}\n"
                f"Estado reportado por la cartera: {recovery['wallet_state']}\n"
                f"{delivery_note}"
            )
            return

        if len(arguments) != 4 or arguments[3].lower() != "confirm-no-invoice":
            await update.message.reply_text(
                "Uso: /paymentrecover replacement <member-id> <AAAA-MM> "
                "confirm-no-invoice\n"
                "o: /paymentrecover replacement <member-id> <AAAA-MM> "
                "adopt <payment-hash>\n"
                "Usa confirm-no-invoice solo después de revisar la cartera."
            )
            return
        try:
            normalized_state, recovery = (
                recover_ambiguous_payment_invoice_replacement(
                    state.get("payment_state", {}),
                    arguments[2],
                    arguments[1],
                    update.effective_user.id,
                )
            )
        except (KeyError, ValueError) as exc:
            await update.message.reply_text(
                f"❌ No se liberó el intento de reemplazo: {exc}"
            )
            return

        try:
            save_multi_period_payment_state(
                config["PAYMENT_STATE_FILE"],
                normalized_state,
                raise_on_error=True,
            )
        except Exception:
            logger.exception(
                "Could not persist replacement recovery for %s in %s.",
                recovery["member_id"],
                recovery["period"],
            )
            await update.message.reply_text(
                "❌ No se pudo guardar la recuperación. El intento sigue bloqueado."
            )
            return

        state["payment_state"] = normalized_state
        member = state.get("members", {}).get(recovery["member_id"], {})
        await update.message.reply_text(
            "✅ Intento liberado para reintentar en el siguiente ciclo de "
            "verificación.\n"
            f"Miembro: {member.get('name', recovery['member_id'])} "
            f"({recovery['member_id']})\n"
            f"Periodo: {recovery['period']}\n"
            "Confirmaste que revisaste la cartera y no existe una factura nueva."
        )
        return

    if len(arguments) != 3 or arguments[2].lower() != "confirm-unpaid":
        await update.message.reply_text(
            "Uso: /paymentrecover <member-id> <AAAA-MM> confirm-unpaid"
        )
        return

    payment_member_before = (
        state.get("payment_state", {})
        .get("periods", {})
        .get(arguments[1], {})
        .get("members", {})
        .get(arguments[0], {})
    )
    previous_member_status = (
        str(payment_member_before.get("status", "unpaid"))
        if isinstance(payment_member_before, dict)
        else "unknown"
    )
    try:
        normalized_state, recovery = recover_false_membership_settlement(
            state.get("payment_state", {}),
            arguments[1],
            arguments[0],
            update.effective_user.id,
        )
    except (KeyError, ValueError) as exc:
        await update.message.reply_text(
            f"❌ No se recuperó ningún registro: {exc}"
        )
        return

    try:
        save_multi_period_payment_state(
            config["PAYMENT_STATE_FILE"],
            normalized_state,
            raise_on_error=True,
        )
    except Exception:
        logger.exception(
            "Could not persist membership settlement recovery for %s in %s.",
            recovery["member_id"],
            recovery["period"],
        )
        await update.message.reply_text(
            "❌ No se pudo guardar la recuperación. No se confirmó ningún cambio."
        )
        return

    state["payment_state"] = normalized_state
    member = state.get("members", {}).get(recovery["member_id"], {})
    member_name = member.get("name") if isinstance(member, dict) else None
    if not isinstance(member_name, str) or not member_name.strip():
        member_name = "Sin nombre"
    member_status_labels = {
        "paid": "pagado",
        "unpaid": "pendiente de pago",
    }
    before_status = member_status_labels.get(
        previous_member_status,
        previous_member_status,
    )
    after_status = member_status_labels["unpaid"]
    await update.message.reply_text(
        "✅ Recuperación aplicada.\n"
        f"Miembro: {member_name} ({recovery['member_id']})\n"
        f"Periodo: {recovery['period']}\n"
        f"Estado de membresía: {before_status} → {after_status}\n"
        "Estado de factura: settled → unmatched (pendiente de conciliación).\n"
        "No se generará otra factura hasta que la cartera confirme el vencimiento.\n"
        f"Avisos pendientes suprimidos: {recovery['suppressed_notifications']}. "
        "Los avisos ya enviados no se pueden retirar."
    )


def format_members(members, membership_plans=None):
    """Format active and inactive members for an authorized administrator."""
    lines = ["<b>Miembros</b>"]
    for status, active in (("Activos", True), ("Inactivos", False)):
        lines.append(f"\n<b>{status}</b>")
        matching_members = [
            (member_id, member)
            for member_id, member in members.items()
            if isinstance(member, dict) and member.get("active", True) is active
        ]
        if not matching_members:
            lines.append("\nNinguno")
            continue
        for member_id, member in sorted(matching_members):
            name = escape(str(member.get("name", "Sin nombre")))
            telegram_id = escape(str(member.get("telegram_id", "sin ID")))
            plan = escape(format_membership_plan(member, membership_plans or {}))
            lines.append(
                f"\n<code>{escape(member_id)}</code> - {name} ({telegram_id})"
                f"\n  Plan: {plan}"
            )
    return "".join(lines)


async def manage_members(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    primary_admin_id,
    payment_admin_id,
    state,
    config,
):
    """Manage the persistent member roster for authorized administrators."""
    if not can_manage_payments(
        update.effective_user.id,
        primary_admin_id,
        payment_admin_id,
    ):
        await update.message.reply_text(
            "❌ No tienes permisos para administrar miembros."
        )
        return

    members = state.setdefault("members", {})
    raw_args = update.message.text.partition(" ")[2].strip()
    parts = [part.strip() for part in raw_args.split("|")] if raw_args else []
    action = parts[0].lower() if parts else "list"

    if action == "list":
        await update.message.reply_text(
            format_members(members, state.get("membership_plans", {})),
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "add":
        if len(parts) not in {3, 5} or not parts[1] or not parts[2]:
            await update.message.reply_text(
                "Uso: /members add | Nombre | Telegram ID | Plan | Cantidad"
            )
            return
        name = parts[1]
        try:
            telegram_id = int(parts[2])
        except ValueError:
            await update.message.reply_text("❌ El Telegram ID debe ser numérico.")
            return
        if telegram_id <= 0:
            await update.message.reply_text("❌ El Telegram ID debe ser positivo.")
            return
        if any(
            isinstance(member, dict) and member.get("telegram_id") == telegram_id
            for member in members.values()
        ):
            await update.message.reply_text("❌ Ese Telegram ID ya está registrado.")
            return

        membership_plan = ""
        membership_quantity = 1
        if len(parts) == 5:
            membership_plan = normalize_membership_plan(parts[3])
            if not membership_plan or membership_plan not in state.get("membership_plans", {}):
                await update.message.reply_text("❌ Ese plan de membresía no existe.")
                return
            try:
                membership_quantity = normalize_membership_quantity(parts[4])
            except ValueError:
                await update.message.reply_text("❌ La cantidad debe ser un número positivo.")
                return

        member_id = next_member_id(members)
        members[member_id] = build_member(
            name,
            telegram_id,
            membership_plan,
            membership_quantity,
        )
        save_members(config["MEMBERS_FILE"], members)
        payment_state = state.get("payment_state", {})
        if isinstance(payment_state.get("periods"), dict):
            state["payment_state"] = synchronize_multi_period_payment_state(
                payment_state,
                members,
                [current_billing_period(), next_billing_period()],
            )
            save_multi_period_payment_state(
                config["PAYMENT_STATE_FILE"],
                state["payment_state"],
            )
        await update.message.reply_text(
            f"✅ Miembro agregado: <code>{escape(member_id)}</code> - {escape(name)}",
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "update":
        if len(parts) not in {4, 6} or not parts[1] or not parts[2] or not parts[3]:
            await update.message.reply_text(
                "Uso: /members update | member-id | Nombre | Telegram ID | Plan | Cantidad"
            )
            return
        member_id, name = parts[1], parts[2]
        if member_id not in members or not isinstance(members[member_id], dict):
            await update.message.reply_text("❌ Ese miembro no existe.")
            return
        try:
            telegram_id = int(parts[3])
        except ValueError:
            await update.message.reply_text("❌ El Telegram ID debe ser numérico.")
            return
        if telegram_id <= 0:
            await update.message.reply_text("❌ El Telegram ID debe ser positivo.")
            return
        if any(
            other_id != member_id
            and isinstance(member, dict)
            and member.get("telegram_id") == telegram_id
            for other_id, member in members.items()
        ):
            await update.message.reply_text("❌ Ese Telegram ID ya está registrado.")
            return

        updates = {"name": name, "telegram_id": telegram_id}
        if len(parts) == 6:
            membership_plan = normalize_membership_plan(parts[4])
            if not membership_plan or membership_plan not in state.get("membership_plans", {}):
                await update.message.reply_text("❌ Ese plan de membresía no existe.")
                return
            try:
                membership_quantity = normalize_membership_quantity(parts[5])
            except ValueError:
                await update.message.reply_text("❌ La cantidad debe ser un número positivo.")
                return
            updates.update({
                "membership_plan": membership_plan,
                "membership_quantity": membership_quantity,
            })
        members[member_id].update(updates)
        save_members(config["MEMBERS_FILE"], members)
        await update.message.reply_text(
            f"✅ Miembro actualizado: <code>{escape(member_id)}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "deactivate":
        if len(parts) != 2 or not parts[1]:
            await update.message.reply_text("Uso: /members deactivate | member-id")
            return
        member_id = parts[1]
        member = members.get(member_id)
        if not isinstance(member, dict):
            await update.message.reply_text("❌ Ese miembro no existe.")
            return
        member["active"] = False
        save_members(config["MEMBERS_FILE"], members)
        await update.message.reply_text(
            f"✅ Miembro desactivado: <code>{escape(member_id)}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    await update.message.reply_text(
        "Uso:\n"
        "/members list\n"
        "/members add | Nombre | Telegram ID | Plan | Cantidad\n"
        "/members update | member-id | Nombre | Telegram ID | Plan | Cantidad\n"
        "/members deactivate | member-id"
    )


def _member_invoice_request_member(telegram_user_id, state):
    """Resolve one active registered member and validate their pricing plan."""
    try:
        normalized_telegram_id = int(telegram_user_id)
    except (TypeError, ValueError):
        return "No se pudo identificar tu cuenta de Telegram.", None

    matches = []
    for member_id, member in state.get("members", {}).items():
        if not isinstance(member, dict) or not member.get("active", True):
            continue
        try:
            member_telegram_id = int(member.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        if member_telegram_id == normalized_telegram_id:
            matches.append((str(member_id), member))

    if not matches:
        return (
            "Tu cuenta de Telegram no está vinculada a una membresía activa. "
            "Contacta al administrador para que revise tu registro.",
            None,
        )
    if len(matches) != 1:
        logger.error(
            "Multiple active membership records use Telegram account %s.",
            normalized_telegram_id,
        )
        return (
            "Tu cuenta está vinculada a más de un registro. "
            "Contacta al administrador antes de solicitar una factura.",
            None,
        )

    member_id, member = matches[0]
    try:
        membership_price_mxn(member, state.get("membership_plans", {}))
    except (TypeError, ValueError):
        return (
            "Tu membresía no tiene un plan o cantidad configurados correctamente. "
            "Contacta al administrador; no se creó ninguna factura.",
            None,
        )
    return None, {"member_id": member_id, "member": member}


def _member_invoice_period_options(member_id, payment_state):
    """Return unpaid and blocked periods for one member from persisted payment state."""
    periods = payment_state.get("periods", {})
    if not isinstance(periods, dict):
        return [], [], []

    unpaid_periods = []
    paid_periods = []
    reconciling_periods = []
    for period in sorted(periods):
        try:
            normalized_period = datetime.strptime(str(period), "%Y-%m").strftime("%Y-%m")
        except (TypeError, ValueError):
            continue
        if normalized_period != period:
            continue
        period_state = periods[period]
        records = period_state.get("members", {}) if isinstance(period_state, dict) else {}
        record = records.get(member_id) if isinstance(records, dict) else None
        if not isinstance(record, dict):
            continue
        if record.get("status") == "paid":
            paid_periods.append(period)
            continue
        invoices = record.get("payment_invoices", {})
        has_settled_invoice = isinstance(invoices, dict) and any(
            isinstance(invoice, dict) and invoice.get("state") == "settled"
            for invoice in invoices.values()
        )
        if has_settled_invoice:
            reconciling_periods.append(period)
        else:
            unpaid_periods.append(period)
    return unpaid_periods, paid_periods, reconciling_periods


def _member_invoice_period_keyboard(periods):
    """Build one private selection button for each available billing period."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            format_payment_period(period),
            callback_data=f"member_invoice_period:{period}",
        )]
        for period in periods
    ])


def _member_invoice_rate_choice_keyboard(period):
    """Build the temporary December promotion exchange-rate choices."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "Tasa del 1 de diciembre",
            callback_data=(
                f"member_invoice_rate:{period}:{DECEMBER_RATE_CHOICE_FIRST_DAY}"
            ),
        )],
        [InlineKeyboardButton(
            "Tasa actual",
            callback_data=(
                f"member_invoice_rate:{period}:{DECEMBER_RATE_CHOICE_CURRENT}"
            ),
        )],
    ])


def _member_invoice_rate_choice_available(period, config, now=None):
    """Return whether the temporary rate choice applies to this December invoice."""
    if period != DECEMBER_PROMO_PERIOD:
        return False
    pricing_time = now or datetime.now(timezone.utc)
    return membership_invoice_policy_for(config, pricing_time) == DECEMBER_EXCEPTION


def _member_invoice_creation_configured(config):
    """Check that invoice creation and automatic verification are configured."""
    return bool(
        config.get("PAYMENT_VERIFICATION_ENABLED", False)
        and str(config.get("PAYMENT_NWC_URI", "")).strip()
    )


def _member_invoice_quote_keyboard(period):
    """Build confirmation and cancellation buttons for a new invoice quote."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Crear y enviarme la factura",
                callback_data=f"member_invoice_issue:{period}",
            ),
            InlineKeyboardButton(
                "Cancelar",
                callback_data=f"member_invoice_abort:{period}",
            ),
        ]
    ])


def _format_member_invoice_quote(member, period, amount_msat, snapshot, config):
    """Format the quote, monthly-rate basis, and membership invoice lifetime."""
    member_id = str(member.get("member_id", ""))
    display_name = escape(str(member.get("name", member_id)))
    plan_label = escape(str(member.get("plan_label", "")))
    amount_mxn = escape(str(snapshot.get("amount_mxn", "")))
    expiry_seconds = int(
        snapshot.get(
            "invoice_expiry_seconds",
            MEMBERSHIP_INVOICE_EXPIRY_SECONDS,
        )
    )
    expiry_hours = (expiry_seconds + 3599) // 3600 if expiry_seconds > 0 else 0
    pricing_lines = format_membership_invoice_pricing(snapshot, amount_msat)

    return (
        "<b>Confirma tu factura de membresía</b>\n\n"
        f"Miembro: {display_name}\n"
        f"Periodo: {escape(format_payment_period(period))}\n"
        f"Plan: {plan_label}\n"
        f"Precio: MXN {amount_mxn}\n"
        + "\n".join(escape(line) for line in pricing_lines)
        + f"\nVigencia: {expiry_hours} horas desde su creación.\n\n"
        "Al confirmar, el bot creará y te enviará la factura con QR y texto copiable. "
        "El vencimiento exacto aparecerá en el mensaje."
    )


def _member_invoice_paused_message():
    """Explain the temporary weekend pause while confirming old invoices remain valid."""
    return (
        "Las solicitudes de facturas nuevas están pausadas durante el fin de semana. "
        "Podrás solicitar otra el lunes. Las facturas que ya recibiste siguen "
        "vigentes hasta su vencimiento."
    )


async def member_invoice_request(update, context, state, config):
    """Privately show an active member their unpaid billing periods."""
    if not is_private_chat(update):
        await update.message.reply_text(
            "Por privacidad, abre el chat privado con el bot y usa /invoice allí."
        )
        return
    context.user_data.pop("member_invoice_selection", None)
    context.user_data.pop("member_invoice_quote", None)
    if not _member_invoice_creation_configured(config):
        await update.message.reply_text(
            "La creación o verificación de facturas está temporalmente desactivada. "
            "Contacta al administrador."
        )
        return

    error, member_info = _member_invoice_request_member(
        update.effective_user.id,
        state,
    )
    if error:
        await update.message.reply_text(error)
        return

    member = member_info["member"]
    member_id = member_info["member_id"]
    plans = state.get("membership_plans", {})
    plan_label = format_membership_plan(member, plans)
    unpaid_periods, paid_periods, reconciling_periods = (
        _member_invoice_period_options(member_id, state.get("payment_state", {}))
    )
    if not unpaid_periods:
        messages = []
        if paid_periods:
            messages.append(
                "Periodos registrados como pagados: "
                + ", ".join(format_payment_period(period) for period in paid_periods)
                + "."
            )
        if reconciling_periods:
            messages.append(
                "Hay pagos en proceso de verificación para: "
                + ", ".join(
                    format_payment_period(period)
                    for period in reconciling_periods
                )
                + ". No solicites otra factura para esos periodos."
            )
        if not messages:
            messages.append(
                "No encontramos periodos pendientes asociados a tu membresía. "
                "Si esperabas una factura, contacta al administrador."
            )
        await update.message.reply_text("\n\n".join(messages))
        return

    reconciliation_note = ""
    if reconciling_periods:
        reconciliation_note = (
            "\n\nTambién hay un pago en verificación para: "
            + ", ".join(
                format_payment_period(period)
                for period in reconciling_periods
            )
            + ". No solicites otra factura para esos periodos."
        )
    await update.message.reply_text(
        f"Hola {escape(str(member.get('name', '')))}.\n"
        f"Plan registrado: {escape(plan_label)}.\n\n"
        "Elige el periodo que deseas pagar. El bot usará tu plan registrado y "
        "te mostrará el monto y vencimiento antes de enviar la factura. "
        "Después podrás pagar escaneando el QR o copiando la factura Lightning. "
        "No necesitas enviar tu plan, monto ni datos de pago por el chat."
        f"{reconciliation_note}",
        reply_markup=_member_invoice_period_keyboard(unpaid_periods),
        parse_mode=ParseMode.HTML,
    )


async def handle_member_invoice_period_selection(update, context, state, config):
    """Revalidate a member-period choice and prepare invoice delivery or a quote."""
    query = update.callback_query
    if not is_private_chat(update):
        await query.answer(
            "Por privacidad, solicita la factura en el chat privado con el bot.",
            show_alert=True,
        )
        return
    if not _member_invoice_creation_configured(config):
        await query.answer(
            "La solicitud de facturas está temporalmente desactivada.",
            show_alert=True,
        )
        return

    callback_parts = str(query.data).split(":")
    action = callback_parts[0]
    rate_choice = None
    if action == "member_invoice_period" and len(callback_parts) == 2:
        period = callback_parts[1]
    elif action == "member_invoice_rate" and len(callback_parts) == 3:
        period = callback_parts[1]
        rate_choice = callback_parts[2]
        if rate_choice not in {
            DECEMBER_RATE_CHOICE_FIRST_DAY,
            DECEMBER_RATE_CHOICE_CURRENT,
        }:
            await query.answer("La tasa seleccionada no es válida.", show_alert=True)
            return
        if not _member_invoice_rate_choice_available(period, config):
            await query.answer("La promoción ya no está disponible.", show_alert=True)
            await query.edit_message_text(
                "La elección de tipo de cambio solo está disponible para la factura "
                "de diciembre durante la promoción."
            )
            return
    else:
        await query.answer("La selección no es válida.", show_alert=True)
        return
    try:
        normalized_period = datetime.strptime(period, "%Y-%m").strftime("%Y-%m")
    except ValueError:
        await query.answer("El periodo seleccionado no es válido.", show_alert=True)
        return
    if normalized_period != period:
        await query.answer("El periodo seleccionado no es válido.", show_alert=True)
        return

    error, member_info = _member_invoice_request_member(
        query.from_user.id,
        state,
    )
    if error:
        await query.answer(error, show_alert=True)
        return

    member_id = member_info["member_id"]
    unpaid_periods, paid_periods, reconciling_periods = (
        _member_invoice_period_options(member_id, state.get("payment_state", {}))
    )
    if period in paid_periods:
        await query.answer("Este periodo ya aparece pagado.", show_alert=True)
        await query.edit_message_text(
            f"{format_payment_period(period)} ya aparece pagado. "
            "No necesitas otra factura."
        )
        return
    if period in reconciling_periods:
        await query.answer("El pago sigue en verificación.", show_alert=True)
        await query.edit_message_text(
            f"El pago de {format_payment_period(period)} está en verificación. "
            "No solicites otra factura todavía."
        )
        return
    if period not in unpaid_periods:
        await query.answer(
            "Ese periodo ya no está disponible para solicitar una factura.",
            show_alert=True,
        )
        return

    active_invoice = get_active_payment_invoice(
        state.get("payment_state", {}),
        period,
        member_id,
    )
    member = member_info["member"]
    if active_invoice:
        if not can_resend_payment_invoice(active_invoice):
            await query.answer(
                "La factura anterior sigue pendiente de reconciliación.",
                show_alert=True,
            )
            await query.edit_message_text(
                f"La factura de {format_payment_period(period)} está vencida "
                "o su estado aún no está confirmado por la cartera. No se creó "
                "otra factura; inténtalo de nuevo cuando termine la verificación."
            )
            return
        delivered = await deliver_member_payment_invoice(
            context,
            int(member["telegram_id"]),
            str(member.get("name", member_id)),
            period,
            "member_request",
            active_invoice,
        )
        await query.answer(
            "Factura reenviada." if delivered else "No se pudo entregar la factura.",
            show_alert=not delivered,
        )
        await query.edit_message_text(
            f"{('Te reenviamos' if delivered else 'No pudimos enviarte')} la "
            f"factura existente de {format_payment_period(period)}. "
            + (
                "Es la misma factura, con el mismo monto y vencimiento."
                if delivered
                else "No se creó otra. Usa /invoice para volver a intentar el envío."
            )
        )
        return

    now = datetime.now(timezone.utc)
    if rate_choice is None and _member_invoice_rate_choice_available(
        period, config, now
    ):
        context.user_data["member_invoice_selection"] = {
            "member_id": member_id,
            "period": period,
        }
        context.user_data.pop("member_invoice_quote", None)
        await query.answer("Elige el tipo de cambio para diciembre.")
        await query.edit_message_text(
            "Para tu factura de diciembre puedes elegir el tipo de cambio del "
            "1 de diciembre o el tipo de cambio actual. Después verás el monto "
            "exacto y podrás confirmar antes de crear la factura.",
            reply_markup=_member_invoice_rate_choice_keyboard(period),
        )
        return

    try:
        amount_msat, pricing_snapshot = quote_member_payment_invoice(
            member,
            state.get("membership_plans", {}),
            config,
            now=now,
            period=period,
            rate_choice=rate_choice,
        )
    except MembershipInvoiceRequestsPaused:
        message = _member_invoice_paused_message()
        await query.answer("Las facturas nuevas están pausadas.", show_alert=True)
        await query.edit_message_text(message)
        return
    except (ExchangeRateError, ValueError):
        logger.warning(
            "Could not quote member-requested invoice for %s in %s.",
            member_id,
            period,
        )
        await query.answer("No hay precio disponible para emitir la factura.", show_alert=True)
        await query.edit_message_text(
            "No se pudo determinar el tipo de cambio requerido. No se creó ninguna "
            "factura. Contacta al administrador para revisar la tasa guardada."
        )
        return

    context.user_data["member_invoice_selection"] = {
        "member_id": member_id,
        "period": period,
    }
    context.user_data["member_invoice_quote"] = {
        "member_id": member_id,
        "period": period,
        "amount_msat": amount_msat,
        "pricing_snapshot": pricing_snapshot,
        "rate_choice": rate_choice,
        "created_at": now.isoformat(),
    }
    await query.answer("Revisa el monto antes de continuar.")
    quote_member = {
        **member,
        "member_id": member_id,
        "plan_label": format_membership_plan(
            member,
            state.get("membership_plans", {}),
        ),
    }
    await query.edit_message_text(
        _format_member_invoice_quote(
            quote_member,
            period,
            amount_msat,
            pricing_snapshot,
            config,
        ),
        reply_markup=_member_invoice_quote_keyboard(period),
        parse_mode=ParseMode.HTML,
    )


async def handle_member_invoice_issue(update, context, state, config):
    """Revalidate a quote, create or reuse the invoice, and privately deliver it."""
    query = update.callback_query
    if not is_private_chat(update):
        await query.answer("Solicita la factura en el chat privado.", show_alert=True)
        return
    if not _member_invoice_creation_configured(config):
        await query.answer("La creación o verificación de facturas está desactivada.", show_alert=True)
        return

    action, separator, period = str(query.data).partition(":")
    if not separator or action not in {"member_invoice_issue", "member_invoice_abort"}:
        await query.answer("La acción no es válida.", show_alert=True)
        return
    try:
        normalized_period = datetime.strptime(period, "%Y-%m").strftime("%Y-%m")
    except ValueError:
        await query.answer("El periodo no es válido.", show_alert=True)
        return
    if normalized_period != period:
        await query.answer("El periodo no es válido.", show_alert=True)
        return

    selection = context.user_data.get("member_invoice_selection", {})
    quote = context.user_data.get("member_invoice_quote", {})
    if selection.get("period") != period or quote.get("period") != period:
        await query.answer("La cotización venció. Inicia /invoice otra vez.", show_alert=True)
        return
    try:
        quote_created_at = datetime.fromisoformat(quote.get("created_at", ""))
        if quote_created_at.tzinfo is None:
            quote_created_at = quote_created_at.replace(tzinfo=timezone.utc)
        quote_age_seconds = (
            datetime.now(timezone.utc) - quote_created_at.astimezone(timezone.utc)
        ).total_seconds()
    except (TypeError, ValueError):
        quote_age_seconds = float("inf")
    if quote_age_seconds < 0 or quote_age_seconds > 600:
        context.user_data.pop("member_invoice_selection", None)
        context.user_data.pop("member_invoice_quote", None)
        await query.answer("La cotización venció. Inicia /invoice otra vez.", show_alert=True)
        await query.edit_message_text(
            "La cotización venció y no se creó ninguna factura. Inicia /invoice "
            "para consultar el precio actualizado."
        )
        return
    if action == "member_invoice_abort":
        context.user_data.pop("member_invoice_selection", None)
        context.user_data.pop("member_invoice_quote", None)
        await query.answer("Solicitud cancelada.")
        await query.edit_message_text("No se creó ni envió ninguna factura.")
        return

    member_id = selection.get("member_id")
    error, member_info = _member_invoice_request_member(
        query.from_user.id,
        state,
    )
    if error or member_info["member_id"] != member_id:
        await query.answer(error or "La solicitud ya no coincide con tu cuenta.", show_alert=True)
        return
    member = member_info["member"]
    unpaid_periods, paid_periods, reconciling_periods = (
        _member_invoice_period_options(member_id, state.get("payment_state", {}))
    )
    if period in paid_periods or period not in unpaid_periods:
        message = (
            "Este periodo ya aparece pagado."
            if period in paid_periods
            else "Este periodo está en verificación o ya no está disponible."
        )
        await query.answer(message, show_alert=True)
        await query.edit_message_text(message + " No se creó una factura nueva.")
        return

    active_invoice = get_active_payment_invoice(
        state.get("payment_state", {}), period, member_id
    )
    if active_invoice:
        if not can_resend_payment_invoice(active_invoice):
            await query.answer("La factura anterior sigue en reconciliación.", show_alert=True)
            await query.edit_message_text(
                "La cartera todavía no confirmó el vencimiento. No se creó otra factura."
            )
            return
        invoice = active_invoice
        created = False
    else:
        now = datetime.now(timezone.utc)
        try:
            current_quote = quote_member_payment_invoice(
                member,
                state.get("membership_plans", {}),
                config,
                now=now,
                period=period,
                rate_choice=quote.get("rate_choice"),
            )
        except MembershipInvoiceRequestsPaused:
            context.user_data.pop("member_invoice_selection", None)
            context.user_data.pop("member_invoice_quote", None)
            message = _member_invoice_paused_message()
            await query.answer("Las facturas nuevas están pausadas.", show_alert=True)
            await query.edit_message_text(message)
            return
        except (ExchangeRateError, ValueError):
            logger.warning(
                "Could not refresh member invoice quote for %s in %s.",
                member_id,
                period,
            )
            await query.answer("No se pudo validar el precio.", show_alert=True)
            await query.edit_message_text(
                "No se creó ninguna factura porque no se pudo validar el tipo de cambio. "
                "Vuelve a intentarlo más tarde."
            )
            return

        expected_quote = (quote.get("amount_msat"), quote.get("pricing_snapshot"))
        if current_quote != expected_quote:
            context.user_data["member_invoice_quote"] = {
                "member_id": member_id,
                "period": period,
                "amount_msat": current_quote[0],
                "pricing_snapshot": current_quote[1],
                "rate_choice": quote.get("rate_choice"),
                "created_at": now.isoformat(),
            }
            quote_member = {
                **member,
                "member_id": member_id,
                "plan_label": format_membership_plan(
                    member,
                    state.get("membership_plans", {}),
                ),
            }
            await query.answer("El precio cambió; confirma la cotización actualizada.", show_alert=True)
            await query.edit_message_text(
                _format_member_invoice_quote(
                    quote_member,
                    period,
                    current_quote[0],
                    current_quote[1],
                    config,
                ),
                reply_markup=_member_invoice_quote_keyboard(period),
                parse_mode=ParseMode.HTML,
            )
            return

        invoice, created = await get_or_create_payment_invoice(
            state["payment_state"],
            period,
            member_id,
            config,
            now=now,
            member=member,
            membership_plans=state.get("membership_plans", {}),
            expected_pricing_snapshot=quote["pricing_snapshot"],
            rate_choice=quote.get("rate_choice"),
        )
        if invoice is None:
            await query.answer("No se pudo crear la factura.", show_alert=True)
            await query.edit_message_text(
                "No se creó ninguna factura. Puede que exista otra factura sin "
                "resolver; vuelve a iniciar /invoice para revisar el estado."
            )
            return
        if not created and not can_resend_payment_invoice(invoice):
            await query.answer("La factura existente sigue en reconciliación.", show_alert=True)
            await query.edit_message_text(
                "No se creó ni envió una factura nueva porque el estado anterior "
                "todavía no está confirmado."
            )
            return

    delivered = await deliver_member_payment_invoice(
        context,
        int(member["telegram_id"]),
        str(member.get("name", member_id)),
        period,
        "member_request",
        invoice,
    )
    context.user_data.pop("member_invoice_selection", None)
    context.user_data.pop("member_invoice_quote", None)
    await query.answer(
        "Factura enviada." if delivered else "No se pudo entregar la factura.",
        show_alert=not delivered,
    )
    if delivered:
        await query.edit_message_text(
            f"Te enviamos la factura de {format_payment_period(period)}. "
            "El bot verificará el pago automáticamente."
        )
    else:
        await query.edit_message_text(
            "La factura quedó guardada, pero no se pudo entregar. No se creó otra; "
            "vuelve a /invoice para reenviar la misma."
        )


def _member_invoice_target(member_id, state, config, period=None):
    """Validate one member-period pilot target without changing payment state."""
    members = state.get("members", {})
    policy = resolve_payment_delivery_policy(config, members)
    if policy.mode != "pilot" or not policy.allows_member(member_id):
        return "❌ El miembro no coincide con el piloto configurado.", None
    if not config.get("PAYMENT_VERIFICATION_ENABLED", False):
        return "❌ La verificación automática de pagos está desactivada.", None

    member = members.get(member_id)
    if not isinstance(member, dict) or not member.get("active", True):
        return "❌ El miembro no existe o está inactivo.", None
    try:
        telegram_id = int(member.get("telegram_id"))
    except (TypeError, ValueError):
        telegram_id = 0
    if telegram_id <= 0:
        return "❌ El miembro no tiene un Telegram ID válido.", None
    if not is_notification_enabled(
        state.get("notification_preferences"), telegram_id, "payments"
    ):
        return "❌ El miembro tiene desactivados los avisos de pagos.", None

    period = period if period is not None else current_billing_period()
    try:
        normalized_period = datetime.strptime(period, "%Y-%m").strftime("%Y-%m")
    except (TypeError, ValueError):
        normalized_period = None
    if normalized_period != period:
        return "❌ El periodo debe tener formato AAAA-MM válido.", None

    payment_state = state.get("payment_state", {})
    period_state = payment_state.get("periods", {}).get(period)
    if not isinstance(period_state, dict):
        return "❌ No hay estado de pagos para el periodo seleccionado.", None
    member_record = period_state.get("members", {}).get(member_id)
    if not isinstance(member_record, dict):
        return "❌ El miembro no está registrado en el periodo seleccionado.", None
    if member_record.get("status") == "paid":
        return "❌ El miembro ya está marcado como pagado para el periodo seleccionado.", None
    invoice_history = member_record.get("payment_invoices", {})
    if isinstance(invoice_history, dict) and any(
        isinstance(invoice, dict) and invoice.get("state") == "settled"
        for invoice in invoice_history.values()
    ):
        return "❌ Ya hay una factura liquidada en este periodo. Revisa /payments.", None
    if get_active_payment_invoice(payment_state, period, member_id) is not None:
        return "❌ Ya existe una factura pendiente o sin resolver para este periodo.", None

    today = datetime.now(get_community_timezone()).date()
    delivery_key = invoice_delivery_key(period, today, member_id)
    if delivery_key in period_state.get("personal_reminders_sent", {}):
        return "❌ Ya se envió una factura a este miembro hoy.", None
    return None, {
        "member": member,
        "period": period,
        "period_state": period_state,
        "telegram_id": telegram_id,
        "delivery_key": delivery_key,
    }


async def member_invoice_test(
    update,
    context,
    primary_admin_id,
    payment_admin_id,
    state,
    config,
):
    """Preview one allowlisted member invoice and request administrator confirmation."""
    if not can_manage_payments(
        update.effective_user.id,
        primary_admin_id,
        payment_admin_id,
    ):
        return
    if getattr(update.effective_chat, "type", None) != "private":
        await update.message.reply_text("❌ Usa este comando en el chat privado.")
        return

    args = update.message.text.split()[1:]
    if len(args) not in {1, 2}:
        await update.message.reply_text(
            "Uso: /memberinvoice <member-id> [YYYY-MM]"
        )
        return
    member_id = args[0].strip()
    period = args[1].strip() if len(args) == 2 else None
    error, target = _member_invoice_target(member_id, state, config, period)
    if error:
        await update.message.reply_text(error)
        return

    try:
        amount_msat, pricing_snapshot = quote_member_payment_invoice(
            target["member"],
            state.get("membership_plans", {}),
            config,
            period=target["period"],
        )
    except MembershipInvoiceRequestsPaused:
        await update.message.reply_text(_member_invoice_paused_message())
        return
    except Exception:
        logger.exception("Could not quote targeted membership invoice.")
        await update.message.reply_text(
            "❌ No se pudo calcular el monto. No se creó ninguna factura."
        )
        return

    context.user_data["member_invoice_quote"] = {
        "member_id": member_id,
        "period": target["period"],
        "amount_msat": amount_msat,
        "pricing_snapshot": pricing_snapshot,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    confirmation = (
        "⚠️ Se creará una factura real para un miembro.\n\n"
        f"Miembro: {target['member'].get('name', member_id)} ({member_id})\n"
        f"Periodo: {target['period']}\n"
        f"Plan: {pricing_snapshot['plan']} x {pricing_snapshot['quantity']}\n"
        f"Precio: MXN {pricing_snapshot['amount_mxn']}\n"
        f"Factura: {amount_msat / 1000:,.3f} sats ({amount_msat} msat)\n\n"
        "Solo se enviará al miembro seleccionado. Confirma que los datos y el "
        "monto sean correctos."
    )
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Crear y enviar factura",
                callback_data=(
                    f"member_invoice_confirm:{member_id}:{target['period']}"
                ),
            ),
            InlineKeyboardButton(
                "Cancelar",
                callback_data=(
                    f"member_invoice_cancel:{member_id}:{target['period']}"
                ),
            ),
        ]
    ])
    await update.message.reply_text(confirmation, reply_markup=keyboard)


async def handle_member_invoice_confirmation(
    update,
    context,
    primary_admin_id,
    payment_admin_id,
    state,
    config,
):
    """Revalidate a pilot quote, then issue and privately deliver its invoice."""
    query = update.callback_query
    if not can_manage_payments(
        query.from_user.id, primary_admin_id, payment_admin_id
    ):
        await query.answer("No tienes permisos para crear facturas.", show_alert=True)
        return
    if getattr(query.message.chat, "type", None) != "private":
        await query.answer("Usa este comando en el chat privado.", show_alert=True)
        return

    callback_parts = query.data.split(":", 2)
    if len(callback_parts) not in {2, 3}:
        await query.answer(
            "La confirmación expiró. Inicia el comando nuevamente.",
            show_alert=True,
        )
        return
    quote = context.user_data.get("member_invoice_quote", {})
    if len(callback_parts) == 2:
        action, member_id = callback_parts
        period = quote.get("period")
        if period != current_billing_period():
            await query.answer(
                "La confirmación expiró. Inicia el comando nuevamente.",
                show_alert=True,
            )
            return
    else:
        action, member_id, period = callback_parts
    if quote.get("member_id") != member_id or quote.get("period") != period:
        await query.answer(
            "La confirmación expiró. Inicia el comando nuevamente.",
            show_alert=True,
        )
        return
    if action == "member_invoice_cancel":
        context.user_data.pop("member_invoice_quote", None)
        await query.answer("Factura cancelada.")
        await query.edit_message_text("La factura no se creó ni se envió.")
        return

    created_at = datetime.fromisoformat(quote["created_at"])
    if (datetime.now(timezone.utc) - created_at).total_seconds() > 600:
        context.user_data.pop("member_invoice_quote", None)
        await query.answer("La cotización expiró. Vuelve a iniciar el comando.", show_alert=True)
        return
    error, target = _member_invoice_target(member_id, state, config, period)
    if error or target["period"] != quote.get("period"):
        context.user_data.pop("member_invoice_quote", None)
        await query.answer(
            error or "Cambió el periodo. Inicia el comando nuevamente.",
            show_alert=True,
        )
        return

    try:
        current_quote = quote_member_payment_invoice(
            target["member"],
            state.get("membership_plans", {}),
            config,
            period=target["period"],
        )
    except MembershipInvoiceRequestsPaused:
        context.user_data.pop("member_invoice_quote", None)
        await query.answer("Las facturas nuevas están pausadas.", show_alert=True)
        await query.edit_message_text(_member_invoice_paused_message())
        return
    except Exception:
        logger.exception("Could not refresh targeted membership invoice quote.")
        await query.answer("No se pudo validar el precio. No se creó factura.", show_alert=True)
        return
    if current_quote != (quote["amount_msat"], quote["pricing_snapshot"]):
        context.user_data.pop("member_invoice_quote", None)
        await query.answer("El precio cambió. Revisa la nueva cotización.", show_alert=True)
        return

    invoice, created = await get_or_create_payment_invoice(
        state["payment_state"],
        target["period"],
        member_id,
        config,
        member=target["member"],
        membership_plans=state.get("membership_plans", {}),
        expected_pricing_snapshot=quote["pricing_snapshot"],
    )
    if invoice is None or not created:
        context.user_data.pop("member_invoice_quote", None)
        await query.answer(
            "No se creó factura. Revisa el estado del miembro e inténtalo de nuevo.",
            show_alert=True,
        )
        return

    delivered = await deliver_member_payment_invoice(
        context,
        target["telegram_id"],
        str(target["member"].get("name", member_id)),
        target["period"],
        "manual_pilot",
        invoice,
    )
    if not delivered:
        context.user_data.pop("member_invoice_quote", None)
        await query.answer(
            "Factura guardada, pero no se pudo entregar. No la recrees.",
            show_alert=True,
        )
        await query.edit_message_text(
            "La factura quedó guardada y no se pudo entregar. "
            "Revisa el estado antes de reintentar."
        )
        return

    target["period_state"].setdefault("personal_reminders_sent", {})[
        target["delivery_key"]
    ] = datetime.now(timezone.utc).isoformat()
    context.user_data.pop("member_invoice_quote", None)
    try:
        save_multi_period_payment_state(
            config["PAYMENT_STATE_FILE"],
            state["payment_state"],
            raise_on_error=True,
        )
    except Exception:
        logger.exception("Could not persist targeted invoice delivery history.")
        await query.answer(
            "Factura enviada, pero no se guardó el historial de entrega. No reintentes.",
            show_alert=True,
        )
        await query.edit_message_text(
            "La factura fue enviada y su registro de pago está guardado, pero no se "
            "pudo guardar el historial de entrega. Verifica /payments antes de actuar."
        )
        return
    await query.answer("Factura enviada solo al miembro seleccionado.")
    await query.edit_message_text(
        f"Factura enviada a {target['member'].get('name', member_id)} "
        f"({member_id}) para {target['period']}. "
        "El verificador automático confirmará el pago."
    )


def _format_payment_test_timestamp(value):
    """Format a persisted payment-test timestamp without exposing secrets."""
    if value is None:
        return "no disponible"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, timezone.utc).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
        except (OverflowError, OSError, ValueError):
            return "no disponible"
    return str(value)


def _format_payment_test_status(invoice):
    """Build the full private status message for one payment test invoice."""
    return "\n".join([
        "🧪 Estado de la prueba de pago",
        "",
        f"ID: {invoice.get('test_id', 'sin ID')}",
        f"Estado: {invoice.get('state', 'desconocido')}",
        f"Monto: {invoice.get('amount_sats', 0)} sats "
        f"({invoice.get('amount_msat', 0)} msat)",
        f"Creada: {_format_payment_test_timestamp(invoice.get('created_at'))}",
        f"Expira: {_format_payment_test_timestamp(invoice.get('expires_at'))}",
        f"Última revisión: "
        f"{_format_payment_test_timestamp(invoice.get('last_checked_at'))}",
        f"Liquidada: {_format_payment_test_timestamp(invoice.get('settled_at'))}",
        f"Hash: {invoice.get('payment_hash', 'sin hash')}",
        "",
        "⚡ Factura Lightning:",
        str(invoice.get("invoice", "sin factura")),
    ])


async def payment_test(update, context, admin_id, state, config):
    """Create or inspect one isolated low-value payment test invoice."""
    if update.effective_user.id != admin_id:
        return

    args = update.message.text.split()[1:]
    action = args[0].lower() if args else ""
    if (
        action not in {"", "status", "cancel", "reset", "recheck"}
        or len(args) > (2 if action in {"status", "recheck"} else 1)
        or (action == "recheck" and len(args) != 2)
    ):
        await update.message.reply_text(
            "Uso: /paymenttest | /paymenttest status | "
            "/paymenttest status <test-id> | /paymenttest recheck <test-id> | "
            "/paymenttest cancel | /paymenttest reset"
        )
        return

    test_state = state.setdefault(
        "payment_test_state",
        build_payment_test_state(),
    )
    active_invoice = get_active_payment_test_invoice(test_state)
    if action in {"status", "recheck"} and len(args) == 2:
        if getattr(update.effective_chat, "type", None) != "private":
            await update.message.reply_text("❌ Usa este comando en el chat privado.")
            return
        try:
            archived = get_archived_payment_test_invoice(test_state, args[1])
        except PaymentTestInvoiceConflict:
            await update.message.reply_text("❌ Hay varias pruebas con ese ID.")
            return
        if archived is None:
            await update.message.reply_text("❌ No existe una prueba archivada con ese ID.")
            return
        if action == "recheck":
            try:
                result = await recheck_archived_payment_test_invoice(
                    config, state, args[1]
                )
            except ValueError:
                await update.message.reply_text("❌ La verificación NWC no está configurada.")
                return
            except (KeyError, PaymentTestInvoiceConflict):
                await update.message.reply_text("❌ La prueba archivada cambió. Consulta su estado.")
                return
            except Exception:
                logger.exception("Could not recheck archived payment test invoice.")
                await update.message.reply_text("❌ No se pudo verificar la prueba. Revisa los logs.")
                return
            if result == "settled":
                await update.message.reply_text(
                    f"✅ Pago de prueba confirmado: {args[1]} "
                    f"({archived['amount_sats']} sats).\n"
                    "Este resultado no modificó ninguna membresía real."
                )
            elif result == "already_settled":
                await update.message.reply_text("✅ Esta prueba ya estaba confirmada como pagada.")
            else:
                await update.message.reply_text(
                    f"🧪 La prueba {args[1]} no tiene un pago confirmado "
                    f"(resultado: {result}). No se marcó como pagada."
                )
            return

    if action == "status":
        invoice = (
            get_archived_payment_test_invoice(test_state, args[1])
            if len(args) == 2
            else get_latest_payment_test_invoice(test_state)
        )
        if invoice is None:
            await update.message.reply_text("🧪 No hay una prueba de pago activa.")
            return
        status_message = _format_payment_test_status(invoice)
        try:
            await update.message.reply_photo(
                photo=build_invoice_qr(invoice["invoice"]),
                caption=status_message,
            )
        except Exception:
            logger.exception("Could not send payment test status QR; using text fallback.")
            await update.message.reply_text(status_message)
        return

    if action == "cancel":
        if active_invoice is None:
            await update.message.reply_text("🧪 No hay una prueba pendiente para cancelar.")
            return
        try:
            state["payment_test_state"] = cancel_payment_test_invoice(
                test_state,
                cancelled_at=datetime.now(timezone.utc),
            )
        except PaymentTestInvoiceConflict:
            await update.message.reply_text(
                "❌ La prueba ya no está pendiente. Usa /paymenttest reset para "
                "archivarla y comenzar otra."
            )
            return
        save_payment_test_state(
            config["PAYMENT_TEST_STATE_FILE"],
            state["payment_test_state"],
        )
        await update.message.reply_text(
            "✅ La prueba de pago fue cancelada. Su historial se conserva y "
            "puedes crear una nueva con /paymenttest."
        )
        return

    if action == "reset":
        if active_invoice is None:
            await update.message.reply_text(
                "🧪 No hay una prueba activa para reiniciar. Usa /paymenttest "
                "para crear una nueva."
            )
            return
        state["payment_test_state"] = reset_payment_test_invoice(
            test_state,
            reset_at=datetime.now(timezone.utc),
        )
        save_payment_test_state(
            config["PAYMENT_TEST_STATE_FILE"],
            state["payment_test_state"],
        )
        await update.message.reply_text(
            "✅ La prueba fue reiniciada. Su historial se conserva y puedes "
            "crear una nueva con /paymenttest."
        )
        return

    if active_invoice is not None:
        await update.message.reply_text(
            "🧪 Ya hay una prueba de pago activa.\n"
            "Usa /paymenttest status para consultar su estado."
        )
        return

    if not config.get("PAYMENT_VERIFICATION_ENABLED", False):
        await update.message.reply_text(
            "❌ La verificación automática de pagos está desactivada."
        )
        return

    connection_uri = str(config.get("PAYMENT_NWC_URI", "")).strip()
    if not connection_uri:
        await update.message.reply_text("❌ No hay una conexión NWC configurada.")
        return

    try:
        amount_sats = normalize_payment_test_amount_sats(
            config.get("PAYMENT_TEST_INVOICE_AMOUNT_SATS", 100)
        )
        expiry_seconds = int(config.get("PAYMENT_INVOICE_EXPIRY_SECONDS", 0))
        if expiry_seconds <= 0:
            raise ValueError("Invalid invoice expiry")
    except ValueError:
        await update.message.reply_text(
            "❌ La configuración de la factura de prueba no es válida."
        )
        return

    now = datetime.now(timezone.utc)
    test_id = f"test-{now.strftime('%Y%m%d-%H%M%S')}"
    try:
        invoice = await NwcInvoiceClient(connection_uri).make_invoice(
            amount_msat=amount_sats * 1000,
            description="Prueba de pago del bot",
            expiry_seconds=expiry_seconds,
        )
        normalized_state = record_payment_test_invoice(
            test_state,
            invoice,
            amount_sats,
            test_id,
            created_at=now,
        )
    except Exception:
        logger.exception("Could not create isolated payment test invoice.")
        await update.message.reply_text(
            "❌ No se pudo crear la factura de prueba. Revisa los logs del servicio."
        )
        return

    state["payment_test_state"] = normalized_state
    save_payment_test_state(config["PAYMENT_TEST_STATE_FILE"], normalized_state)
    invoice_value = normalized_state["active_invoice"]["invoice"]
    invoice_details = (
        "🧪 Factura de prueba creada\n\n"
        f"ID: {test_id}\n"
        f"Monto: {amount_sats} sats ({amount_sats * 1000} msat)\n"
        f"Expiración: {expiry_seconds} segundos"
    )
    invoice_message = (
        f"{invoice_details}\n\n"
        "Escanea el código QR o copia esta factura Lightning:\n"
        f"{invoice_value}\n\n"
        "Págala para probar la detección automática. Este pago no modifica "
        "ninguna membresía real."
    )
    try:
        qr_image = build_invoice_qr(invoice_value)
        await update.message.reply_photo(
            photo=qr_image,
            caption=invoice_message,
        )
    except Exception:
        logger.exception("Could not send payment test QR; using text fallback.")
        await update.message.reply_text(invoice_message)


async def monthly_calendar(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id):
    """Start an administrator-only monthly calendar image upload."""
    if update.effective_user.id != admin_id:
        return

    raw_args = update.message.text.partition(" ")[2].strip()
    parts = [part.strip() for part in raw_args.split("|", 1)] if raw_args else []
    try:
        month = parse_calendar_month(parts[0] if parts else "")
    except ValueError:
        await update.message.reply_text(
            "❌ El mes debe tener formato AAAA-MM."
        )
        return

    caption = parts[1] if len(parts) == 2 else ""
    context.user_data["monthly_calendar_upload"] = {
        "month": month,
        "caption": caption,
    }
    await update.message.reply_text(
        f"✅ Calendario de {month} listo. Ahora envía la imagen para subirla o reemplazarla."
    )


async def handle_monthly_calendar_photo(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
    config,
):
    """Persist an administrator's uploaded monthly calendar image."""
    if update.effective_user.id != admin_id:
        return

    upload = context.user_data.get("monthly_calendar_upload")
    if not upload:
        return

    image_file_id = update.message.photo[-1].file_id
    calendar = build_monthly_calendar(
        upload["month"],
        image_file_id,
        caption=upload["caption"],
    )
    stored_calendar = state.setdefault("monthly_calendar", {})
    stored_calendar.clear()
    stored_calendar.update(calendar)
    save_monthly_calendar(config["MONTHLY_CALENDAR_FILE"], calendar)
    context.user_data.pop("monthly_calendar_upload", None)
    await update.message.reply_text(
        f"✅ Calendario de {upload['month']} guardado correctamente."
    )


async def handle_admin_photo(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
    config,
):
    """Route an administrator photo to its active upload workflow."""
    if context.user_data.get("monthly_calendar_upload"):
        await handle_monthly_calendar_photo(update, context, admin_id, state, config)
        return
    if context.user_data.get("imported_flyer_event_key"):
        await handle_imported_flyer_photo(update, context, admin_id, state, config)
        return
    await handle_manual_promo_photo(update, context, admin_id, state, config)


async def flyers(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state):
    """List imported events that still need a manually assigned flyer."""
    if update.effective_user.id != admin_id:
        return

    missing_events = get_events_missing_flyers(state.get("imported_events", {}))
    if not missing_events:
        await update.message.reply_text("✅ No hay eventos importados pendientes de flyer.")
        return

    keyboard = []
    for event in missing_events[:10]:
        label = format_imported_event_label(event)
        keyboard.append([
            InlineKeyboardButton(
                label[:60],
                callback_data=f"imported_flyer_{event['key']}",
            )
        ])
    await update.message.reply_text(
        "Selecciona el evento importado al que quieres asignar un flyer:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


def format_imported_event_label(event):
    """Return an imported-event button label with its day and month."""
    summary = str(event.get("summary", "Evento"))
    start = event.get("start", {})
    start_value = start.get("dateTime", start.get("date"))
    if start_value:
        try:
            event_date = datetime.fromisoformat(
                str(start_value).replace("Z", "+00:00")
            )
            return f"📸 {summary} · {event_date.day:02d}/{event_date.month:02d}"
        except ValueError:
            pass
    return f"📸 {summary}"


async def handle_imported_flyer_selection(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
):
    """Start the photo upload workflow for one imported event."""
    query = update.callback_query
    if query.from_user.id != admin_id:
        return

    await query.answer()
    event_key = query.data.removeprefix("imported_flyer_")
    event = state.get("imported_events", {}).get(event_key)
    if not event or event.get("flyer_file_id"):
        await query.edit_message_text("❌ Ese evento ya no necesita un flyer.")
        return

    context.user_data["imported_flyer_event_key"] = event_key
    await query.edit_message_text(
        f"📸 Envía ahora el flyer para: {escape(event.get('summary', 'Evento'))}",
        parse_mode=ParseMode.HTML,
    )


async def handle_imported_flyer_photo(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
    config,
):
    """Persist an administrator's flyer assignment for an imported event."""
    if update.effective_user.id != admin_id:
        return

    event_key = context.user_data.get("imported_flyer_event_key")
    if not event_key:
        return

    image_file_id = update.message.photo[-1].file_id
    event = assign_imported_event_flyer(
        state.setdefault("imported_events", {}),
        event_key,
        image_file_id,
    )
    if not event:
        context.user_data.pop("imported_flyer_event_key", None)
        await update.message.reply_text("❌ No se encontró el evento importado.")
        return

    save_imported_events(config["IMPORTED_EVENTS_FILE"], state["imported_events"])
    context.user_data.pop("imported_flyer_event_key", None)
    await update.message.reply_text(
        f"✅ Flyer asignado a: {escape(event.get('summary', 'Evento'))}",
        parse_mode=ParseMode.HTML,
    )


async def manual_promo(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id):
    """Start staging a manually supplied event flyer and publication text."""
    if update.effective_user.id != admin_id:
        return

    raw_args = update.message.text.partition(" ")[2].strip()
    parts = [part.strip() for part in raw_args.split("|", 3)]
    if len(parts) != 4 or any(not part for part in parts):
        await update.message.reply_text(
            "Uso: /manualpromo AAAA-MM-DD HH:MM | Título | Lugar | Texto de publicación"
        )
        return

    try:
        event_start = datetime.fromisoformat(parts[0])
    except ValueError:
        await update.message.reply_text(
            "❌ La fecha debe tener formato AAAA-MM-DD HH:MM."
        )
        return

    if event_start.tzinfo is None:
        event_start = event_start.replace(tzinfo=get_community_timezone())

    if event_start <= datetime.now(event_start.tzinfo):
        await update.message.reply_text("❌ La fecha del evento debe estar en el futuro.")
        return

    context.user_data["manual_promo_draft"] = {
        "event_id": f"manual-{event_start.strftime('%Y%m%dT%H%M%S')}",
        "summary": parts[1],
        "location": parts[2],
        "event_start": event_start.isoformat(),
        "text": parts[3],
    }
    await update.message.reply_text(
        "✅ Datos guardados. Ahora envía el flyer como una foto para continuar."
    )


def parse_linked_event_input(raw_text, display_order, event_group_id):
    """Parse one guided linked-event input line into a validated segment."""
    parts = [part.strip() for part in raw_text.split("|")]
    if len(parts) != 6:
        raise ValueError(
            "Usa: Título | Inicio | Fin (opcional) | Lugar | "
            "URL (opcional) | Relación (opcional)"
        )

    summary, start_text, end_text, location, url, relationship = parts
    if not summary or not start_text or not location:
        raise ValueError("Título, inicio y lugar son obligatorios.")

    try:
        event_start = datetime.fromisoformat(start_text)
    except ValueError as exc:
        raise ValueError("El inicio debe tener formato AAAA-MM-DD HH:MM.") from exc
    if event_start.tzinfo is None:
        event_start = event_start.replace(tzinfo=get_community_timezone())
    if event_start <= datetime.now(event_start.tzinfo):
        raise ValueError("La fecha del evento debe estar en el futuro.")

    event_end = None
    if end_text:
        try:
            event_end = datetime.fromisoformat(end_text)
        except ValueError as exc:
            raise ValueError("El fin debe tener formato AAAA-MM-DD HH:MM.") from exc
        if event_end.tzinfo is None:
            event_end = event_end.replace(tzinfo=event_start.tzinfo)

    return build_linked_event(
        event_id=f"{event_group_id}-event-{display_order + 1}",
        summary=summary,
        event_start=event_start.isoformat(),
        event_end=event_end.isoformat() if event_end else None,
        location=location,
        url=url,
        relationship=relationship,
        display_order=display_order,
    )


async def linked_promo(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id):
    """Start the guided administrator workflow for a linked-event promo."""
    if update.effective_user.id != admin_id:
        return

    draft_id = f"linked-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}"
    context.user_data["linked_promo_draft"] = {
        "event_group_id": draft_id,
        "events": [],
        "phase": "events",
    }
    await update.message.reply_text(
        "✅ Promo de eventos relacionados iniciado.\n\n"
        "Envía cada evento en una línea con este formato:\n"
        "Título | AAAA-MM-DD HH:MM | AAAA-MM-DD HH:MM (opcional) | "
        "Lugar | URL (opcional) | Relación (opcional)\n\n"
        "Ejemplo:\n"
        "Forks Meetup | 2026-10-20 18:00 | 2026-10-20 20:00 | "
        "Community Space | https://ejemplo.com |\n\n"
        "Agrega al menos dos eventos y después escribe /linkedpromodone.\n"
        "Para cancelar: /linkedpromocancel"
    )


async def linked_promo_done(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id):
    """Move a linked-event draft from event entry to publication text."""
    if update.effective_user.id != admin_id:
        return

    draft = context.user_data.get("linked_promo_draft")
    if not draft:
        await update.message.reply_text("❌ No hay un promo de eventos relacionados activo.")
        return
    if len(draft["events"]) < 2:
        await update.message.reply_text("❌ Agrega al menos dos eventos antes de continuar.")
        return

    try:
        draft["events"] = validate_linked_events(draft["events"])
    except ValueError as exc:
        await update.message.reply_text(f"❌ {exc}")
        return

    draft["phase"] = "text"
    await update.message.reply_text(
        "✅ Eventos guardados. Ahora envía el texto de publicación.\n"
        "Puedes explicar la relación entre los eventos y añadir hashtags."
    )


async def linked_promo_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id):
    """Cancel the active linked-event administrator workflow."""
    if update.effective_user.id != admin_id:
        return

    removed = context.user_data.pop("linked_promo_draft", None)
    await update.message.reply_text(
        "🗑 Promo de eventos relacionados cancelado."
        if removed
        else "No hay un promo de eventos relacionados activo."
    )


async def handle_linked_promo_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
):
    """Handle one event line or the publication text in a linked-event draft."""
    if update.effective_user.id != admin_id:
        return

    draft = context.user_data.get("linked_promo_draft")
    if not draft or not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    if draft["phase"] == "events":
        try:
            event = parse_linked_event_input(
                text,
                len(draft["events"]),
                draft["event_group_id"],
            )
        except ValueError as exc:
            await update.message.reply_text(f"❌ {exc}")
            return
        draft["events"].append(event)
        await update.message.reply_text(
            f"✅ Evento {len(draft['events'])} guardado: {escape(event['summary'])}.\n"
            "Agrega otro evento o escribe /linkedpromodone.",
            parse_mode=ParseMode.HTML,
        )
        return

    if draft["phase"] != "text":
        return
    if not text:
        await update.message.reply_text("❌ El texto de publicación no puede estar vacío.")
        return

    events = validate_linked_events(draft["events"])
    first_event = events[0]
    promo = build_manual_promo(
        draft["event_group_id"],
        " + ".join(event["summary"] for event in events),
        first_event["event_start"],
        text,
        "",
        location=first_event["location"],
        linked_events=events,
    )
    draft.clear()
    draft.update(promo)
    draft["phase"] = "photo"
    context.user_data["manual_promo_draft"] = draft
    context.user_data.pop("linked_promo_draft", None)
    await update.message.reply_text(
        "✅ Texto guardado. Ahora envía el flyer como una foto para continuar."
    )


async def handle_manual_promo_photo(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
    config,
):
    """Store the admin's uploaded flyer and show a confirmation preview."""
    if update.effective_user.id != admin_id:
        return

    draft = context.user_data.get("manual_promo_draft")
    if not draft:
        return

    image_file_id = update.message.photo[-1].file_id
    promo = build_manual_promo(
        draft["event_id"],
        draft["summary"],
        draft["event_start"],
        draft["text"],
        image_file_id,
        location=draft["location"],
        linked_events=draft.get("linked_events"),
    )
    promo["status"] = "pending"
    state.setdefault("manual_promos", {})[draft["event_id"]] = promo
    save_manual_promos(config["MANUAL_PROMOS_FILE"], state["manual_promos"])
    context.user_data.pop("manual_promo_draft", None)

    caption = format_manual_promo_preview(promo)
    keyboard = [[
        InlineKeyboardButton(
            "🧪 Enviar prueba",
            callback_data=f"manual_test_{draft['event_id']}",
        ),
    ], [
        InlineKeyboardButton(
            "✅ Enviar ahora",
            callback_data=f"manual_send_now_{draft['event_id']}",
        ),
        InlineKeyboardButton(
            "🕒 Programar primer aviso",
            callback_data=f"manual_schedule_{draft['event_id']}",
        ),
    ], [
        InlineKeyboardButton(
            "🗑 Cancelar",
            callback_data=f"manual_cancel_{draft['event_id']}",
        ),
    ]]
    await update.message.reply_photo(
        photo=image_file_id,
        caption=caption,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


def format_manual_promo_delivery_result(result):
    """Format DM and group delivery counts for an admin confirmation."""
    return (
        "DM enviados: {subscribers_sent}\n"
        "Grupos enviados: {groups_sent}\n"
        "Fallos en DMs: {subscriber_failures}\n"
        "Fallos en grupos: {group_failures}"
    ).format(**result)


async def handle_manual_promo_send_now(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
    config,
):
    """Send a staged manual promo immediately to DMs and groups."""
    query = update.callback_query
    if query.from_user.id != admin_id:
        return

    await query.answer()
    promo_id = query.data.removeprefix("manual_send_now_")
    promo = state.setdefault("manual_promos", {}).get(promo_id)
    if not promo:
        await query.edit_message_caption("❌ El promo manual ya no existe.")
        return

    now = datetime.now(get_community_timezone())
    promo["status"] = "active"
    set_first_notification_schedule(promo, now)
    stage = get_manual_promo_stage(
        promo,
        now,
        config.get("REMINDER_RULES", {}),
        config.get("EVENT_SAME_DAY_REMINDER_HOUR", 13),
        config.get("EVENT_MORNING_REMINDER_LEAD_HOURS", 2),
    ) or "initial"
    result = await deliver_manual_promo(
        context,
        promo,
        state.setdefault("subscribers", set()),
        state.setdefault("groups", set()),
        stage,
        is_first_notification=True,
        community_group_url=config.get("COMMUNITY_GROUP_URL", ""),
        group_notification_categories=state.get("group_notification_categories"),
    )
    save_manual_promos(config["MANUAL_PROMOS_FILE"], state["manual_promos"])
    await query.edit_message_caption(
        f"✅ Primera notificación enviada: {escape(promo['summary'])}\n\n"
        f"{format_manual_promo_delivery_result(result)}",
        parse_mode=ParseMode.HTML,
    )


async def handle_manual_promo_test(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
    config=None,
):
    """Send a staged manual promo test only to the administrator's DM."""
    query = update.callback_query
    if query.from_user.id != admin_id:
        return

    await query.answer()
    promo_id = query.data.removeprefix("manual_test_")
    promo = state.setdefault("manual_promos", {}).get(promo_id)
    if not promo:
        await query.edit_message_caption("❌ El promo manual ya no existe.")
        return

    result = await deliver_manual_promo_test(
        context,
        promo,
        admin_id,
        (config or {}).get("COMMUNITY_GROUP_URL", ""),
    )
    if result["failures"]:
        message = "❌ No se pudo enviar la prueba a tu DM."
    else:
        message = (
            f"🧪 <b>MODO PRUEBA</b>\n\n"
            f"✅ Prueba enviada solo a tu DM: {escape(promo['summary'])}"
        )
    await query.edit_message_caption(message, parse_mode=ParseMode.HTML)


async def handle_manual_promo_schedule(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
):
    """Ask the admin for the first-notification date and time."""
    query = update.callback_query
    if query.from_user.id != admin_id:
        return

    await query.answer()
    promo_id = query.data.removeprefix("manual_schedule_")
    if promo_id not in state.setdefault("manual_promos", {}):
        await query.edit_message_caption("❌ El promo manual ya no existe.")
        return

    context.user_data["manual_promo_schedule_id"] = promo_id
    await query.edit_message_caption(
        "🕒 Escribe la fecha y hora del primer aviso en formato "
        "AAAA-MM-DD HH:MM (hora de Guadalajara).",
    )


async def handle_manual_promo_schedule_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
    config,
):
    """Validate and persist a scheduled first notification from admin text."""
    if update.effective_user.id != admin_id:
        return

    promo_id = context.user_data.get("manual_promo_schedule_id")
    if not promo_id:
        return

    promo = state.setdefault("manual_promos", {}).get(promo_id)
    if not promo:
        context.user_data.pop("manual_promo_schedule_id", None)
        await update.message.reply_text("❌ El promo manual ya no existe.")
        return

    try:
        scheduled_for = datetime.fromisoformat(update.message.text.strip())
    except ValueError:
        await update.message.reply_text(
            "❌ Usa el formato AAAA-MM-DD HH:MM para programar el primer aviso."
        )
        return

    if scheduled_for.tzinfo is None:
        scheduled_for = scheduled_for.replace(tzinfo=get_community_timezone())
    now = datetime.now(get_community_timezone())
    event_start = datetime.fromisoformat(
        str(promo["event_start"]).replace("Z", "+00:00")
    )
    if event_start.tzinfo is None:
        event_start = event_start.replace(tzinfo=get_community_timezone())

    if scheduled_for <= now:
        await update.message.reply_text("❌ El primer aviso debe estar en el futuro.")
        return
    if scheduled_for >= event_start:
        await update.message.reply_text(
            "❌ El primer aviso debe ser antes del inicio del evento."
        )
        return

    promo["status"] = "active"
    set_first_notification_schedule(promo, scheduled_for)
    save_manual_promos(config["MANUAL_PROMOS_FILE"], state["manual_promos"])
    context.user_data.pop("manual_promo_schedule_id", None)
    await update.message.reply_text(
        f"✅ Primer aviso programado para {scheduled_for.strftime('%d/%m/%Y %H:%M')} "
        "(hora de Guadalajara).\n"
        "Se enviará a los suscriptores y grupos configurados."
    )


async def handle_manual_promo_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
    config,
):
    """Activate a legacy staged promo without sending an immediate notification."""
    query = update.callback_query
    if query.from_user.id != admin_id:
        return

    await query.answer()
    promo_id = query.data.removeprefix("manual_confirm_")
    promo = state.setdefault("manual_promos", {}).get(promo_id)
    if not promo:
        await query.edit_message_caption("❌ El promo manual ya no existe.")
        return

    promo["status"] = "active"
    save_manual_promos(config["MANUAL_PROMOS_FILE"], state["manual_promos"])
    await query.edit_message_caption(
        f"✅ Promo activado para recordatorios: {escape(promo['summary'])}",
        parse_mode=ParseMode.HTML,
    )


async def handle_manual_promo_cancel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    state,
    config,
):
    """Delete a manually staged promo after admin cancellation."""
    query = update.callback_query
    if query.from_user.id != admin_id:
        return

    await query.answer()
    promo_id = query.data.removeprefix("manual_cancel_")
    promo = state.setdefault("manual_promos", {}).pop(promo_id, None)
    if promo:
        save_manual_promos(config["MANUAL_PROMOS_FILE"], state["manual_promos"])
        await query.edit_message_caption("🗑 Promo manual eliminado.")
    else:
        await query.edit_message_caption("❌ El promo manual ya no existe.")


def format_coffee_host_schedule(schedule, hosts, reference_date):
    """Format upcoming Saturday assignments for the admin command."""
    lines = ["☕ <b>Próximos anfitriones del café</b>"]
    for saturday in upcoming_saturdays(reference_date):
        date_key = saturday.isoformat()
        assignment = schedule.get(date_key)
        if not assignment:
            lines.append(f"\n<b>{saturday.strftime('%d/%m/%Y')}</b>: Sin asignar")
            continue

        host_names = [
            hosts.get(host_id, {}).get("name", host_id)
            for host_id in assignment.get("hosts", [])
        ]
        host_text = ", ".join(escape(name) for name in host_names) or "Sin anfitriones"
        venue = escape(assignment.get("venue") or "Lugar pendiente")
        start_time = escape(assignment.get("start_time") or "Hora pendiente")
        lines.append(
            f"\n<b>{saturday.strftime('%d/%m/%Y')}</b>: {host_text}"
            f"\n📍 {venue} · ⏰ {start_time}"
        )
        if assignment.get("notes"):
            lines.append(f"\n📝 {escape(assignment['notes'])}")

    active_hosts = [
        f"<code>{escape(host_id)}</code> - {escape(data.get('name', host_id))}"
        for host_id, data in hosts.items()
        if isinstance(data, dict) and data.get("active", True)
    ]
    inactive_hosts = [
        f"<code>{escape(host_id)}</code> - {escape(data.get('name', host_id))}"
        for host_id, data in hosts.items()
        if isinstance(data, dict) and not data.get("active", True)
    ]
    lines.append("\n<b>Anfitriones activos:</b>")
    lines.extend(active_hosts or ["Ninguno configurado"])
    lines.append("\n<b>Anfitriones inactivos:</b>")
    lines.extend(inactive_hosts or ["Ninguno"])
    lines.append(
        "\nUso: <code>/coffeehost add | Nombre | Telegram ID</code>"
        "\n<code>/coffeehost remove | Nombre o host-id</code>"
        "\n<code>/coffeehost AAAA-MM-DD Nombre 1,Nombre 2 | Lugar | 11:00 | Notas</code>"
    )
    lines.append("Para borrar una asignación: <code>/coffeehost AAAA-MM-DD clear</code>")
    return "".join(lines)


async def coffee_host(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state, config):
    """View or update Saturday coffee host assignments."""
    if update.effective_user.id != admin_id:
        return

    raw_args = update.message.text.partition(" ")[2].strip()
    schedule = state.setdefault("coffee_host_schedule", {})
    hosts = state.setdefault("coffee_hosts", {})

    if not raw_args:
        today = datetime.now(get_community_timezone()).date()
        await update.message.reply_text(
            format_coffee_host_schedule(schedule, hosts, today),
            parse_mode=ParseMode.HTML,
        )
        return

    command_parts = [part.strip() for part in raw_args.split("|")]
    action = command_parts[0].lower()

    if action == "add":
        if len(command_parts) != 3 or not command_parts[1] or not command_parts[2]:
            await update.message.reply_text(
                "Uso: /coffeehost add | Nombre | Telegram ID"
            )
            return

        try:
            telegram_id = int(command_parts[2])
        except ValueError:
            await update.message.reply_text("❌ El Telegram ID debe ser numérico.")
            return

        if telegram_id <= 0:
            await update.message.reply_text("❌ El Telegram ID debe ser positivo.")
            return

        if any(
            isinstance(host, dict) and host.get("telegram_id") == telegram_id
            for host in hosts.values()
        ):
            await update.message.reply_text("❌ Ese Telegram ID ya está registrado.")
            return

        host_id = next_coffee_host_id(hosts)
        hosts[host_id] = build_coffee_host(command_parts[1], telegram_id)
        save_coffee_hosts(config["COFFEE_HOSTS_FILE"], hosts)
        await update.message.reply_text(
            f"✅ Anfitrión agregado: {host_id} - {escape(command_parts[1])}",
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "remove":
        if len(command_parts) != 2 or not command_parts[1]:
            await update.message.reply_text("Uso: /coffeehost remove | Nombre o host-id")
            return

        host_reference = command_parts[1]
        try:
            host_id = resolve_coffee_host_id(hosts, host_reference, active_only=False)
        except LookupError:
            await update.message.reply_text(
                f"❌ Anfitrión no encontrado: {escape(host_reference)}",
                parse_mode=ParseMode.HTML,
            )
            return
        except ValueError:
            matches = find_coffee_host_ids(hosts, host_reference, active_only=False)
            match_text = ", ".join(matches)
            await update.message.reply_text(
                f"❌ Referencia ambigua: {escape(host_reference)} ({escape(match_text)})",
                parse_mode=ParseMode.HTML,
            )
            return

        host = hosts[host_id]
        if not host.get("active", True):
            host_name = escape(host.get("name", host_id))
            await update.message.reply_text(f"ℹ️ El anfitrión ya estaba inactivo: {host_name}")
            return

        host["active"] = False
        save_coffee_hosts(config["COFFEE_HOSTS_FILE"], hosts)
        await update.message.reply_text(
            f"✅ Anfitrión desactivado: {escape(host.get('name', host_id))} ({escape(host_id)})",
            parse_mode=ParseMode.HTML,
        )
        return

    assignment_parts = command_parts[0].split()
    if len(assignment_parts) < 2:
        await update.message.reply_text(
            "Uso: /coffeehost AAAA-MM-DD Nombre 1,Nombre 2 | Lugar | 11:00 | Notas"
        )
        return

    date_key = assignment_parts[0]
    try:
        saturday = date.fromisoformat(date_key)
    except ValueError:
        await update.message.reply_text("❌ La fecha debe tener formato AAAA-MM-DD.")
        return

    if saturday.weekday() != 5:
        await update.message.reply_text("❌ La fecha debe ser un sábado.")
        return

    host_references = [
        reference.strip()
        for reference in " ".join(assignment_parts[1:]).split(",")
        if reference.strip()
    ]
    if len(host_references) == 1 and host_references[0].lower() == "clear":
        if date_key in schedule:
            del schedule[date_key]
            save_json(config["COFFEE_HOST_SCHEDULE_FILE"], schedule)
        await update.message.reply_text(f"✅ Asignación eliminada para {date_key}.")
        return

    if not host_references:
        await update.message.reply_text("❌ Debes indicar al menos un anfitrión.")
        return

    host_ids = []
    missing_hosts = []
    ambiguous_hosts = []
    for reference in host_references:
        try:
            host_id = resolve_coffee_host_id(hosts, reference)
        except LookupError:
            missing_hosts.append(reference)
            continue
        except ValueError:
            matches = find_coffee_host_ids(hosts, reference)
            ambiguous_hosts.append(f"{reference} ({', '.join(matches)})")
            continue
        if host_id not in host_ids:
            host_ids.append(host_id)

    if missing_hosts or ambiguous_hosts:
        unavailable = [*missing_hosts, *ambiguous_hosts]
        await update.message.reply_text(
            "❌ Anfitriones no disponibles o ambiguos: "
            + ", ".join(escape(reference) for reference in unavailable),
            parse_mode=ParseMode.HTML,
        )
        return

    venue = command_parts[1] if len(command_parts) > 1 and command_parts[1] else config["COFFEE_DEFAULT_VENUE"]
    start_time = command_parts[2] if len(command_parts) > 2 and command_parts[2] else config["COFFEE_DEFAULT_START_TIME"]
    notes = command_parts[3] if len(command_parts) > 3 else ""
    schedule[date_key] = build_coffee_assignment(host_ids, venue, start_time, notes)
    save_json(config["COFFEE_HOST_SCHEDULE_FILE"], schedule)
    immediate_result = await send_immediate_coffee_host_reminder(
        context,
        config,
        state,
        date_key,
    )
    disabled_hosts = []
    notification_preferences = state.get("notification_preferences")
    if notification_preferences is not None:
        for host_id in host_ids:
            telegram_id = hosts[host_id].get("telegram_id")
            if not is_notification_enabled(
                notification_preferences,
                telegram_id,
                "coffee",
            ):
                disabled_hosts.append(hosts[host_id].get("name", host_id))

    warning = ""
    if disabled_hosts:
        warning = (
            "\n⚠️ Notificaciones de café desactivadas para: "
            f"{', '.join(disabled_hosts)}. Deben activarlas en /suscripciones."
        )
    delivery_note = ""
    if immediate_result["sent"]:
        delivery_note = "\n📨 Recordatorio inmediato enviado."
    elif immediate_result["failed"]:
        delivery_note = "\n⚠️ No se pudo enviar el recordatorio inmediato."
    elif immediate_result["skipped"]:
        delivery_note = "\nℹ️ El recordatorio inmediato no se envió a los anfitriones omitidos."
    await update.message.reply_text(
        f"✅ Anfitriones asignados para {date_key}: "
        f"{', '.join(escape(hosts[host_id].get('name', host_id)) for host_id in host_ids)}\n"
        f"📍 {escape(venue)} · ⏰ {escape(start_time)}{warning}{delivery_note}",
        parse_mode=ParseMode.HTML,
    )

def save_pending_promos(config, state):
    """
    Saves only JSON-serializable data to disk, ensuring BytesIO buffers are stripped.
    """
    clean_pending = {}
    for uid, data in state['pending_promos'].items():
        clean_data = data.copy()
        # If the image is a buffer, we don't save it (it should have been converted to file_id)
        if isinstance(clean_data.get('image'), BytesIO):
            continue 
        clean_pending[uid] = clean_data
    save_json(config['PENDING_PROMOS_FILE'], clean_pending)


def _has_configured_openai_key(value):
    """Return whether an OpenAI key value is non-empty and not a template placeholder."""
    normalized = str(value or "").strip().lower()
    return bool(normalized) and not (
        normalized.startswith("your_")
        or normalized in {"changeme", "replace_me", "placeholder"}
    )


def status_overview_keyboard():
    """Build read-only navigation buttons for the administrator status view."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("👥 Members", callback_data="status_detail:members"),
            InlineKeyboardButton("☕ Coffee hosts", callback_data="status_detail:coffee_hosts"),
        ],
        [
            InlineKeyboardButton("📢 Groups", callback_data="status_detail:groups"),
            InlineKeyboardButton("🔔 Subscriptions", callback_data="status_detail:subscriptions"),
        ],
    ])


def status_detail_keyboard():
    """Build the navigation button used by status detail views."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("↩ Back to status", callback_data="status_overview")]
    ])


def format_status_overview(state, config):
    """Format the read-only administrator status overview."""
    status_snapshot = build_admin_status_snapshot(state)
    status_counts = status_snapshot["counts"]
    calendar_enabled = config.get("ENABLE_CALENDAR_POLLING", True)
    coffee_enabled = config.get("ENABLE_COFFEE_HOST_REMINDERS", True)
    manual_promos_enabled = config.get("ENABLE_MANUAL_PROMO_REMINDERS", True)
    payment_enabled = config.get("ENABLE_PAYMENT_REMINDERS", True)
    payment_group_configured = bool(config.get("MEMBERS_GROUP_ID", 0))
    same_day_hour = config.get("EVENT_SAME_DAY_REMINDER_HOUR", 13)
    morning_lead_hours = config.get("EVENT_MORNING_REMINDER_LEAD_HOURS", 2)
    payment_hour = config.get("PAYMENT_REMINDER_HOUR", 9)
    payment_state = state.get("payment_state", {})
    payment_period = payment_state.get("period")
    if not payment_period and isinstance(payment_state.get("periods"), dict):
        payment_period = current_billing_period()
    payment_period = payment_period or "Sin periodo"
    coworking_enabled = config.get("ENABLE_COWORKING_NOTIFICATIONS", True)
    coworking_weekday = config.get("COWORKING_WEEKDAY", 2)
    coworking_hour = config.get("COWORKING_HOUR", 10)
    coworking_quiet_hours = config.get("COWORKING_QUIET_WINDOW_HOURS", 24)
    coworking_state = state.get("coworking", {})
    coworking_last_sent = coworking_state.get("last_sent_week", "Nunca")
    community_name = escape(str(config.get("COMMUNITY_NAME", "BTC GDL")))
    msg = (
        f"📊 <b>{community_name} Bot Status</b>\n\n"
        f"👤 <b>Known users:</b> {status_counts['known_users']}\n"
        f"👥 <b>Subscribers:</b> {status_counts['subscribers']}\n"
        f"📢 <b>Broadcast Groups:</b> {status_counts['broadcast_groups']}\n"
        f"📝 <b>Pending Promos:</b> {len(state['pending_promos'])}\n\n"
        f"🤖 <b>OpenAI:</b> {'✅ Configured' if _has_configured_openai_key(config.get('OPENAI_API_KEY')) else '❌ Missing or placeholder key'}\n"
        f"📅 <b>Calendar polling:</b> {'✅ Enabled' if calendar_enabled else '⛔ Disabled'}\n"
        f"☕ <b>Coffee reminders:</b> {'✅ Enabled' if coffee_enabled else '⛔ Disabled'}\n"
        f"📰 <b>Manual promo reminders:</b> {'✅ Enabled' if manual_promos_enabled else '⛔ Disabled'}\n"
        f"💳 <b>Payment reminders:</b> {'✅ Enabled' if payment_enabled else '⛔ Disabled'}\n"
        f"🏠 <b>Payment group:</b> {'✅ Configured' if payment_group_configured else '❌ Missing'}\n"
        f"👥 <b>Members:</b> {status_counts['active_members']}/{status_counts['members']} active\n"
        f"☕ <b>Coffee hosts:</b> {status_counts['active_coffee_hosts']}/{status_counts['coffee_hosts']} active\n"
        f"💳 <b>Payment members:</b> {status_counts['members']}\n"
        f"📆 <b>Payment period:</b> {escape(str(payment_period))}\n"
        f"🕘 <b>Payment reminder hour:</b> {payment_hour:02d}:00\n"
        f"🏠 <b>Coworking invitations:</b> {'✅ Enabled' if coworking_enabled else '⛔ Disabled'}\n"
        f"📅 <b>Coworking slot:</b> weekday {coworking_weekday}, {coworking_hour:02d}:00\n"
        f"🔕 <b>Coworking quiet window:</b> {coworking_quiet_hours} hours\n"
        f"📤 <b>Last coworking send:</b> {escape(str(coworking_last_sent))}\n"
        f"🔔 <b>Same-day event reminder:</b> {same_day_hour:02d}:00\n"
        f"🌅 <b>Morning-event fallback:</b> {morning_lead_hours} hours before\n"
        f"⏱ <b>Check Interval:</b> {config.get('CHECK_INTERVAL_MINUTES')} min"
    )
    return msg


def _status_user_label(record):
    """Format one status user identity with safe HTML escaping."""
    display_name = escape(str(record.get("display_name") or "Usuario sin nombre"))
    username = str(record.get("username", "") or "")
    if username:
        display_name += f" (@{escape(username.lstrip('@'))})"
    return display_name


def format_status_detail(snapshot, detail):
    """Format one structured administrator status detail view."""
    if detail == "members":
        lines = ["👥 <b>Members</b>", ""]
        for member in snapshot["members"]:
            status_text = "active" if member["active"] else "inactive"
            telegram_id = member["telegram_id"] or "unknown"
            lines.append(
                f"• <b>{escape(member['name'] or 'Unnamed member')}</b> "
                f"(<code>{escape(member['member_id'])}</code>)\n"
                f"  ID: <code>{escape(str(telegram_id))}</code> · {status_text}"
            )
        return "\n".join(lines) if len(lines) > 2 else "👥 <b>Members</b>\n\nNone configured."

    if detail == "coffee_hosts":
        lines = ["☕ <b>Coffee hosts</b>", ""]
        for host in snapshot["coffee_hosts"]:
            status_text = "active" if host["active"] else "inactive"
            telegram_id = host["telegram_id"] or "unknown"
            lines.append(
                f"• <b>{escape(host['name'] or 'Unnamed host')}</b> "
                f"(<code>{escape(host['host_id'])}</code>)\n"
                f"  ID: <code>{escape(str(telegram_id))}</code> · {status_text}"
            )
        return "\n".join(lines) if len(lines) > 2 else "☕ <b>Coffee hosts</b>\n\nNone configured."

    if detail == "groups":
        category_labels = {
            "events": "events",
            "payments": "payments",
            "coworking": "coworking",
        }
        lines = ["📢 <b>Broadcast groups</b>", ""]
        for group in snapshot["groups"]:
            username = str(group.get("username", "") or "")
            label = escape(group["display_name"])
            if username:
                label += f" (@{escape(username.lstrip('@'))})"
            categories = ", ".join(
                category_labels.get(category, category)
                for category in group["categories"]
            ) or "none"
            lines.append(
                f"• <b>{label}</b>\n"
                f"  ID: <code>{escape(str(group['group_id']))}</code> · {categories}"
            )
        return "\n".join(lines) if len(lines) > 2 else "📢 <b>Broadcast groups</b>\n\nNone configured."

    if detail == "subscriptions":
        lines = ["🔔 <b>User subscriptions</b>", ""]
        for user in snapshot["users"]:
            enabled = [
                category
                for category, is_enabled in user["notification_preferences"].items()
                if is_enabled
            ]
            categories = ", ".join(enabled) or "none"
            subscription = "subscribed" if user["subscribed"] else "not subscribed"
            member_status = "member" if user["active_member"] else "not an active member"
            host_status = "coffee host" if user["active_coffee_host"] else "not a coffee host"
            lines.append(
                f"• <b>{_status_user_label(user)}</b>\n"
                f"  ID: <code>{user['telegram_id']}</code> · {subscription}\n"
                f"  {member_status} · {host_status}\n"
                f"  Notifications: {escape(categories)}"
            )
        return "\n".join(lines) if len(lines) > 2 else "🔔 <b>User subscriptions</b>\n\nNone recorded."

    return "❌ Unknown status section."


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state, config, status_msg=None):
    """Admin-only command to show the bot's current status and configuration."""
    if update.effective_user.id != admin_id:
        return

    msg = format_status_overview(state, config)
    keyboard = status_overview_keyboard()
    if status_msg:
        await status_msg.edit_text(
            msg,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
    else:
        await update.message.reply_text(
            msg,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )


async def handle_status_detail(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state, config):
    """Display or restore a read-only status detail view for the primary administrator."""
    query = update.callback_query
    if query.from_user.id != admin_id:
        await query.answer("No tienes permisos para ver este estado.", show_alert=True)
        return

    callback_data = getattr(query, "data", "")
    if callback_data == "status_overview":
        text = format_status_overview(state, config)
        keyboard = status_overview_keyboard()
    elif callback_data.startswith("status_detail:"):
        detail = callback_data.removeprefix("status_detail:")
        if detail not in {"members", "coffee_hosts", "groups", "subscriptions"}:
            await query.answer("Sección de estado no disponible.", show_alert=True)
            return
        text = format_status_detail(build_admin_status_snapshot(state), detail)
        keyboard = status_detail_keyboard()
    else:
        await query.answer("Acción de estado no disponible.", show_alert=True)
        return

    await query.answer()
    await query.edit_message_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )

async def pending_promo(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state):
    """
    Admin-only command that shows the currently staged promo draft.
    """
    if update.effective_user.id != admin_id: return
    staged = state['pending_promos'].get(str(admin_id))
    if not staged:
        await update.message.reply_text("No pending promo staged right now.")
        return
    keyboard = [[InlineKeyboardButton("✅ Publicar en Grupos", callback_data="publish_draft"), InlineKeyboardButton("🗑 Eliminar", callback_data="clear_pending_promo")]]
    
    image = staged['image']
    if isinstance(image, BytesIO):
        image.seek(0)

    await update.message.reply_photo(
        photo=image, 
        caption=(
            f"Borrador: <b>{escape(staged.get('summary', 'Sin título'))}</b>\n\n"
            f"{escape(staged.get('text', ''))[:900]}\n\n"
            "¿Quieres publicar esto ahora?\n\n"
            "💡 <i>Responde para pedir cambios con AI.</i>"
        ), 
        reply_markup=InlineKeyboardMarkup(keyboard), 
        parse_mode=ParseMode.HTML
    )

# --- BROADCAST & PUBLISH ---

async def handle_publish(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state, config):
    """
    Handles the 'Publish' button, sending the staged draft to all targets.
    """
    query = update.callback_query
    if query.from_user.id != admin_id: return
    await query.answer()
    staged = state['pending_promos'].get(str(admin_id))
    if not staged:
        await query.edit_message_caption("❌ Error: No staged draft found.")
        return
    await query.edit_message_caption("🚀 Publishing to community... please wait.")
    
    image = staged['image']
    text = staged['text']

    groups_sent = 0
    subscribers_sent = 0

    # Groups
    for group_id in state['groups']:
        try:
            if isinstance(image, BytesIO): image.seek(0)
            await context.bot.send_photo(group_id, photo=image, caption=text, parse_mode=ParseMode.HTML)
            groups_sent += 1
        except Exception as e:
            logger.error(f"Failed to publish to group {group_id}: {e}")
    
    # Individual Subscribers
    event_subscribers = filter_users_by_category(
        state['subscribers'],
        state.get('notification_preferences'),
        "events",
    )
    for user_id in event_subscribers:
        try:
            if isinstance(image, BytesIO): image.seek(0)
            await context.bot.send_photo(user_id, photo=image, caption=text, parse_mode=ParseMode.HTML)
            subscribers_sent += 1
        except Exception as e:
            logger.error(f"Failed to publish to subscriber {user_id}: {e}")

    await query.edit_message_caption(
        f"✅ Sent to {groups_sent} groups and {subscribers_sent} subscribers."
    )
    del state['pending_promos'][str(admin_id)]
    save_pending_promos(config, state)

async def handle_clear_pending_promo(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state, config):
    """
    Handles the 'Delete' button for a staged promo.
    """
    query = update.callback_query
    await query.answer()
    if str(admin_id) in state['pending_promos']:
        summary = state['pending_promos'][str(admin_id)].get('summary', 'Sin título')
        del state['pending_promos'][str(admin_id)]
        save_pending_promos(config, state)
        await query.edit_message_caption(f"🗑 Borrador eliminado: {summary}")

# --- CALENDAR ACTIONS (DELETE & EDIT) ---

async def delete_event(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, config, status_msg=None):
    """
    Admin-only command to list events and choose one for deletion.
    """
    if update.effective_user.id != admin_id: return
    
    if status_msg:
        await status_msg.edit_text("🔍 Buscando eventos próximos para eliminar...")
    else:
        status_msg = await update.message.reply_text("🔍 Buscando eventos próximos para eliminar...")

    try:
        service = get_calendar_service_with_creds(config['SCOPES'], config['SERVICE_ACCOUNT_FILE'])
        events, _ = fetch_upcoming_events(service, config['CALENDAR_ID'], days=30)
        processed = set()
        unique = []
        for e in events:
            sid = e.get("recurringEventId", e["id"])
            if sid not in processed:
                unique.append(e); processed.add(sid)
        context.user_data['delete_list'] = unique
        keyboard = [[InlineKeyboardButton(f"🗑 {e.get('summary')}", callback_data=f"confirm_del_{i}")] for i, e in enumerate(unique[:10])]
        await status_msg.edit_text("¿Qué evento quieres ELIMINAR del Google Calendar?", reply_markup=InlineKeyboardMarkup(keyboard))
    except Exception as e:
        logger.error(f"Delete List Error: {e}")
        await status_msg.edit_text(f"❌ Error: {e}")

async def handle_delete_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, config):
    """
    Handles final confirmation of event deletion.
    """
    query = update.callback_query
    if query.from_user.id != admin_id: return
    await query.answer()
    idx = int(query.data.split('_')[-1])
    events = context.user_data.get('delete_list', [])
    if idx >= len(events): return
    event = events[idx]
    try:
        service = get_calendar_service_with_creds(config['SCOPES'], config['SERVICE_ACCOUNT_FILE'])
        service.events().delete(calendarId=config['CALENDAR_ID'], eventId=event['id']).execute()
        await query.edit_message_text(f"✅ Evento eliminado exitosamente: {event.get('summary')}")
        logger.info(f"Admin {admin_id} deleted event: {event.get('summary')}")
    except Exception as e: await query.edit_message_text(f"❌ Error: {e}")

async def edit_event_start(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, config, status_msg=None):
    """
    Initiates the interactive editing workflow for a calendar event.
    """
    if update.effective_user.id != admin_id: return
    
    if status_msg:
        await status_msg.edit_text("🔍 Selecciona un evento para editar sus detalles:")
    else:
        status_msg = await update.message.reply_text("🔍 Selecciona un evento para editar sus detalles:")

    try:
        service = get_calendar_service_with_creds(config['SCOPES'], config['SERVICE_ACCOUNT_FILE'])
        events, _ = fetch_upcoming_events(service, config['CALENDAR_ID'], days=30)
        processed = set()
        unique = []
        for e in events:
            sid = e.get("recurringEventId", e["id"])
            if sid not in processed:
                unique.append(e); processed.add(sid)
        context.user_data['edit_list'] = unique
        keyboard = [[InlineKeyboardButton(f"✏️ {e.get('summary')}", callback_data=f"select_edit_{i}")] for i, e in enumerate(unique[:10])]
        await status_msg.edit_text("Elige el evento que quieres cambiar:", reply_markup=InlineKeyboardMarkup(keyboard))
    except Exception as e: await status_msg.edit_text(f"❌ Error: {e}")

async def handle_edit_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id):
    """
    Captures the selected event for editing and prompts for instructions.
    """
    query = update.callback_query
    if query.from_user.id != admin_id: return
    await query.answer()
    idx = int(query.data.split('_')[-1])
    events = context.user_data.get('edit_list', [])
    if idx >= len(events): return
    context.user_data['editing_event'] = events[idx]
    await query.edit_message_text(f"Has seleccionado: <b>{events[idx].get('summary')}</b>\n\nResponde a este mensaje con los cambios que quieras hacer.\n<i>Ejemplo: 'Cambia la hora a las 7pm y la ubicación a Zoom.'</i>", parse_mode=ParseMode.HTML)

async def handle_edit_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, config):
    """
    Applies the AI-parsed changes to the Google Calendar event.
    """
    query = update.callback_query
    if query.from_user.id != admin_id: return
    await query.answer()
    if query.data == "cancel_edit":
        await query.edit_message_text("❌ Edición cancelada.")
        return
    data = context.user_data.get('pending_edit')
    event = context.user_data.get('editing_event')
    try:
        service = get_calendar_service_with_creds(config['SCOPES'], config['SERVICE_ACCOUNT_FILE'])
        service.events().update(calendarId=config['CALENDAR_ID'], eventId=event['id'], body=data).execute()
        await query.edit_message_text(f"✅ Evento actualizado: <b>{data['summary']}</b>", parse_mode=ParseMode.HTML)
        context.user_data.pop('editing_event', None)
        logger.info(f"Admin {admin_id} updated event: {data['summary']}")
    except Exception as e: await query.edit_message_text(f"❌ Error al actualizar: {e}")

# --- ADD LOGIC ---

async def add_event(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_id,
    ai_service,
    forced_text=None,
    status_msg=None,
    config=None,
):
    """
    Admin-only command to create a new calendar event using AI parsing.
    """
    if update.effective_user.id != admin_id: return
    if not forced_text and not context.args:
        await update.message.reply_text("Uso: /addevent [descripción del evento]\nEjemplo: /addevent Meetup este viernes a las 6pm en Starbucks")
        return
    desc = forced_text if forced_text else " ".join(context.args)
    
    if status_msg:
        await status_msg.edit_text("⏳ Procesando detalles y buscando dirección... Por favor espera.")
    else:
        status_msg = await update.message.reply_text("⏳ Procesando detalles y buscando dirección... Por favor espera.")
    
    current_date = datetime.now(get_community_timezone()).strftime("%Y-%m-%d")
    prompt = build_event_parser_prompt(current_date, config)
    res = await ai_service.generate_event_promo(desc, prompt)
    if not res: 
        await status_msg.edit_text("❌ Falló la generación del evento.")
        return
    try:
        data = json.loads(res)
        context.user_data['pending_event'] = data
        summary = (
            f"📅 <b>CONFIRMAR NUEVO EVENTO</b>\n\n"
            f"<b>Título:</b> {escape(data['summary'])}\n"
            f"<b>Inicio:</b> {escape(data['start']['dateTime'])}\n"
            f"<b>📍 Ubicación confirmada:</b> {escape(data.get('location', 'N/A'))}\n\n"
            f"¿Confirmar creación en Google Calendar?"
        )
        keyboard = [[InlineKeyboardButton("✅ Confirmar", callback_data="confirm_add"), InlineKeyboardButton("❌ Cancelar", callback_data="cancel_add")]]
        await status_msg.edit_text(summary, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(keyboard))
    except Exception as e:
        logger.error(f"Add Event Parse Error: {e}")
        await status_msg.edit_text("❌ Error al procesar los detalles del evento.")

async def handle_add_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, config):
    """
    Finalizes creation of a new calendar event.
    """
    query = update.callback_query
    if query.from_user.id != admin_id: return
    await query.answer()
    if query.data == "cancel_add":
        await query.edit_message_text("❌ Creación cancelada.")
        return
    data = context.user_data.get('pending_event')
    try:
        service = get_calendar_service_with_creds(config['SCOPES'], config['SERVICE_ACCOUNT_FILE'])
        create_calendar_event(service, config['CALENDAR_ID'], data)
        await query.edit_message_text(f"✅ Evento creado exitosamente: <b>{data['summary']}</b>", parse_mode=ParseMode.HTML)
        logger.info(f"Admin {admin_id} created event: {data['summary']}")
    except Exception as e: await query.edit_message_text(f"❌ Error al crear el evento: {e}")

# --- DRAFT & PROMO LOGIC ---

async def generate_promo_for_event(event, context, admin_id, ai_service, state, config, instructions=None):
    """
    Core logic to orchestrate AI text and image generation for a promo flyer.
    """
    event_summary = event.get('summary', 'Sin título')
    event_info = {"summary": event_summary, "description": event.get("description"), "start": event.get("start"), "location": event.get("location")}
    
    # Persistence tracking
    eid = event.get("id", "unk")
    start_raw = event.get("start", {}).get("dateTime", event.get("start", {}).get("date", "unk"))
    try:
        parsed_start = datetime.fromisoformat(start_raw)
        storage_start = parsed_start.strftime("%Y%m%dT%H%M%SZ")
    except (TypeError, ValueError):
        storage_start = start_raw[:10].replace("-", "")
    storage_key = f"{eid}_{storage_start}"
    
    notified = state['notified_promos']
    promo_state = notified.get(storage_key, {"notified_thresholds": [], "flyer_created": False})
    promo_state["flyer_created"] = True
    notified[storage_key] = promo_state
    save_json(config['PROMOTED_FILE'], notified)

    logger.info(f"{'Refining' if instructions else 'Generating'} AI promo for: {event_summary}")
    promoter_prompt = build_promoter_system_prompt(config)

    if instructions:
        await context.bot.send_message(admin_id, "🔄 Refinando promoción... Por favor espera. (Costo de créditos aplicado).")
        current = state['pending_promos'].get(str(admin_id), {})
        raw = await ai_service.refine_event_promo(
            json.dumps(event_info),
            json.dumps(current),
            instructions,
            promoter_prompt,
        )
    else:
        raw = await ai_service.generate_event_promo(
            json.dumps(event_info),
            promoter_prompt,
        )

    if not raw:
        await context.bot.send_message(admin_id, "❌ Falló la generación de OpenAI.")
        return
        
    try:
        data = json.loads(raw)
        txt = data.get("telegram_copy", "Error: No copy generated.")
        prmpt = data.get("image_prompt")
        
        if prmpt:
            save_prompt_history(config, event, prmpt)
            
        label = "DRAFT REFINED" if instructions else "DRAFT GENERATED"
        await context.bot.send_message(admin_id, f"<b>📝 {label}:</b>\n\n{txt}", parse_mode=ParseMode.HTML)
        
        if prmpt:
            await context.bot.send_message(admin_id, "🎨 Generando flyer... espera unos segundos (~20s).")
            img = await ai_service.generate_image(prmpt)
            if img:
                if isinstance(img, BytesIO): img.seek(0)
                keyboard = [[InlineKeyboardButton("✅ Publicar", callback_data="publish_draft"), InlineKeyboardButton("🗑 Eliminar", callback_data="clear_pending_promo")]]
                msg = await context.bot.send_photo(
                    admin_id, 
                    photo=img, 
                    caption=f"🎨 Flyer para: {event_summary}\n\n¿Publicamos este diseño?\n\n💡 <i>Responde a este mensaje para pedir cambios.</i>", 
                    reply_markup=InlineKeyboardMarkup(keyboard), 
                    parse_mode=ParseMode.HTML
                )
                # Store file_id for JSON safety and reuse
                stored_image = msg.photo[-1].file_id if msg.photo else img
                state['pending_promos'][str(admin_id)] = {
                    "text": txt, 
                    "image": stored_image, 
                    "summary": event_summary, 
                    "storage_key": storage_key,
                    "event_id": eid,
                    "event_start": start_raw,
                    "event_info": event
                }
                save_pending_promos(config, state)
                logger.info(f"AI Promo staged for {event_summary}")
    except Exception as e:
        logger.error(f"Promo Generation Error: {e}")
        await context.bot.send_message(admin_id, "❌ Error al procesar la respuesta de la IA.")

async def handle_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, ai_service, state, config):
    """
    Handles Admin replies to bot messages for draft refinement or event editing.
    """
    if update.effective_user.id != admin_id or not update.message.reply_to_message: return
    
    # 1. Handle draft refinement
    staged = state['pending_promos'].get(str(admin_id))
    if staged:
        if not staged.get("event_info"):
            await update.message.reply_text(
                "❌ This older draft cannot be edited because its event data is missing."
            )
            return
        await generate_promo_for_event(staged['event_info'], context, admin_id, ai_service, state, config, instructions=update.message.text)
        return

    # 2. Handle calendar event editing
    editing_event = context.user_data.get('editing_event')
    if editing_event:
        await update.message.reply_text("⏳ Procesando cambios al evento... Por favor espera.")
        prompt = f"You are editing an existing event. Details: {json.dumps(editing_event)}\n\nApply these changes: {update.message.text}\n\nOutput only the updated JSON."
        res = await ai_service.generate_event_promo(update.message.text, prompt)
        if res:
            try:
                updated_data = json.loads(res)
                context.user_data['pending_edit'] = updated_data
                summary = f"📅 <b>CONFIRMAR CAMBIOS</b>\n\n<b>Título:</b> {escape(updated_data['summary'])}\n<b>Inicio:</b> {escape(updated_data['start']['dateTime'])}\n\n¿Confirmar cambios?"
                keyboard = [[InlineKeyboardButton("✅ Confirmar", callback_data="confirm_edit"), InlineKeyboardButton("❌ Cancelar", callback_data="cancel_edit")]]
                await update.message.reply_text(summary, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(keyboard))
            except: await update.message.reply_text("❌ Error al procesar los cambios.")
        return

async def draft(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, config, status_msg=None):
    """
    Manual /draft command to pick an event and generate marketing content.
    """
    if update.effective_user.id != admin_id: return
    logger.info(f"Admin {admin_id} requested manual draft list.")
    
    if status_msg:
        await status_msg.edit_text("🔍 Buscando eventos próximos en el calendario...")
    else:
        status_msg = await update.message.reply_text("🔍 Buscando eventos próximos en el calendario...")

    try:
        service = get_calendar_service_with_creds(config['SCOPES'], config['SERVICE_ACCOUNT_FILE'])
        events, _ = fetch_upcoming_events(service, config['CALENDAR_ID'], days=30)
        processed = set()
        unique = []
        for e in events:
            sid = e.get("recurringEventId", e["id"])
            if sid not in processed:
                unique.append(e); processed.add(sid)
        keyboard = [[InlineKeyboardButton(f"{e.get('summary')}", callback_data=f"select_draft_{i}")] for i, e in enumerate(unique[:5])]
        context.user_data['draft_events'] = unique
        await status_msg.edit_text("¿Para qué evento quieres generar un borrador?", reply_markup=InlineKeyboardMarkup(keyboard))
    except Exception as e: await status_msg.edit_text(f"❌ Error: {e}")

async def handle_draft_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, ai_service, state, config):
    """
    Processes the selection from the manual draft list.
    """
    query = update.callback_query
    await query.answer()
    idx = int(query.data.split('_')[-1])
    events = context.user_data.get('draft_events', [])
    if idx < len(events):
        await query.edit_message_text(f"🚀 Generando promoción para: {events[idx].get('summary')}\nPor favor espera...")
        await generate_promo_for_event(events[idx], context, admin_id, ai_service, state, config)

async def handle_auto_draft(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, ai_service, state, config):
    """
    Processes the 'Crear Flyer' button from a proactive detection notice.
    """
    query = update.callback_query
    await query.answer()
    idx = int(query.data.split('_')[-1])
    events = context.bot_data.get('current_events', [])
    if idx < len(events):
        await query.edit_message_text(f"🚀 Generando promoción para: {events[idx].get('summary')}\nPor favor espera...")
        await generate_promo_for_event(events[idx], context, admin_id, ai_service, state, config)

async def handle_admin_chat(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, ai_service, state, config, forced_text=None, status_msg=None):
    """
    Handles natural language messages from the Admin (no slash required).
    Determines intent (Add/Edit/Delete/Draft) using AI.
    """
    text = forced_text or (update.message.text if update.message else None)
    
    if update.effective_user.id != admin_id or not text:
        return

    if context.user_data.get("manual_promo_schedule_id"):
        await handle_manual_promo_schedule_input(
            update,
            context,
            admin_id,
            state,
            config,
        )
        return

    if context.user_data.get("linked_promo_draft"):
        await handle_linked_promo_input(update, context, admin_id)
        return

    # Replies go to refinement logic (only for text messages, not forced voice text)
    if not forced_text and update.message and update.message.reply_to_message:
        await handle_admin_reply(update, context, admin_id, ai_service, state, config)
        return

    if not status_msg:
        status_msg = await update.message.reply_text("🤔 Entendiendo tu solicitud... Por favor espera.")
    else:
        await status_msg.edit_text("🤔 Entendiendo tu solicitud... Por favor espera.")
    
    res = await ai_service.generate_event_promo(
        text,
        build_intent_detector_prompt(config),
    )
    if not res:
        await status_msg.edit_text("❌ No pude entender tu solicitud. Intenta con un comando /helpadmin.")
        return

    try:
        intent_data = json.loads(res)
        intent = intent_data.get("intent", "UNKNOWN")
        logger.info(f"AI detected admin intent: {intent}")
        
        # TTS logic: If input was voice, read out the status
        if forced_text:
            voice_response = f"Entendido. Detecté que quieres {intent.lower().replace('_', ' ')}. Procesando..."
            audio = await ai_service.generate_speech(voice_response)
            if audio:
                await update.message.reply_voice(voice=audio)

        if intent == "ADD_EVENT":
            await add_event(
                update,
                context,
                admin_id,
                ai_service,
                forced_text=text,
                status_msg=status_msg,
                config=config,
            )
        elif intent == "DELETE_EVENT":
            await delete_event(update, context, admin_id, config, status_msg=status_msg)
        elif intent == "EDIT_EVENT":
            await edit_event_start(update, context, admin_id, config, status_msg=status_msg)
        elif intent == "DRAFT_PROMO":
            await draft(update, context, admin_id, config, status_msg=status_msg)
        elif intent == "STATUS":
            await status(update, context, admin_id, state, config, status_msg=status_msg)
        else:
            await status_msg.edit_text("❓ No estoy seguro de qué quieres hacer. ¿Quieres agregar, editar o borrar un evento?")
            
    except Exception as e:
        logger.error(f"Intent Error: {e}")
        await status_msg.edit_text("❌ Error al procesar tu mensaje de chat.")

async def handle_voice_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, ai_service, state, config):
    """
    Downloads and transcribes voice notes from the admin, then routes them to the chat handler.
    """
    if update.effective_user.id != admin_id or not update.message.voice:
        return

    # Inform the user we're listening
    await update.message.reply_chat_action("record_voice")
    
    # Status message to be edited later
    status_msg = await update.message.reply_text("🎤 Escuchando tu audio...")
    
    try:
        # Download the voice file
        voice_file = await update.message.voice.get_file()
        audio_buffer = BytesIO()
        await voice_file.download_to_memory(out=audio_buffer)
        audio_buffer.seek(0)
        audio_buffer.name = "voice.ogg" # Whisper needs an extension to infer format

        # Transcribe
        text = await ai_service.transcribe_voice(audio_buffer)
        
        if not text or len(text.strip()) < 2:
            await status_msg.edit_text("❌ No pude entender el audio. ¿Podrías repetirlo o escribirlo?")
            return

        # Update status and process
        await status_msg.edit_text(f"📝 <i>Transripción:</i> \"{text}\"", parse_mode=ParseMode.HTML)
        
        # Process via handle_admin_chat using the forced_text parameter
        await handle_admin_chat(update, context, admin_id, ai_service, state, config, forced_text=text, status_msg=status_msg)

    except Exception as e:
        logger.error(f"Voice Processing Error: {e}")
        await status_msg.edit_text("❌ Hubo un problema al procesar tu mensaje de voz.")

# --- SHARED UTILS ---

async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, subscribers):
    """
    Sends a manual message to all subscribers.
    """
    if update.effective_user.id != admin_id: 
        logger.warning(f"Unauthorized broadcast attempt by user {update.effective_user.id}")
        return
    if not context.args: 
        await update.message.reply_text("Uso: /broadcast [mensaje]")
        return
    msg = " ".join(context.args)
    count = 0
    for uid in subscribers:
        try: 
            await context.bot.send_message(uid, msg)
            count += 1
        except: pass
    await update.message.reply_text(f"¡Difundido a {count} usuarios!")
    logger.info(f"Admin {admin_id} sent broadcast to {count} users.")


def _resolve_sendtest_recipient(target, state):
    """Resolve a stable member ID or a known subscriber ID to one user."""
    members = state.get("members", {})
    if not isinstance(members, dict):
        members = {}

    member = members.get(target)
    if isinstance(member, dict):
        try:
            telegram_id = int(member.get("telegram_id"))
        except (TypeError, ValueError):
            return "Ese miembro no tiene un ID de Telegram válido.", None
        if telegram_id <= 0:
            return "Ese miembro no tiene un ID de Telegram válido.", None
        return None, {
            "telegram_id": telegram_id,
            "label": str(member.get("name") or target),
            "member_id": target,
        }

    try:
        telegram_id = int(target)
    except (TypeError, ValueError):
        return "Indica un ID de miembro o Telegram registrado.", None
    if telegram_id <= 0:
        return "Solo se permiten usuarios individuales, no grupos.", None

    matching_members = []
    for member_id, candidate in members.items():
        if not isinstance(candidate, dict):
            continue
        try:
            candidate_id = int(candidate.get("telegram_id"))
        except (TypeError, ValueError):
            continue
        if candidate_id == telegram_id:
            matching_members.append((str(member_id), candidate))
    if len(matching_members) > 1:
        return "Ese ID de Telegram aparece en varios registros; usa el ID del miembro.", None

    subscriber_ids = set()
    subscribers = state.get("subscribers", set())
    if not isinstance(subscribers, (set, list, tuple)):
        subscribers = ()
    for subscriber_id in subscribers:
        try:
            normalized_id = int(subscriber_id)
        except (TypeError, ValueError):
            continue
        if normalized_id > 0:
            subscriber_ids.add(normalized_id)

    if matching_members:
        member_id, candidate = matching_members[0]
        label = str(candidate.get("name") or member_id)
        return None, {
            "telegram_id": telegram_id,
            "label": label,
            "member_id": member_id,
        }
    if telegram_id not in subscriber_ids:
        return "Ese usuario no está registrado como miembro ni suscriptor.", None

    metadata = state.get("telegram_metadata", {})
    users = metadata.get("users", {}) if isinstance(metadata, dict) else {}
    record = users.get(str(telegram_id), {}) if isinstance(users, dict) else {}
    label = record.get("display_name") if isinstance(record, dict) else None
    return None, {
        "telegram_id": telegram_id,
        "label": str(label or f"Usuario {telegram_id}"),
        "member_id": None,
    }


async def send_test_message(update, context, admin_id, state):
    """Preview one private test message for an explicitly selected user."""
    if update.effective_user.id != admin_id:
        return
    if not is_private_chat(update):
        await update.message.reply_text(
            "Por seguridad, usa /sendtest en un chat privado con el bot."
        )
        return

    raw_arguments = update.message.text.partition(" ")[2].strip()
    target, separator, message = raw_arguments.partition("|")
    target = target.strip()
    message = message.strip()
    if not separator or not target or not message:
        await update.message.reply_text(
            "Uso: /sendtest ID-de-miembro-o-Telegram | mensaje de prueba"
        )
        return
    if len(message) > SENDTEST_MAX_MESSAGE_LENGTH:
        await update.message.reply_text(
            f"El mensaje no puede superar {SENDTEST_MAX_MESSAGE_LENGTH} caracteres."
        )
        return

    error, recipient = _resolve_sendtest_recipient(target, state)
    if error:
        await update.message.reply_text(error)
        return

    token = uuid.uuid4().hex[:12]
    context.user_data[SENDTEST_PENDING_KEY] = {
        "token": token,
        "recipient": recipient,
        "message": message,
        "created_at": datetime.now(timezone.utc).timestamp(),
    }
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Enviar", callback_data=f"sendtest_confirm:{token}"
            ),
            InlineKeyboardButton(
                "Cancelar", callback_data=f"sendtest_cancel:{token}"
            ),
        ]
    ])
    await update.message.reply_text(
        "Confirma el envío de este mensaje de prueba.\n\n"
        f"Destinatario: {recipient['label']}\n"
        f"ID de Telegram: {recipient['telegram_id']}\n\n"
        f"Mensaje:\n{message}",
        reply_markup=keyboard,
    )


async def handle_send_test_message_confirmation(update, context, admin_id):
    """Send or cancel a pending one-recipient test message confirmation."""
    query = update.callback_query
    if query.from_user.id != admin_id:
        await query.answer("No tienes permisos para esta acción.", show_alert=True)
        return
    if not is_private_chat(update):
        await query.answer(
            "Esta acción solo se permite en un chat privado.",
            show_alert=True,
        )
        return

    action, separator, token = str(query.data).partition(":")
    if not separator or action not in {"sendtest_confirm", "sendtest_cancel"}:
        await query.answer("La confirmación no es válida.", show_alert=True)
        return

    pending = context.user_data.get(SENDTEST_PENDING_KEY)
    if not isinstance(pending, dict) or pending.get("token") != token:
        await query.answer(
            "La confirmación expiró. Inicia el comando nuevamente.",
            show_alert=True,
        )
        return

    age_seconds = datetime.now(timezone.utc).timestamp() - pending.get("created_at", 0)
    if age_seconds > SENDTEST_CONFIRMATION_TTL_SECONDS:
        context.user_data.pop(SENDTEST_PENDING_KEY, None)
        await query.answer("La confirmación expiró.", show_alert=True)
        await query.edit_message_text("La confirmación expiró. No se envió el mensaje.")
        return

    context.user_data.pop(SENDTEST_PENDING_KEY, None)
    if action == "sendtest_cancel":
        await query.answer("Envío cancelado.")
        await query.edit_message_text("Envío cancelado. No se mandó ningún mensaje.")
        return

    recipient = pending["recipient"]
    await query.answer("Enviando mensaje…")
    try:
        await context.bot.send_message(
            chat_id=recipient["telegram_id"],
            text=pending["message"],
        )
    except Exception:
        logger.exception(
            "Admin test-message delivery failed for Telegram user %s.",
            recipient["telegram_id"],
        )
        await query.edit_message_text(
            "No se pudo entregar el mensaje por Telegram a "
            f"{recipient['label']} (ID {recipient['telegram_id']})."
        )
        return

    logger.info(
        "Admin test message accepted by Telegram for user %s.",
        recipient["telegram_id"],
    )
    await query.edit_message_text(
        "Telegram aceptó el mensaje para "
        f"{recipient['label']} (ID {recipient['telegram_id']})."
    )

async def add_group(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state, config):
    """
    Adds current group to broadcast targets.
    """
    if update.effective_user.id != admin_id: return
    chat = update.effective_chat
    if chat.type in ["group", "supergroup"]:
        state['groups'].add(chat.id)
        save_json(config['GROUPS_FILE'], list(state['groups']))
        categories = state.get("group_notification_categories")
        if isinstance(categories, dict):
            categories, _ = add_group_to_category(categories, "events", chat.id)
            categories, _ = add_group_to_category(categories, "coworking", chat.id)
            state["group_notification_categories"] = categories
            save_group_notification_categories(
                config["GROUP_NOTIFICATION_CATEGORIES_FILE"],
                categories,
            )
        metadata = state.setdefault(
            "telegram_metadata",
            {"users": {}, "groups": {}},
        )
        record_group_metadata(metadata, chat)
        if config.get("TELEGRAM_METADATA_FILE"):
            save_telegram_metadata(config["TELEGRAM_METADATA_FILE"], metadata)
        await update.message.reply_text(f"✅ Grupo '{chat.title}' añadido a la lista de difusión.")
        logger.info(f"Group added: {chat.title} ({chat.id})")

async def list_groups(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state):
    """List registered groups with readable metadata and canonical IDs."""
    if update.effective_user.id != admin_id:
        return
    groups = state.get("groups", set())
    if not groups:
        await update.message.reply_text("No hay grupos configurados.")
        return

    metadata = state.get("telegram_metadata", {})
    group_metadata = metadata.get("groups", {}) if isinstance(metadata, dict) else {}
    if not isinstance(group_metadata, dict):
        group_metadata = {}
    lines = []
    for group_id in sorted(groups, key=str):
        record = group_metadata.get(str(group_id), {})
        if not isinstance(record, dict):
            record = {}
        display_name = record.get("display_name", "Grupo sin nombre")
        username = record.get("username", "")
        line = f"• <b>{escape(str(display_name))}</b>"
        if username:
            line += f" (@{escape(str(username))})"
        line += f"\n  ID: <code>{escape(str(group_id))}</code>"
        lines.append(line)

    msg = "📢 <b>Grupos de difusión:</b>\n\n" + "\n".join(lines)
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


GROUP_NOTIFICATION_CATEGORY_ALIASES = {
    "events": "events",
    "eventos": "events",
    "payments": "payments",
    "pagos": "payments",
    "coworking": "coworking",
}

GROUP_NOTIFICATION_CATEGORY_LABELS = {
    "events": "📅 Eventos",
    "payments": "💳 Pagos",
    "coworking": "🏠 Coworking",
}


def _group_notification_category(value):
    """Normalize an administrator category argument, including Spanish aliases."""
    return GROUP_NOTIFICATION_CATEGORY_ALIASES.get(str(value).strip().lower())


def _format_group_notification_target(group_id, metadata):
    """Format one group category target using stored Telegram metadata when available."""
    group_metadata = metadata.get("groups", {}) if isinstance(metadata, dict) else {}
    record = group_metadata.get(str(group_id), {}) if isinstance(group_metadata, dict) else {}
    if not isinstance(record, dict):
        record = {}
    display_name = record.get("display_name", "Grupo sin nombre")
    username = record.get("username", "")
    label = f"<b>{escape(str(display_name))}</b>"
    if username:
        label += f" (@{escape(str(username))})"
    return f"• {label}\n  ID: <code>{escape(str(group_id))}</code>"


def _format_group_notification_categories(categories, metadata):
    """Build an administrator-facing summary of group notification assignments."""
    lines = ["📢 <b>Categorías de notificaciones por grupo</b>", ""]
    for category in GROUP_NOTIFICATION_CATEGORIES:
        lines.append(f"<b>{GROUP_NOTIFICATION_CATEGORY_LABELS[category]}</b>")
        group_ids = categories.get(category, []) if isinstance(categories, dict) else []
        if group_ids:
            lines.extend(_format_group_notification_target(group_id, metadata) for group_id in group_ids)
        else:
            lines.append("• Ningún grupo")
        lines.append("")
    return "\n".join(lines).rstrip()


async def group_notifications(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state, config):
    """List or modify notification categories assigned to Telegram groups."""
    if update.effective_user.id != admin_id:
        return

    args = list(getattr(context, "args", []) or [])
    categories = state.setdefault("group_notification_categories", {})
    if not args or args[0].lower() in {"list", "lista"}:
        await update.message.reply_text(
            _format_group_notification_categories(
                categories,
                state.get("telegram_metadata", {}),
            ),
            parse_mode=ParseMode.HTML,
        )
        return

    if len(args) != 3 or args[0].lower() not in {"add", "remove", "agregar", "quitar"}:
        await update.message.reply_text(
            "Uso: /groupnotifications [add|remove] [events|payments|coworking] [ID del grupo]\n"
            "Ejemplo: /groupnotifications add payments -100123456789"
        )
        return

    action = args[0].lower()
    category = _group_notification_category(args[1])
    try:
        group_id = int(args[2])
    except ValueError:
        group_id = 0

    if category is None or not group_id:
        await update.message.reply_text(
            "Categoría o ID inválido. Usa events, payments o coworking y un ID numérico."
        )
        return

    if action in {"add", "agregar"}:
        updated_categories, changed = add_group_to_category(
            categories,
            category,
            group_id,
        )
    else:
        updated_categories, changed = remove_group_from_category(
            categories,
            category,
            group_id,
        )

    state["group_notification_categories"] = updated_categories
    save_group_notification_categories(
        config["GROUP_NOTIFICATION_CATEGORIES_FILE"],
        updated_categories,
    )
    if not changed:
        await update.message.reply_text("No hubo cambios: esa asignación ya estaba así.")
        return

    verb = "agregado a" if action in {"add", "agregar"} else "quitado de"
    await update.message.reply_text(
        f"✅ Grupo <code>{group_id}</code> {verb} {GROUP_NOTIFICATION_CATEGORY_LABELS[category]}.",
        parse_mode=ParseMode.HTML,
    )


async def list_users(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state):
    """List known Telegram users with subscription status and canonical IDs."""
    if update.effective_user.id != admin_id:
        return

    metadata = state.get("telegram_metadata", {})
    user_metadata = metadata.get("users", {}) if isinstance(metadata, dict) else {}
    if not isinstance(user_metadata, dict):
        user_metadata = {}
    user_ids = set(user_metadata)
    user_ids.update(str(user_id) for user_id in state.get("subscribers", set()))
    if not user_ids:
        await update.message.reply_text("No hay usuarios registrados.")
        return

    subscribed_ids = {str(user_id) for user_id in state.get("subscribers", set())}
    lines = []
    for user_id in sorted(user_ids, key=str):
        record = user_metadata.get(user_id, {})
        if not isinstance(record, dict):
            record = {}
        display_name = record.get("display_name", "Usuario sin nombre")
        username = record.get("username", "")
        status = "suscrito" if user_id in subscribed_ids else "no suscrito"
        line = f"• <b>{escape(str(display_name))}</b>"
        if username:
            line += f" (@{escape(str(username))})"
        line += (
            f"\n  ID: <code>{escape(str(user_id))}</code>"
            f" · {status}"
        )
        lines.append(line)

    msg = "👤 <b>Usuarios conocidos:</b>\n\n" + "\n".join(lines)
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def remove_group(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_id, state, config):
    """
    Removes current group from targets.
    """
    if update.effective_user.id != admin_id: return
    cid = update.effective_chat.id
    if cid in state['groups']:
        state['groups'].discard(cid)
        save_json(config['GROUPS_FILE'], list(state['groups']))
        categories = state.get("group_notification_categories")
        if isinstance(categories, dict):
            for category in ("events", "coworking"):
                categories, _ = remove_group_from_category(
                    categories,
                    category,
                    cid,
                )
            state["group_notification_categories"] = categories
            save_group_notification_categories(
                config["GROUP_NOTIFICATION_CATEGORIES_FILE"],
                categories,
            )
        await update.message.reply_text("✅ Grupo removido de la lista de difusión.")
        logger.info(f"Group removed: {cid}")
    else:
        await update.message.reply_text("❌ Este grupo no está en la lista.")
