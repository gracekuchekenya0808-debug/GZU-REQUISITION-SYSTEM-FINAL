import pandas as pd
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .analytics import prepare_monthly_series, train_arima_model
from .models import Department, Item, Profile, Requisition, RequisitionItem
from .views import WEEKLY_REQUISITION_LIMIT


class ForecastingTests(TestCase):
    def test_prepare_monthly_series_groups_and_fills_missing_months(self):
        series = pd.Series(
            [2, 3, 4],
            index=pd.to_datetime(["2026-01-10", "2026-01-20", "2026-03-01"]),
        )

        monthly = prepare_monthly_series(series)

        self.assertEqual([date.strftime("%Y-%m") for date in monthly.index], ["2026-01", "2026-02", "2026-03"])
        self.assertEqual(monthly.tolist(), [5, 0, 4])

    def test_train_arima_model_returns_next_three_non_negative_months(self):
        series = pd.Series(
            [2, 4, 6, 8],
            index=pd.date_range("2026-01-01", periods=4, freq="MS"),
        )

        _, forecast = train_arima_model(series)

        self.assertEqual([date.strftime("%Y-%m") for date in forecast.index], ["2026-05", "2026-06", "2026-07"])
        self.assertEqual(len(forecast), 3)
        self.assertTrue(all(value >= 0 for value in forecast.tolist()))

    def test_short_declining_demand_does_not_disappear_from_forecast(self):
        series = pd.Series(
            [69, 16, 0],
            index=pd.date_range("2026-03-01", periods=3, freq="MS"),
        )

        _, forecast = train_arima_model(series)

        self.assertEqual([date.strftime("%Y-%m") for date in forecast.index], ["2026-06", "2026-07", "2026-08"])
        self.assertTrue(all(value > 0 for value in forecast.tolist()))


