"""Bill one closed month from the wallbox meter's hourly Recorder history.

Input is the audited billing baseline, the configured rate and Recorder states
in kWh. Output is a service response and, on explicit request, a PDF by email.
A delivery reservation must reach disk before SMTP; it is retained if delivery
cannot be confirmed. Enable DEBUG for custom_components.wallbox_billing.monthly
for the queried sensor and time window. SMTP operands and replies stay out of logs.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo
from email.utils import parseaddr
from functools import partial
from html import escape
import logging
import math

import voluptuous as vol

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    valid_entity_id,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .const import (
    CONF_ENERGY_SENSOR,
    CONF_INCLUDE_DAILY_STATS,
    CONF_INITIAL_DATE,
    CONF_INITIAL_READING,
    CONF_METER_NUMBER,
    CONF_OWNER_NAME,
    CONF_PRICE_PER_KWH,
    CONF_RECIPIENT_EMAIL,
    CONF_SMTP_FROM_EMAIL,
    CONF_SMTP_HOST,
    CONF_SMTP_PASSWORD,
    CONF_SMTP_PORT,
    CONF_SMTP_USERNAME,
    CONF_SMTP_USE_SSL,
    CONF_SMTP_USE_TLS,
    DEFAULT_INCLUDE_DAILY_STATS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_READING_SOURCE = "Elektronische Zählerhistorie (Home Assistant Recorder)"
SERVICE_SEND_MONTHLY_INVOICE = "send_monthly_invoice"
_PENDING_DELIVERY = "monthly_delivery_pending"
_MONTHLY_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): str,
        vol.Optional("invoice_month"): vol.All(str, vol.Match(r"[0-9]{4}-[0-9]{2}\Z")),
        vol.Optional("preview", default=True): bool,
        vol.Optional("allow_send", default=False): bool,
    }
)


# Register one service for all loaded entries so an unrelated reload cannot jump
# the billing cursor to a different wallbox.
def async_register_monthly_service(hass: HomeAssistant) -> None:
    """Install the monthly action once and expose its optional preview response."""
    if hass.services.has_service(DOMAIN, SERVICE_SEND_MONTHLY_INVOICE):
        return

    async def handle(call: ServiceCall) -> ServiceResponse:
        entries = hass.data.get(DOMAIN, {})
        entry_id = call.data.get("entry_id")
        if entry_id is None and len(entries) == 1:
            entry_id = next(iter(entries))
        if entry_id not in entries:
            raise ServiceValidationError(
                "Geladenen Wallbox-Eintrag über entry_id auswählen."
            )
        data = entries[entry_id]
        async with data["lock"]:
            return await _async_monthly_invoice(hass, entry_id, data, call)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SEND_MONTHLY_INVOICE,
        handle,
        schema=_MONTHLY_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )


def require_resolved_monthly_delivery(stored: dict) -> None:
    """Prevent a different billing operation from bypassing an uncertain send."""
    if _PENDING_DELIVERY in stored:
        raise ServiceValidationError(
            "Die Zustellung einer Monatsabrechnung muss geklärt werden. "
            "SMTP-Protokoll und gespeicherten Versandvorgang prüfen."
        )


def _nonnegative_value(raw, label: str) -> float:
    """Reject non-numeric and non-finite readings before using them in arithmetic."""
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise ServiceValidationError(
            f"{label} fehlt oder ist ungültig. Abrechnung prüfen."
        )
    return value


# Keep the latest corrected opening reading for its original billing start. If
# the software counter was recalibrated later that day, validate its history
# from the first full hour after the logged correction.
def _billing_window(
    cfg: dict, stored: dict, month: str | None, tz: tzinfo
) -> tuple[float, datetime, datetime, datetime]:
    opening_raw = stored.get("last_reading", cfg.get(CONF_INITIAL_READING))
    opening = _nonnegative_value(opening_raw, "Abrechnungsstartwert")
    date_raw = stored.get("last_date", cfg.get(CONF_INITIAL_DATE))
    timestamp_raw = stored.get("last_datetime")
    try:
        opening_date = date.fromisoformat(date_raw)
        start = (
            datetime.fromisoformat(timestamp_raw)
            if timestamp_raw
            else datetime.combine(opening_date, time())
        )
    except (TypeError, ValueError):
        raise ServiceValidationError(
            "Abrechnungsstart fehlt oder ist ungültig. Startdatum prüfen."
        ) from None
    if start.tzinfo is None:
        start = start.replace(tzinfo=tz)
    start = start.astimezone(tz)
    if start.date() != opening_date:
        raise ServiceValidationError(
            "Abrechnungsdatum und Zeitstempel stimmen nicht überein."
        )

    pending = opening_date.replace(day=1)
    try:
        requested = date.fromisoformat(f"{month}-01") if month else pending
    except ValueError:
        raise ServiceValidationError(
            "invoice_month muss ein Kalendermonat im Format YYYY-MM sein."
        ) from None
    if requested >= dt_util.now(tz).date().replace(day=1):
        raise ServiceValidationError("Der gewählte Monat ist noch nicht abgeschlossen.")
    if requested < pending:
        raise ServiceValidationError("Der gewählte Monat ist bereits abgerechnet.")
    if requested > pending:
        raise ServiceValidationError(
            f"Zuerst den ältesten offenen Monat {pending:%Y-%m} abrechnen."
        )
    next_month = (pending.replace(day=28) + 4 * _DAY).replace(day=1)
    end = datetime.combine(next_month, time(), tz)

    verify_from = start.astimezone(timezone.utc)
    for correction in reversed(stored.get("corrections", [])):
        if (
            correction["billing_datetime"] == timestamp_raw
            and correction["corrected_reading"] == opening
        ):
            try:
                corrected_at = datetime.fromisoformat(correction["at"])
                if corrected_at.tzinfo is None:
                    raise ValueError
            except (TypeError, ValueError):
                raise ServiceValidationError(
                    "Zeitstempel der Abrechnungskorrektur prüfen."
                ) from None
            verify_from = max(verify_from, corrected_at.astimezone(timezone.utc))
            break
    return opening, start, end, verify_from


# Recorder start timestamps label the beginning of each UTC bucket; its state is
# the last recorded meter state within that completed bucket. For Nov 1 00:00
# CET, read the bucket Oct 31 22:00 UTC, which ends at 23:00 UTC.
async def _async_hourly_readings(hass, sensor_id, start, end, opening):
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import (
        get_metadata,
        statistics_during_period,
    )

    if (
        not isinstance(sensor_id, str)
        or not valid_entity_id(sensor_id)
        or not sensor_id.startswith("sensor.")
    ):
        raise ServiceValidationError("Konfigurierten Wallbox-Energiesensor prüfen.")
    end_utc = end.astimezone(timezone.utc)
    if end_utc != end_utc.replace(minute=0, second=0, microsecond=0):
        raise ServiceValidationError(
            "Recorder-Stunden decken die lokale Monatsgrenze nicht exakt ab."
        )
    first_hour = start.replace(minute=0, second=0, microsecond=0)
    if first_hour < start:
        first_hour += _HOUR
    if first_hour >= end_utc:
        raise ServiceValidationError(
            "Nach dem Abrechnungsstart oder der Korrektur fehlt eine volle Recorder-Stunde."
        )

    _LOGGER.debug(
        "Zählerhistorie %s von %s bis %s (UTC)", sensor_id, first_hour, end_utc
    )
    try:
        recorder = get_instance(hass)
        # Recorder rejects combining statistic_ids with statistic_type. Fetch the
        # selected sensor first, then verify that it has cumulative readings.
        metadata = await recorder.async_add_executor_job(
            partial(get_metadata, hass, statistic_ids={sensor_id}),
        )
        meter_metadata = metadata.get(sensor_id, (None, {}))[1]
        unit = meter_metadata.get("unit_of_measurement")
        if not meter_metadata.get("has_sum") or unit not in EnergyConverter.VALID_UNITS:
            raise ServiceValidationError(
                "Recorder hat keine Energiestatistik für den konfigurierten Wallbox-Sensor."
            )
        stats = await recorder.async_add_executor_job(
            statistics_during_period,
            hass,
            first_hour,
            end_utc,
            {sensor_id},
            "hour",
            {"energy": "kWh"},
            {"state"},
        )
    except ServiceValidationError:
        raise
    except Exception as exc:
        _LOGGER.error(
            "Recorder-Abfrage für %s fehlgeschlagen (%s)", sensor_id, type(exc).__name__
        )
        raise ServiceValidationError(
            "Recorder-Abfrage fehlgeschlagen. Home-Assistant-Protokoll prüfen."
        ) from None

    # The query excludes the next month. Keep all hours in UTC to distinguish the
    # repeated clock hour when the timezone switches back from daylight saving.
    by_hour = {}
    for row in stats.get(sensor_id, []):
        timestamp = row["start"]
        if isinstance(timestamp, datetime):
            timestamp = timestamp.timestamp()
        by_hour[timestamp] = row.get("state")
    readings = {}
    previous = None
    hour = first_hour
    while hour < end_utc:
        if hour.timestamp() not in by_hour:
            raise ServiceValidationError(
                f"Recorder-Stunde fehlt ({hour.isoformat()}). Statistik prüfen."
            )
        value = _nonnegative_value(by_hour[hour.timestamp()], "Recorder-Zählerstand")
        # Allow meter rounding at the opening balance (whole Wh), while checking
        # every successive historical reading for actual counter resets.
        minimum = opening - 0.001 if previous is None else previous
        if value < minimum:
            raise ServiceValidationError(
                f"Recorder-Zählerstand ist zurückgegangen ({hour.isoformat()}). Sensor prüfen."
            )
        readings[hour + _HOUR] = value
        previous = value
        hour += _HOUR
    if readings[end_utc] < opening:
        raise ServiceValidationError(
            "Monatsendstand liegt unter dem gespeicherten Startwert."
        )
    return readings, first_hour


def _daily_consumption(readings, start, end, opening):
    """Split the same month reading at local midnights for the optional PDF page."""
    day = start.date()
    previous = opening
    rows = []
    while day < end.date():
        boundary = datetime.combine(day + _DAY, time(), start.tzinfo)
        current = readings.get(boundary.astimezone(timezone.utc))
        consumed = (
            None
            if current is None or previous is None or current < previous
            else current - previous
        )
        rows.append((day, consumed))
        previous = current
        day += _DAY
    return rows


def _smtp_details(cfg, split_recipients):
    """Validate configured destinations before assembling a real invoice."""
    try:
        recipients = split_recipients(cfg[CONF_RECIPIENT_EMAIL])
        smtp = {
            "host": cfg[CONF_SMTP_HOST],
            "port": int(cfg[CONF_SMTP_PORT]),
            "username": cfg.get(CONF_SMTP_USERNAME, ""),
            "password": cfg.get(CONF_SMTP_PASSWORD, ""),
            "from_email": cfg[CONF_SMTP_FROM_EMAIL],
            "use_tls": cfg.get(CONF_SMTP_USE_TLS, True),
            "use_ssl": cfg.get(CONF_SMTP_USE_SSL, False),
        }
        if not recipients or not all(
            "@" in address
            and parseaddr(address)[1] == address
            and not any(ch.isspace() for ch in address)
            for address in [*recipients, smtp["from_email"]]
        ):
            raise ValueError
        if (
            not smtp["host"]
            or any(ch.isspace() for ch in smtp["host"])
            or not 1 <= smtp["port"] <= 65535
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ServiceValidationError(
            "SMTP-Konfiguration ungültig. Server, Port und E-Mail-Adressen prüfen."
        ) from None
    return smtp, recipients


async def _async_save_verified(hass, data, updated, month, error_message):
    """Verify Store's write because its internal disk errors are logged and swallowed."""
    if hass.is_stopping:
        raise ServiceValidationError(error_message)
    try:
        await data["store"].async_save(updated)
        if hass.is_stopping or await data["store"].async_load() != updated:
            raise OSError("Wallbox-Abrechnungsstand nicht bestätigt")
    except Exception as exc:
        _LOGGER.error(
            "Speicherprüfung für Monatsabrechnung %s fehlgeschlagen (%s)",
            month,
            type(exc).__name__,
        )
        raise ServiceValidationError(error_message) from None
    data["stored"] = updated


