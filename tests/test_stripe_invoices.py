import os
import unittest
from datetime import datetime, timedelta, timezone

from unittest.mock import Mock, patch

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ.setdefault("SECRET_KEY", "test-secret")

from app import create_app
from app.config import TestingConfig
from app.extensions import db
from app.models import BillingEvent, Organization, User
from app.services.organizations import create_default_organization_for_user
from app.services.plan_capacity import PLAN_PROFESSIONAL, PLAN_STARTER
from app.services.subscription_service import (
    STATUS_ACTIVE,
    STATUS_PAST_DUE,
    get_access_decision,
)
from app.services.stripe_service import oldest_overdue_invoice_date


class StripeInvoiceWebhookTest(unittest.TestCase):

    def setUp(self):
        self.invoice_date = self.enterContext(patch(
            "app.services.stripe_subscription_sync.oldest_overdue_invoice_date",
            return_value=None,
        ))
        self.app = create_app(TestingConfig)
        self.app.config.update(
            TESTING=True,
            WTF_CSRF_ENABLED=True,
            BILLING_PROVIDER="stripe",
            STRIPE_SECRET_KEY="sk_test_fake",
            STRIPE_WEBHOOK_SECRET="whsec_fake",
            STRIPE_STARTER_PRICE_ID="price_starter",
            STRIPE_PROFESSIONAL_PRICE_ID="price_professional",
        )
        self.client = self.app.test_client()

        with self.app.app_context():
            db.create_all()
            user = User(email="owner@example.com", paid=False)
            user.set_password("password123")
            db.session.add(user)
            db.session.flush()
            organization = create_default_organization_for_user(user)
            db.session.commit()
            self.organization_id = organization.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()

    def invoice_event(self, event_id, event_type, created=1710000100, *, nested=False):
        event = {
            "id": event_id,
            "type": event_type,
            "created": created,
            "data": {
                "object": {
                    "id": "in_invoice",
                    "subscription": "sub_invoice",
                    "amount_paid": 99999999,
                    "description": "Professional plan payment",
                    "metadata": {"plan_key": PLAN_STARTER},
                }
            },
        }
        if nested:
            event["api_version"] = "2026-07-29.dahlia"
            invoice = event["data"]["object"]
            invoice["parent"] = {
                "type": "subscription_details",
                "subscription_details": {"subscription": invoice.pop("subscription")},
            }
        return event

    def test_dahlia_payment_succeeded(self):
        self.assert_nested_invoice_status("invoice.payment_succeeded", STATUS_ACTIVE)

    def test_dahlia_payment_failed(self):
        self.assert_nested_invoice_status("invoice.payment_failed", STATUS_PAST_DUE)

    def assert_nested_invoice_status(self, event_type, status):
        response = self.post_event(
            self.invoice_event("evt_nested_invoice", event_type, nested=True),
            self.remote_subscription(status=status, price_id="price_professional"),
        )
        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            organization = db.session.get(Organization, self.organization_id)
            self.assertEqual(organization.subscription.status, status)
            self.assertEqual(organization.plan_key, PLAN_PROFESSIONAL)

    def remote_subscription(self, *, status, price_id, subscription="sub_invoice"):
        return {
            "id": subscription,
            "customer": "cus_invoice",
            "status": status,
            "current_period_start": 1710000000,
            "current_period_end": 1712600000,
            "metadata": {"organization_id": str(self.organization_id)},
            "items": {"data": [{"price": {"id": price_id}}]},
        }

    def post_event(self, event, remote_subscription=None):
        patches = [
            patch("app.routes.billing.construct_webhook_event", return_value=event),
        ]
        if remote_subscription is not None:
            patches.append(
                patch(
                    "app.services.stripe_webhook_service.retrieve_subscription",
                    return_value=remote_subscription,
                )
            )

        with patches[0]:
            if len(patches) == 2:
                with patches[1]:
                    return self.client.post(
                        "/billing/webhook/stripe",
                        data=b"{}",
                        headers={"Stripe-Signature": "sig_test"},
                    )
            return self.client.post(
                "/billing/webhook/stripe",
                data=b"{}",
                headers={"Stripe-Signature": "sig_test"},
            )

    def test_payment_succeeded_uses_remote_subscription_snapshot_only(self):
        response = self.post_event(
            self.invoice_event("evt_invoice_success", "invoice.payment_succeeded"),
            self.remote_subscription(
                status=STATUS_ACTIVE,
                price_id="price_professional",
            ),
        )

        self.assertEqual(response.status_code, 200)

        with self.app.app_context():
            organization = db.session.get(Organization, self.organization_id)
            self.assertEqual(organization.subscription.status, STATUS_ACTIVE)
            self.assertEqual(organization.plan_key, PLAN_PROFESSIONAL)
            self.assertEqual(
                organization.subscription.billing_price_id,
                "price_professional",
            )

    def test_payment_failed_uses_remote_status_and_preserves_plan_mapping(self):
        response = self.post_event(
            self.invoice_event("evt_invoice_failed", "invoice.payment_failed"),
            self.remote_subscription(
                status=STATUS_PAST_DUE,
                price_id="price_professional",
            ),
        )

        self.assertEqual(response.status_code, 200)

        with self.app.app_context():
            organization = db.session.get(Organization, self.organization_id)
            self.assertEqual(organization.subscription.status, STATUS_PAST_DUE)
            self.assertEqual(organization.plan_key, PLAN_PROFESSIONAL)

    def test_grace_is_anchored_to_first_unpaid_invoice_until_recovery(self):
        now = datetime.now(timezone.utc)
        first_due = now - timedelta(days=8)
        self.invoice_date.return_value = first_due
        remote = self.remote_subscription(status=STATUS_PAST_DUE, price_id="price_starter")
        remote["current_period_end"] = int((now + timedelta(days=30)).timestamp())
        initial = self.invoice_event("evt_first_failed", "invoice.payment_failed", 200)
        self.assertEqual(self.post_event(initial, remote).status_code, 200)
        self.invoice_date.return_value = now - timedelta(days=1)
        remote["current_period_end"] += 86400
        retry = self.invoice_event("evt_retry", "invoice.payment_failed", 300)
        self.assertEqual(self.post_event(retry, remote).status_code, 200)
        self.assertEqual(self.post_event(retry, remote).status_code, 200)
        stale = self.invoice_event("evt_stale", "invoice.payment_failed", 250)
        self.assertEqual(self.post_event(stale, remote).json["status"], "ignored")
        self.assertEqual(self.invoice_date.call_count, 2)

        with self.app.app_context():
            organization = db.session.get(Organization, self.organization_id)
            decision = get_access_decision(organization, now=now)
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.grace_period_end, first_due + timedelta(days=7))
            self.assertTrue(get_access_decision(
                organization, now=decision.grace_period_end - timedelta(seconds=1),
            ).allowed)
            self.assertFalse(get_access_decision(
                organization, now=decision.grace_period_end,
            ).allowed)

        paid = self.invoice_event("evt_recovered", "invoice.payment_succeeded", 400)
        remote["status"] = STATUS_ACTIVE
        self.assertEqual(self.post_event(paid, remote).status_code, 200)
        with self.app.app_context():
            organization = db.session.get(Organization, self.organization_id)
            self.assertIsNone(organization.subscription.stripe_past_due_since)
            self.assertTrue(get_access_decision(organization, now=now).allowed)

    def test_oldest_invoice_uses_due_date_or_automatic_finalization(self):
        stripe = Mock()
        stripe.Invoice.list.return_value.auto_paging_iter.return_value = iter([
            {"due_date": 400, "amount_remaining": 100},
            {"due_date": 100, "amount_remaining": 0},
            {"attempted": False, "amount_remaining": 100, "status_transitions": {"finalized_at": 100}},
            {"attempted": True, "amount_remaining": 100, "status_transitions": {"finalized_at": 200}},
        ])
        with patch("app.services.stripe_service.configure_stripe", return_value=stripe):
            result = oldest_overdue_invoice_date("sub_invoice")
        self.assertEqual(result, datetime.fromtimestamp(200, tz=timezone.utc))
        stripe.Invoice.list.assert_called_once_with(subscription="sub_invoice", status="open")

    def test_old_invoice_event_does_not_overwrite_newer_subscription_snapshot(self):
        newer = {
            "id": "evt_newer_subscription",
            "type": "customer.subscription.updated",
            "created": 1710000500,
            "data": {
                "object": self.remote_subscription(
                    status=STATUS_ACTIVE,
                    price_id="price_professional",
                )
            },
        }
        old_invoice = self.invoice_event(
            "evt_old_invoice",
            "invoice.payment_failed",
            created=1710000100,
        )

        self.assertEqual(self.post_event(newer).status_code, 200)
        self.assertEqual(
            self.post_event(
                old_invoice,
                self.remote_subscription(
                    status=STATUS_PAST_DUE,
                    price_id="price_starter",
                ),
            ).status_code,
            200,
        )

        with self.app.app_context():
            organization = db.session.get(Organization, self.organization_id)
            self.assertEqual(organization.subscription.status, STATUS_ACTIVE)
            self.assertEqual(organization.plan_key, PLAN_PROFESSIONAL)
            event = BillingEvent.query.filter_by(
                external_event_id="evt_old_invoice",
            ).one()
            self.assertEqual(event.status, "ignored")
            self.assertEqual(event.error_message, "STRIPE_EVENT_OUT_OF_ORDER")

    def test_invoice_without_subscription_is_ignored_without_remote_call(self):
        event = self.invoice_event("evt_invoice_no_sub", "invoice.payment_succeeded")
        event["data"]["object"].pop("subscription")

        with patch(
            "app.services.stripe_webhook_service.retrieve_subscription"
        ) as retrieve_mock:
            response = self.post_event(event)

        self.assertEqual(response.status_code, 200)
        retrieve_mock.assert_not_called()

        with self.app.app_context():
            billing_event = BillingEvent.query.filter_by(
                external_event_id="evt_invoice_no_sub",
            ).one()
            self.assertEqual(billing_event.status, "ignored")


if __name__ == "__main__":
    unittest.main()
