import base64
import io
import tempfile
import unittest
from datetime import date
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from app.main import ADMIN, BRAND, CONSUMER, Actor, create_app


class Workflows(unittest.TestCase):
    def setUp(self):
        files = self.enterContext(tempfile.TemporaryDirectory())
        database = Path(files, "test.db").as_posix()
        app = create_app(f"sqlite:///{database}", {
            "consumer": Actor("consumer", CONSUMER),
            "brand": Actor("brand", BRAND),
            "other-brand": Actor("brand", "a6a52912-01dc-40f2-84d8-13cab5557001"),
            "admin": Actor("admin", ADMIN),
            **{f"respondent-{n}": Actor("consumer", str(uuid4())) for n in range(4)},
        })
        self.client = self.enterContext(TestClient(app))

    def call(self, role, method, path, data=None, expected=200):
        headers = {"Authorization": f"Bearer {role}"} if role else {}
        response = self.client.request(method, f"/api/v1{path}", headers=headers, json=data)
        self.assertEqual(response.status_code, expected, response.text)
        return response

    def grant(self, purpose):
        self.call("consumer", "POST", "/consents", {"purpose": purpose, "granted": True})

    def points(self):
        return self.call("consumer", "GET", "/wallet").json()["points"]

    def test_cash_campaign(self):
        registration = {"email": "reviewer@example.test", "password": "local-password-123",
                        "name": "Reviewer", "city": "Delhi", "language": "English"}
        self.call(None, "POST", "/auth/signup", registration)
        login = self.call(None, "POST", "/auth/login", registration).json()["access_token"]
        self.call(login, "POST", "/consents", {"purpose": "research", "granted": True})
        campaign = self.call("brand", "POST", "/brands/campaigns", {
            "cash": True, "post_survey_proof": True, "title": "Cash study", "description": "Preferences", "budget": 100,
            "points": 100, "questions": [
                {"prompt": "Preferred and why?", "options": ["A", "B"], "written": True},
                {"prompt": "What could improve?", "written": True},
                {"prompt": "Show your proof", "image": True},
            ],
        }, expected=201).json()
        cid = campaign["id"]
        self.assertEqual(campaign["net_paise"], 8500)
        self.call("brand", "POST", f"/brands/campaigns/{cid}/status", {"status": "In review"})
        moderate = f"/admin/campaigns/{cid}/status"
        self.call("admin", "POST", moderate, {"status": "Active"}, expected=409)
        with patch("app.payments.gateway", return_value={"link_id": "ki" + cid.replace("-", ""),
                   "link_currency": "INR", "link_amount": 100, "link_amount_paid": 100, "link_status": "PAID"}):
            self.call("brand", "POST", f"/brands/campaigns/{cid}/fund", {"phone": "9876543210"})
        self.call("admin", "POST", moderate, {"status": "Active"})
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), "white").save(buffer, "PNG")
        image = base64.b64encode(buffer.getvalue()).decode()
        survey = f"/surveys/{cid}/responses"
        answers = [{"choice": "A", "text": "Good value"}, {"text": "More options"}, {}]
        self.call(login, "POST", survey, {"answers": answers}, expected=422)
        answers[2]["image"] = image
        for _ in range(2):
            state = self.call(login, "POST", survey, {"answers": answers}).json()
        self.assertEqual(state["cash_earnings"], [])
        self.assertEqual([entry["points"] for entry in state["ledger"]], [100])
        proof = state["review_proofs"][0]["response_id"]
        path = f"/admin/review-proofs/{proof}"
        self.call("admin", "POST", path+"/status", {"status": "Approved"}, expected=409)
        upload = f"/review-proofs/{proof}"
        self.call(login, "POST", upload, {"image": image})
        self.assertEqual(self.call("admin", "GET", path+"/questions/2/image").content, buffer.getvalue())
        self.call("admin", "POST", path+"/status", {"status": "Rejected"})
        self.call(login, "POST", upload, {"image": image, "question_index": 2})
        self.call("admin", "POST", path+"/status", {"status": "Approved"}, expected=409)
        self.call(login, "POST", upload, {"image": image})
        for _ in range(2):
            self.call("admin", "POST", path+"/status", {"status": "Approved"})
        state = self.call(login, "GET", "/home").json()
        self.assertEqual([(e["net"], e["fee"]) for e in state["cash_earnings"]], [(8500, 1500)])

    def test_reviewer_bank_account(self):
        def cashfree(method, path, **kwargs):
            if method == "POST":
                return {"beneficiary_id": kwargs["json"]["beneficiary_id"]}
            return None

        data = {"name": "Test Reviewer", "number": "00123456789", "ifsc": "TEST0123456", "phone": "9999999999"}
        with patch("app.payments.gateway", side_effect=cashfree):
            self.call("brand", "POST", "/me/payout-account", data, expected=403)
            state = self.call("consumer", "POST", "/me/payout-account", data).json()
            self.assertEqual(state["payout_last_four"], "6789")
            self.assertNotIn(data["number"], str(state))
            self.assertIsNone(self.call("respondent-1", "GET", "/home").json()["payout_last_four"])

    def test_campaign_moderation_and_idempotent_reward(self):
        self.call(None, "GET", "/home", expected=401)
        self.call("brand", "GET", "/admin/overview", expected=403)
        campaign = self.call("brand", "POST", "/brands/campaigns", {
            "title": "Grocery study", "description": "Shopping preferences", "city": "Bengaluru",
            "budget": 2000, "points": 1000,
            "questions": [{"prompt": "What matters most?", "options": ["Price", "Quality"]}],
        }, expected=201).json()
        path = f"/brands/campaigns/{campaign['id']}"
        self.call("other-brand", "GET", f"{path}/analytics", expected=404)
        self.call("brand", "POST", f"{path}/status", {"status": "Active"}, expected=409)
        self.call("brand", "POST", f"{path}/status", {"status": "In review"})
        moderation = f"/admin/campaigns/{campaign['id']}/status"
        self.assertEqual(campaign["platform_fee_paise"], 100_000)
        self.call("admin", "POST", moderation, {"status": "Active"}, expected=409)
        link_id = "kif" + campaign["id"].replace("-", "")
        paid = {"link_id": link_id, "link_currency": "INR", "link_amount": 1000,
                "link_amount_paid": 1000, "link_status": "PAID"}
        with patch("app.payments.gateway", side_effect=[None, paid]) as gateway:
            self.call("brand", "POST", f"{path}/fund", {"phone": "9876543210"})
            self.assertEqual(gateway.call_args.kwargs["json"]["link_amount"], 1000)
        self.call("admin", "POST", f"/admin/campaigns/{campaign['id']}/status", {"status": "Active"})
        survey = f"/surveys/{campaign['id']}/responses"
        self.call("consumer", "POST", survey, {"answers": ["Price"]}, expected=403)
        self.grant("research")
        self.call("consumer", "POST", survey, {"answers": ["Unknown"]}, expected=422)
        for _ in range(2):
            self.call("consumer", "POST", survey, {"answers": ["Price"]})
        self.assertEqual(self.points(), 1000)
        self.assertEqual(self.call("consumer", "GET", "/home").json()["review_proofs"], [])
        report = self.call("brand", "GET", f"{path}/analytics").json()
        self.assertEqual((report["responses"], report["questions"]), (1, []))
        self.call("consumer", "DELETE", "/consents/research")
        self.assertEqual(self.call("brand", "GET", f"{path}/analytics").json()["responses"], 0)
        redemption = {"item": "shopping-voucher", "request_id": "test-redemption"}
        for _ in range(2):
            state = self.call("consumer", "POST", "/redemptions", redemption).json()
        self.assertEqual(self.points(), 0)
        item = state["redemptions"][0]["id"]
        for _ in range(2):
            self.call("admin", "POST", f"/admin/redemptions/{item}/status", {"status": "Cancelled"})
        self.assertEqual(self.points(), 1000)

    def test_receipt_private_review_and_single_award(self):
        self.grant("receipts")
        buffer = io.BytesIO()
        Image.new("RGB", (12, 12), "white").save(buffer, "PNG")
        data = {
            "merchant": "Grocery Store", "date": date.today().isoformat(),
            "category": "Groceries", "amount": 682.50,
            "image": base64.b64encode(buffer.getvalue()).decode(),
        }
        for _ in range(2):
            state = self.call("consumer", "POST", "/receipts", data).json()
            self.assertEqual(len(state["receipts"]), 1)
        receipt = state["receipts"][0]["id"]
        image = f"/admin/receipts/{receipt}/image"
        self.call("brand", "GET", image, expected=403)
        self.assertEqual(self.call("admin", "GET", image).content, buffer.getvalue())
        self.assertEqual(self.points(), 0)
        for _ in range(2):
            self.call("admin", "POST", f"/admin/receipts/{receipt}/status", {"status": "Approved"})
        self.assertEqual(self.points(), 25)
        reward = self.call("consumer", "GET", "/home").json()["points_cash_reward"]
        self.assertEqual((reward["amount_paise"], reward["progress_points"]), (500, 5))
        self.call("admin", "GET", image, expected=404)

    def test_aggregate_answers_only_after_five_consented_responses(self):
        users = ["consumer", *[f"respondent-{n}" for n in range(4)]]
        task = self.call("consumer", "GET", "/tasks").json()[0]
        survey = f"/surveys/{task['id']}/responses"
        analytics = f"/brands/campaigns/{task['id']}/analytics"
        for count, user in enumerate(users, start=1):
            self.call(user, "POST", "/consents", {"purpose": "research", "granted": True})
            self.call(user, "POST", survey, {"answers": ["Supermarket", "Quality"]})
            report = self.call("brand", "GET", analytics).json()
            self.assertEqual(report["responses"], count)
            if count < 5:
                self.assertEqual(report["questions"], [])
        self.assertEqual(report["questions"][0]["counts"], {
            "Local kirana store": 0, "Supermarket": 5, "Online": 0,
        })
        self.call("consumer", "DELETE", "/consents/research")
        self.assertEqual(self.call("brand", "GET", analytics).json()["questions"], [])


if __name__ == "__main__":
    unittest.main()
