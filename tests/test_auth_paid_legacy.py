import os
import unittest
from datetime import timedelta
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ.setdefault("SECRET_KEY", "test-secret")

from app import create_app
from app.config import TestingConfig
from app.extensions import db
from app.models import Project, User
from app.services.plan_capacity import get_organization_plan
from app.services.organizations import create_default_organization_for_user
from app.services.subscription_service import STATUS_INACTIVE


class AuthPaidLegacyTest(unittest.TestCase):

    def setUp(self):
        self.app = create_app(TestingConfig)
        self.client = self.app.test_client()

        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()

    def csrf_token(self, path="/login"):
        response = self.client.get(path)
        match = __import__("re").search(
            r'name="csrf_token"[^>]*value="([^"]+)"',
            response.get_data(as_text=True),
        )
        self.assertIsNotNone(match)
        return match.group(1)

    def create_user_with_organization(self, email, paid):
        user = User(email=email, paid=paid)
        user.set_password("password123")
        db.session.add(user)
        db.session.flush()
        organization = create_default_organization_for_user(user)
        db.session.commit()
        return user.id, organization.id

    def login(self, email, follow_redirects=True):
        return self.client.post(
            "/login",
            data={
                "email": email,
                "password": "password123",
                "csrf_token": self.csrf_token("/login"),
            },
            follow_redirects=follow_redirects,
        )

    def test_unpaid_member_with_active_organization_can_login(self):
        with self.app.app_context():
            self.create_user_with_organization("unpaid@example.com", paid=False)

        response = self.login("unpaid@example.com")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "Compliance Dashboard",
            response.get_data(as_text=True),
        )

    def test_paid_user_with_inactive_subscription_logs_in_but_operational_access_blocks(self):
        with self.app.app_context():
            user_id, organization_id = self.create_user_with_organization(
                "paid-blocked@example.com",
                paid=True,
            )
            user = db.session.get(User, user_id)
            user.last_active_organization_id = organization_id
            user.organization_memberships[0].organization.subscription.status = (
                STATUS_INACTIVE
            )
            db.session.commit()

        response = self.login("paid-blocked@example.com")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "Plans",
            response.get_data(as_text=True),
        )

    def test_user_without_membership_is_not_authorized_by_paid_flag(self):
        with self.app.app_context():
            user = User(email="no-membership@example.com", paid=True)
            user.set_password("password123")
            db.session.add(user)
            db.session.commit()

        response = self.login("no-membership@example.com")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "Organization access required",
            response.get_data(as_text=True),
        )

    def test_normal_registration_keeps_paid_false_and_creates_organization(self):
        token = self.csrf_token("/register?plan=STARTER")
        with patch(
            "app.routes.auth.create_checkout_session",
            return_value={"url": "https://checkout.example.test/session"},
        ):
            response = self.client.post(
                "/register",
                data={
                    "email": "new@example.com",
                    "password": "password123",
                    "company_name": "New Company",
                    "plan_key": "STARTER",
                    "csrf_token": token,
                },
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "https://checkout.example.test/session")
        with self.app.app_context():
            user = User.query.filter_by(email="new@example.com").one()
            self.assertFalse(user.paid)
            self.assertEqual(len(user.organization_memberships), 1)
            self.assertIsNotNone(
                user.organization_memberships[0].organization.subscription
            )

    def test_paid_column_remains_compatibility_only(self):
        with self.app.app_context():
            user_id, _ = self.create_user_with_organization(
                "compat@example.com",
                paid=True,
            )
            user = db.session.get(User, user_id)

            self.assertTrue(hasattr(user, "paid"))
            self.assertTrue(user.paid)

    def test_free_trial_signup_grants_temporary_professional_capacity(self):
        path = "/register?trial=1"
        with patch("app.routes.auth.create_checkout_session") as checkout:
            response = self.client.post(path, data={
                "email": "trial@example.com",
                "company_name": "Trial Company",
                "password": "password123",
                "csrf_token": self.csrf_token(path),
            })
        checkout.assert_not_called()
        self.assertEqual(response.location, "/dashboard")
        self.assertIn("14 days remaining", self.client.get("/dashboard").get_data(as_text=True))

        with self.app.app_context():
            _, other_organization_id = self.create_user_with_organization(
                "other-tenant@example.com", paid=False,
            )
            other_user = User.query.filter_by(email="other-tenant@example.com").one()
            other_project = Project(
                name="Other tenant",
                organization_id=other_organization_id,
                user_id=other_user.id,
            )
            db.session.add(other_project)
            db.session.commit()
            other_project_id = other_project.id

            user = User.query.filter_by(email="trial@example.com").one()
            organization = user.organization_memberships[0].organization
            subscription = organization.subscription
            self.assertEqual((subscription.provider, subscription.status), ("internal", "trialing"))
            self.assertEqual((subscription.trial_end - subscription.trial_start).days, 14)
            plan = get_organization_plan(organization)
            self.assertEqual((plan.max_projects, plan.max_subcontractors), (50, 300))
        self.assertIn(self.client.get(f"/project/{other_project_id}").status_code, (403, 404))

        with self.app.app_context():
            subscription = User.query.filter_by(email="trial@example.com").one().organization_memberships[0].organization.subscription
            subscription.trial_start -= timedelta(days=15)
            subscription.trial_end -= timedelta(days=15)
            db.session.commit()

        self.assertEqual(self.client.get("/dashboard").status_code, 403)
        self.assertEqual(self.client.get("/subscribe").status_code, 200)


if __name__ == "__main__":
    unittest.main()