class RequisitionWorkflowTests(TestCase):
    def setUp(self):
        self.department = Department.objects.create(name="ICT")
        self.user = User.objects.create_user(username="alice", password="pass12345")
        self.hod = User.objects.create_user(username="hod", password="pass12345")
        self.admin = User.objects.create_user(
            username="admin",
            password="pass12345",
            is_staff=True,
        )
        Profile.objects.create(user=self.user, department=self.department, role="user")
        Profile.objects.create(user=self.hod, department=self.department, role="head")
        Profile.objects.create(user=self.admin, department=None, role="admin")
        self.item = Item.objects.create(
            name="Printer Paper",
            sku="PAPER-A4",
            stock=10,
            reorder_level=3,
        )

    def test_create_requisition_does_not_deduct_stock_before_approval(self):
        self.client.login(username="alice", password="pass12345")

        response = self.client.post(
            reverse("requisition_create"),
            {
                "request_date": timezone.now().date().isoformat(),
                "notes": "For department printing",
                "form-TOTAL_FORMS": "1",
                "form-INITIAL_FORMS": "0",
                "form-MIN_NUM_FORMS": "1",
                "form-MAX_NUM_FORMS": "1",
                "form-0-item": str(self.item.id),
                "form-0-quantity": "4",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.item.refresh_from_db()
        self.assertEqual(self.item.stock, 10)
        self.assertEqual(Requisition.objects.count(), 1)
        requisition = Requisition.objects.get()
        self.assertFalse(requisition.stock_deducted)
        self.assertEqual(RequisitionItem.objects.get().quantity, 4)

    def test_create_requisition_allows_ten_requests_per_week(self):
        for _ in range(WEEKLY_REQUISITION_LIMIT - 1):
            Requisition.objects.create(
                requester=self.user,
                department=self.department,
                status="pending_hod",
            )

        self.client.login(username="alice", password="pass12345")
        response = self.client.get(reverse("requisition_create"))

        self.assertEqual(response.context["weekly_limit"], 10)
        self.assertEqual(response.context["weekly_count"], 9)
        self.assertEqual(response.context["requests_remaining"], 1)
        self.assertContains(response, "1 of 10")
        self.assertContains(response, "9/10")

        response = self.client.post(
            reverse("requisition_create"),
            {
                "request_date": timezone.now().date().isoformat(),
                "notes": "Tenth weekly request",
                "form-TOTAL_FORMS": "1",
                "form-INITIAL_FORMS": "0",
                "form-MIN_NUM_FORMS": "1",
                "form-MAX_NUM_FORMS": "1",
                "form-0-item": str(self.item.id),
                "form-0-quantity": "1",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Requisition.objects.count(), WEEKLY_REQUISITION_LIMIT)

        response = self.client.post(
            reverse("requisition_create"),
            {
                "request_date": timezone.now().date().isoformat(),
                "notes": "Eleventh weekly request",
                "form-TOTAL_FORMS": "1",
                "form-INITIAL_FORMS": "0",
                "form-MIN_NUM_FORMS": "1",
                "form-MAX_NUM_FORMS": "1",
                "form-0-item": str(self.item.id),
                "form-0-quantity": "1",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Requisition.objects.count(), WEEKLY_REQUISITION_LIMIT)

    def test_admin_approval_deducts_stock_once(self):
        requisition = Requisition.objects.create(
            requester=self.user,
            department=self.department,
            status="hod_approved",
        )
        RequisitionItem.objects.create(
            requisition=requisition,
            item=self.item,
            quantity=4,
        )

        self.client.login(username="admin", password="pass12345")
        response = self.client.post(
            reverse("requisition_approve", args=[requisition.id]),
            {"action": "approve", "comment": "Approved"},
        )

        self.assertEqual(response.status_code, 302)
        self.item.refresh_from_db()
        requisition.refresh_from_db()
        self.assertEqual(self.item.stock, 6)
        self.assertEqual(requisition.status, "admin_approved")
        self.assertTrue(requisition.stock_deducted)

    def test_rejecting_old_deducted_requisition_restores_stock(self):
        requisition = Requisition.objects.create(
            requester=self.user,
            department=self.department,
            status="pending_hod",
            stock_deducted=True,
        )
        RequisitionItem.objects.create(
            requisition=requisition,
            item=self.item,
            quantity=4,
        )
        self.item.stock = 6
        self.item.save()

        self.client.login(username="hod", password="pass12345")
        response = self.client.post(
            reverse("requisition_approve", args=[requisition.id]),
            {"action": "reject", "comment": "Not needed"},
        )

        self.assertEqual(response.status_code, 302)
        self.item.refresh_from_db()
        requisition.refresh_from_db()
        self.assertEqual(self.item.stock, 10)
        self.assertEqual(requisition.status, "hod_rejected")
        self.assertFalse(requisition.stock_deducted)

    def test_core_pages_render_for_user_and_admin(self):
        user_requisition = Requisition.objects.create(
            requester=self.user,
            department=self.department,
            status="pending_hod",
        )
        RequisitionItem.objects.create(
            requisition=user_requisition,
            item=self.item,
            quantity=2,
        )

        admin_requisition = Requisition.objects.create(
            requester=self.user,
            department=self.department,
            status="hod_approved",
        )
        RequisitionItem.objects.create(
            requisition=admin_requisition,
            item=self.item,
            quantity=2,
        )

        self.client.login(username="alice", password="pass12345")
        user_pages = [
            reverse("user_home"),
            reverse("requisition_list"),
            reverse("user_requisition_list"),
            reverse("requisition_create"),
            reverse("requisition_detail", args=[user_requisition.id]),
        ]
        for url in user_pages:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

        self.client.logout()
        self.client.login(username="admin", password="pass12345")
        admin_pages = [
            reverse("dashboard"),
            reverse("requisition_list"),
            reverse("requisition_detail", args=[admin_requisition.id]),
            reverse("hod_view_stock"),
            reverse("low_stock"),
            reverse("user_list"),
            reverse("trends"),
        ]
        for url in admin_pages:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

    def test_admin_list_excludes_pending_hod_requisitions(self):
        pending = Requisition.objects.create(
            requester=self.user,
            department=self.department,
            status="pending_hod",
        )
        processed = Requisition.objects.create(
            requester=self.user,
            department=self.department,
            status="hod_approved",
        )

        self.client.login(username="admin", password="pass12345")
        response = self.client.get(reverse("requisition_list"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(processed, response.context['requisitions'])
        self.assertNotIn(pending, response.context['requisitions'])

    def test_admin_cannot_view_pending_hod_detail(self):
        requisition = Requisition.objects.create(
            requester=self.user,
            department=self.department,
            status="pending_hod",
        )

        self.client.login(username="admin", password="pass12345")
        response = self.client.get(reverse("requisition_detail", args=[requisition.id]))

        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("requisition_list"))