# Keep preview, delivery and commit distinct. The same lock is also held by the
# manual and correction services. A restart during SMTP leaves the reservation
# on disk, so the next service call cannot silently send the invoice again.
async def _async_monthly_invoice(hass, entry_id, data, call):
    from . import _send_email_sync, _split_recipients
    from .pdf_generator import generate_invoice_pdf

    cfg = data["config"]
    stored = data["stored"]
    require_resolved_monthly_delivery(stored)
    preview = call.data["preview"]
    if not preview and not call.data["allow_send"]:
        raise ServiceValidationError(
            "Für den E-Mail-Versand ausdrücklich allow_send: true setzen."
        )
    tz = dt_util.get_time_zone(hass.config.time_zone)
    if tz is None:
        raise ServiceValidationError("Home-Assistant-Zeitzone prüfen.")
    opening, start, end, verify_from = _billing_window(
        cfg, stored, call.data.get("invoice_month"), tz
    )
    month = start.strftime("%Y-%m")
    price = _nonnegative_value(cfg.get(CONF_PRICE_PER_KWH), "Preis pro kWh")
    readings, first_hour = await _async_hourly_readings(
        hass, cfg.get(CONF_ENERGY_SENSOR), verify_from, end, opening
    )
    closing = readings[end.astimezone(timezone.utc)]
    consumption = closing - opening
    total = _nonnegative_value(consumption * price, "Rechnungsbetrag")
    report = {
        "invoice_month": month,
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "opening_reading_kwh": opening,
        "closing_reading_kwh": closing,
        "consumption_kwh": consumption,
        "price_eur_per_kwh": price,
        "total_eur": round(total, 2),
        "opening_source": "stored_baseline"
        if "last_reading" in stored
        else "configured_baseline",
        "closing_source": "recorder_hourly_state",
        "recorder_verified_from": first_hour.isoformat(),
    }
    if verify_from > start:
        report["opening_correction_at"] = verify_from.isoformat()
    if preview:
        return {**report, "status": "preview"}

    smtp, recipients = _smtp_details(cfg, _split_recipients)
    owner = cfg.get(CONF_OWNER_NAME)
    meter = cfg.get(CONF_METER_NUMBER)
    if (
        not isinstance(owner, str)
        or not owner.strip()
        or not isinstance(meter, str)
        or not meter.strip()
    ):
        raise ServiceValidationError(
            "Name und Zählernummer in der Wallbox-Konfiguration prüfen."
        )
    last_day = end.date() - _DAY
    daily = None
    if cfg.get(CONF_INCLUDE_DAILY_STATS, DEFAULT_INCLUDE_DAILY_STATS):
        daily = _daily_consumption(readings, start, end, opening)
    try:
        pdf = await hass.async_add_executor_job(
            partial(
                generate_invoice_pdf,
                owner,
                meter,
                recipients[0],
                start.date(),
                last_day,
                opening,
                closing,
                price,
                start,
                daily,
                end_datetime=end,
                reading_source=_READING_SOURCE,
            )
        )
    except Exception as exc:
        _LOGGER.error(
            "Monats-PDF für %s fehlgeschlagen (%s)", month, type(exc).__name__
        )
        raise ServiceValidationError(
            "Monats-PDF konnte nicht erstellt werden. Home-Assistant-Protokoll prüfen."
        ) from None

    reserved = {
        **stored,
        _PENDING_DELIVERY: {**report, "attempted_at": dt_util.utcnow().isoformat()},
    }
    await _async_save_verified(
        hass,
        data,
        reserved,
        month,
        "Versandreservierung konnte nicht gespeichert werden. Home-Assistant-Speicher prüfen.",
    )
    subject = f"Wallbox Ladekosten {month} – {total:.2f} €"
    body = (
        "<p>Guten Tag,</p><p>im Anhang finden Sie die Erstattungsanforderung für "
        "die Ladekosten des Dienstfahrzeuges an der privaten Wallbox.</p>"
        f"<p>Zeitraum: {start:%d.%m.%Y} bis {last_day:%d.%m.%Y}<br>"
        f"Verbrauch: {consumption:.3f} kWh<br>Gesamtbetrag: {total:.2f} €</p>"
        f"<p>Grundlage der Monatsabrechnung: {_READING_SOURCE}.</p>"
        f"<p>Mit freundlichen Grüßen,<br>{escape(owner)}</p>"
    )
    try:
        refused = await hass.async_add_executor_job(
            _send_email_sync,
            smtp,
            recipients,
            subject,
            body,
            pdf,
            f"Wallbox_Abrechnung_{month}.pdf",
        )
        if refused:
            raise RuntimeError("SMTP hat Empfänger abgelehnt")
    except Exception as exc:
        _LOGGER.error(
            "Monatsabrechnung %s: SMTP-Zustellung ungeklärt (%s)",
            month,
            type(exc).__name__,
        )
        raise ServiceValidationError(
            "SMTP hat die Zustellung nicht für alle Empfänger bestätigt. SMTP-Protokoll vor erneutem Versand prüfen."
        ) from None

    updated = {
        **stored,
        "last_reading": closing,
        "last_date": end.date().isoformat(),
        "last_datetime": end.isoformat(),
        "monthly_invoices": [
            *stored.get("monthly_invoices", []),
            {**report, "sent_at": dt_util.utcnow().isoformat()},
        ],
    }
    await _async_save_verified(
        hass,
        data,
        updated,
        month,
        "SMTP hat die Mail angenommen. Neuer Abrechnungsstand konnte nicht gespeichert werden. Versand prüfen.",
    )
    hass.bus.async_fire(
        f"{DOMAIN}_invoice_sent", {"entry_id": entry_id, "invoice_month": month}
    )
    _LOGGER.info("Wallbox-Monatsabrechnung %s versendet", month)
    return {**report, "status": "sent"}
