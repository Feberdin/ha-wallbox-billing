"""Exercise the closed-month service with synthetic hourly Recorder rows.

Home Assistant dispatches real service calls and validates the Recorder metadata
lookup. The hourly rows, PDF, disk and SMTP use synthetic fixtures. Run
unittest discover -s tests -p test_monthly_billing.py -v in the test environment.
"""

import asyncio
from contextlib import nullcontext
import datetime as dt
from copy import deepcopy
from functools import partial
import smtplib
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.recorder import DATA_INSTANCE
from homeassistant.components.recorder.table_managers.statistics_meta import (
    StatisticsMetaManager,
)

from custom_components import wallbox_billing as billing


BERLIN = ZoneInfo("Europe/Berlin")
UTC = dt.timezone.utc
HOUR = dt.timedelta(hours=1)


class MonthlyBillingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tempdir = self.enterContext(tempfile.TemporaryDirectory())
        self.hass = HomeAssistant(tempdir)
        self.hass.config.time_zone = "Europe/Berlin"
        self.entry = SimpleNamespace(
            entry_id="synthetic-entry",
            data={
                "energy_sensor": "sensor.test_meter",
                "owner_name": "Test Owner",
                "meter_number": "TEST-1",
                "recipient_email": "billing@example.invalid",
                "price_per_kwh": 0.34,
                "include_daily_stats": True,
                "smtp_host": "smtp.example.invalid",
                "smtp_port": 587,
                "smtp_from_email": "sender@example.invalid",
            },
            options={},
            add_update_listener=Mock(),
            async_on_unload=Mock(),
        )
        self.opening_at = dt.datetime(2025, 10, 1, 8, tzinfo=BERLIN)
        self.november = dt.datetime(2025, 11, 1, tzinfo=BERLIN)
        self.december = dt.datetime(2025, 12, 1, tzinfo=BERLIN)
        self.disk = {
            "last_reading": 100.0,
            "last_date": "2025-10-01",
            "last_datetime": self.opening_at.isoformat(),
            "corrections": [
                {
                    "billing_datetime": self.opening_at.isoformat(),
                    "at": "2025-10-01T09:05:00+00:00",
                    "corrected_reading": 100.0,
                }
            ],
        }

        async def load():
            return deepcopy(self.disk)

        async def save(state):
            self.disk = deepcopy(state)

        self.store = SimpleNamespace(
            async_load=AsyncMock(side_effect=load),
            async_save=AsyncMock(side_effect=save),
        )
        self.hass.config_entries = SimpleNamespace(
            async_forward_entry_setups=AsyncMock(),
        )
        with patch.object(billing, "Store", return_value=self.store):
            await billing.async_setup_entry(self.hass, self.entry)
        self.data = self.hass.data[billing.DOMAIN][self.entry.entry_id]
        # A software meter reset before the audited correction is expected.
        start = self.opening_at.astimezone(UTC)
        end = self.december.astimezone(UTC) + HOUR
        self.rows = {}
        while start < end:
            if start < dt.datetime(2025, 10, 1, 9, tzinfo=UTC):
                state = 101.0
            elif start < self.november - 2 * HOUR:
                state = 100.0
            elif start < self.november.astimezone(UTC):
                state = 125.0
            elif start < self.december.astimezone(UTC):
                state = 150.0
            else:
                state = 210.0
            self.rows[start] = {"start": start.timestamp(), "state": state}
            start += HOUR

        async def query(fn, *args):
            if isinstance(fn, partial):
                self.assertEqual(fn.func.__name__, "get_metadata")
                return fn(*args)
            hass, start, end, ids, period, units, types = args
            self.assertEqual(
                (ids, period, units, types),
                ({"sensor.test_meter"}, "hour", {"energy": "kWh"}, {"state"}),
            )
            return {
                "sensor.test_meter": [
                    row for hour, row in self.rows.items() if start <= hour < end
                ]
            }

        self.recorder = SimpleNamespace(
            async_add_executor_job=AsyncMock(side_effect=query)
        )
        # Use the real metadata API and a cached synthetic result, just as a
        # running Recorder would. Incompatible filters fail before cache access.
        manager = StatisticsMetaManager(self.recorder)
        self.statistic_metadata = {"has_sum": True, "unit_of_measurement": "kWh"}
        manager._stat_id_to_id_meta["sensor.test_meter"] = (1, self.statistic_metadata)
        self.recorder.statistics_meta_manager = manager
        self.hass.data[DATA_INSTANCE] = self.recorder
        self.enterContext(
            patch(
                "homeassistant.components.recorder.statistics.session_scope",
                side_effect=lambda **kwargs: nullcontext(),
            )
        )
        self.enterContext(
            patch(
                "homeassistant.util.dt.now",
                return_value=dt.datetime(2025, 12, 11, tzinfo=BERLIN),
            )
        )
        self.mail = self.enterContext(
            patch.object(billing, "_send_email_sync", return_value={})
        )
        self.pdf = self.enterContext(
            patch(
                "custom_components.wallbox_billing.pdf_generator.generate_invoice_pdf",
                return_value=b"synthetic PDF",
            )
        )
        self.hass.states.async_set(
            "sensor.test_meter", "500", {"unit_of_measurement": "kWh"}
        )

    async def monthly(self, **fields):
        self.assertTrue(
            self.hass.services.has_service(billing.DOMAIN, "send_monthly_invoice"),
            "Für abgeschlossene Monate fehlt ein Service mit historischen Zählerständen.",
        )
        return await self.hass.services.async_call(
            billing.DOMAIN,
            "send_monthly_invoice",
            fields,
            blocking=True,
            return_response=True,
        )

    async def test_preview_uses_last_hour_before_month_boundary_without_sending(self):
        result = await self.monthly(invoice_month="2025-10")
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["invoice_month"], "2025-10")
        self.assertEqual(result["period_start"], self.opening_at.isoformat())
        self.assertEqual(result["period_end"], self.november.isoformat())
        self.assertEqual(result["opening_reading_kwh"], 100.0)
        self.assertEqual(result["closing_reading_kwh"], 125.0)
        self.assertEqual(result["total_eur"], 8.5)
        self.mail.assert_not_called()
        self.pdf.assert_not_called()
        self.store.async_save.assert_not_awaited()

    async def test_two_sends_advance_one_month_at_time_and_never_resend(self):
        october = await self.monthly(preview=False, allow_send=True)
        self.assertEqual(october["status"], "sent")
        self.assertEqual(october["closing_reading_kwh"], 125.0)
        self.assertEqual(self.pdf.call_args.args[4], dt.date(2025, 10, 31))
        self.assertEqual(self.pdf.call_args.kwargs["end_datetime"], self.november)
        self.assertEqual(sum(value for _, value in self.pdf.call_args.args[9]), 25)
        with self.assertRaisesRegex(ServiceValidationError, "bereits abgerechnet"):
            await self.monthly(invoice_month="2025-10", preview=False, allow_send=True)
        november = await self.monthly(preview=False, allow_send=True)
        self.assertEqual(november["invoice_month"], "2025-11")
        self.assertEqual(november["opening_reading_kwh"], 125.0)
        self.assertEqual(november["closing_reading_kwh"], 150.0)
        self.assertEqual(
            self.data["stored"]["last_datetime"], self.december.isoformat()
        )
        self.assertEqual(self.mail.call_count, 2)

    async def test_parallel_calls_for_same_month_send_once(self):
        args = {"invoice_month": "2025-10", "preview": False, "allow_send": True}
        results = await asyncio.gather(
            self.monthly(**args), self.monthly(**args), return_exceptions=True
        )
        self.assertEqual(
            sum(isinstance(item, ServiceValidationError) for item in results), 1
        )
        self.mail.assert_called_once()

    async def test_invoice_identifies_electronic_reading_source_to_recipient(self):
        await self.monthly(preview=False, allow_send=True)
        source = "Elektronische Zählerhistorie"
        self.assertIn(source, self.mail.call_args.args[3])
        self.assertIn(source, self.pdf.call_args.kwargs.get("reading_source", ""))

    async def test_blocks_open_month_and_skipping_pending_month(self):
        with self.assertRaisesRegex(ServiceValidationError, "abgeschlossen"):
            await self.monthly(invoice_month="2025-12")
        with self.assertRaisesRegex(ServiceValidationError, "offenen Monat"):
            await self.monthly(invoice_month="2025-11")
        self.recorder.async_add_executor_job.assert_not_awaited()

    async def test_send_requires_explicit_permission(self):
        with self.assertRaisesRegex(ServiceValidationError, "allow_send"):
            await self.monthly(preview=False)
        self.mail.assert_not_called()
        self.store.async_save.assert_not_awaited()

    async def test_recorder_energy_statistics_must_record_cumulative_readings(self):
        self.statistic_metadata["has_sum"] = False
        with self.assertRaisesRegex(ServiceValidationError, "keine Energiestatistik"):
            await self.monthly()
        self.recorder.async_add_executor_job.assert_awaited_once()
        self.mail.assert_not_called()

    async def test_missing_last_hour_does_not_estimate_from_adjacent_hours(self):
        self.rows.pop(self.november.astimezone(UTC) - HOUR)
        with self.assertRaisesRegex(ServiceValidationError, "Recorder-Stunde fehlt"):
            await self.monthly(preview=False, allow_send=True)
        self.mail.assert_not_called()
        self.store.async_save.assert_not_awaited()

    async def test_reset_after_correction_blocks_invoice(self):
        self.rows[dt.datetime(2025, 10, 5, 3, tzinfo=UTC)]["state"] = 1.0
        with self.assertRaisesRegex(ServiceValidationError, "zurückgegangen"):
            await self.monthly(preview=False, allow_send=True)
        self.mail.assert_not_called()

    async def test_smtp_failure_does_not_advance_and_prevents_ambiguous_retry(self):
        self.mail.side_effect = smtplib.SMTPServerDisconnected(
            "redacted synthetic failure"
        )
        with self.assertRaisesRegex(ServiceValidationError, "Zustellung") as fail:
            await self.monthly(preview=False, allow_send=True)
        self.assertNotIn("redacted synthetic failure", str(fail.exception))
        self.assertEqual(self.data["stored"]["last_reading"], 100.0)
        self.assertEqual(
            self.data["stored"]["last_datetime"], self.opening_at.isoformat()
        )
        self.store.async_save.assert_awaited_once()
        with self.assertRaisesRegex(ServiceValidationError, "Zustellung"):
            await self.monthly(preview=False, allow_send=True)
        self.mail.assert_called_once()

    async def test_failed_result_write_preserves_send_reservation(self):
        save = self.store.async_save.side_effect

        async def fail_second_save(state):
            if self.store.async_save.await_count == 2:
                raise OSError("synthetic storage failure")
            await save(state)

        self.store.async_save.side_effect = fail_second_save
        with self.assertRaisesRegex(ServiceValidationError, "gespeichert"):
            await self.monthly(preview=False, allow_send=True)
        self.assertEqual(self.data["stored"]["last_reading"], 100.0)
        with self.assertRaisesRegex(ServiceValidationError, "Zustellung"):
            await self.monthly(preview=False, allow_send=True)
        self.mail.assert_called_once()

    async def test_unwritten_reservation_blocks_smtp(self):
        self.store.async_save.side_effect = None
        with self.assertRaisesRegex(ServiceValidationError, "gespeichert"):
            await self.monthly(preview=False, allow_send=True)
        self.mail.assert_not_called()

    async def test_partial_smtp_rejection_does_not_mark_invoice_sent(self):
        self.mail.return_value = {"billing@example.invalid": (550, b"synthetic reject")}
        with self.assertRaisesRegex(ServiceValidationError, "Zustellung"):
            await self.monthly(preview=False, allow_send=True)
        self.assertIn("monthly_delivery_pending", self.disk)
        self.assertEqual(self.disk["last_reading"], 100.0)


class SMTPDeliveryTests(unittest.TestCase):
    def test_partial_refusal_is_returned_for_delivery_reconciliation(self):
        message_result = {"billing@example.invalid": (550, b"synthetic reject")}
        server = MagicMock()
        server.__enter__.return_value = server
        server.send_message.return_value = message_result
        with patch.object(smtplib, "SMTP", return_value=server):
            rejected = billing._send_email_sync(
                {
                    "host": "smtp.example.invalid",
                    "port": 587,
                    "username": "",
                    "from_email": "sender@example.invalid",
                    "use_tls": True,
                    "use_ssl": False,
                },
                ["billing@example.invalid", "archive@example.invalid"],
                "Test",
                "<p>Test</p>",
                b"synthetic PDF",
                "test.pdf",
            )
        self.assertEqual(rejected, message_result)
