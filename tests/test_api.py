"""Tests for FastAPI health, public lottery status, and protected admin endpoints."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.database.connection import get_session_factory, reset_engine
from app.main import create_app
from app.services.registration import register_or_update_user
from app.services.tickets import issue_free_ticket


def test_health_and_public_lottery_endpoints(test_settings: Settings) -> None:
    reset_engine()
    app = create_app(test_settings)
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["database"] == "connected"
        assert body["real_money_enabled"] is False

        active = client.get("/lotteries/active")
        assert active.status_code == 200
        active_data = active.json()
        assert active_data["capacity"] == 100
        assert active_data["remaining_tickets"] == 100
        assert active_data["status"] == "open"


def test_admin_api_auth_and_lifecycle(test_settings: Settings) -> None:
    reset_engine()
    app = create_app(test_settings)
    with TestClient(app) as client:
        # Missing or invalid admin key is rejected.
        unauth = client.post(
            "/admin/lotteries",
            json={
                "title": "Blocked",
                "prize_description": "None",
                "capacity": 10,
            },
        )
        assert unauth.status_code == 403

        wrong = client.post(
            "/admin/lotteries",
            headers={"X-Admin-API-Key": "wrong-key"},
            json={
                "title": "Blocked",
                "prize_description": "None",
                "capacity": 10,
            },
        )
        assert wrong.status_code == 403

        headers = {"X-Admin-API-Key": "test-admin-secret-key"}
        created = client.post(
            "/admin/lotteries",
            headers=headers,
            json={
                "title": "API Lottery",
                "prize_description": "API Prototype Badge",
                "capacity": 5,
                "max_tickets_per_user": 1,
                "auto_open": False,
            },
        )
        assert created.status_code == 201
        lottery_id = created.json()["id"]
        assert created.json()["status"] == "draft"

        opened = client.post(f"/admin/lotteries/{lottery_id}/open", headers=headers)
        assert opened.status_code == 200
        assert opened.json()["status"] == "open"

        # Issue one ticket via service layer.
        factory = get_session_factory(test_settings)
        session = factory()
        try:
            register_or_update_user(session, telegram_user_id=7771, username="api_winner")
            session.commit()
            issue_free_ticket(session, telegram_user_id=7771, lottery_id=lottery_id)
            session.commit()
        finally:
            session.close()

        closed = client.post(f"/admin/lotteries/{lottery_id}/close", headers=headers)
        assert closed.status_code == 200
        assert closed.json()["status"] == "closed"

        drawn = client.post(f"/admin/lotteries/{lottery_id}/draw", headers=headers)
        assert drawn.status_code == 200
        draw_payload = drawn.json()["draw"]
        assert draw_payload["winning_ticket_number"] == 1
        assert draw_payload["winner_display"] == "@api_winner"
        assert len(draw_payload["entries_sha256"]) == 64

        # Second draw attempt must fail with 409 Conflict.
        second_draw = client.post(f"/admin/lotteries/{lottery_id}/draw", headers=headers)
        assert second_draw.status_code == 409

        audit = client.get(f"/admin/lotteries/{lottery_id}/audit", headers=headers)
        assert audit.status_code == 200
        assert len(audit.json()["audit_events"]) >= 4


def test_sms_debug_webhook_auth_and_dummy_payload(test_settings: Settings) -> None:
    dummy_payload = {
        "from": "+251900000000",
        "text": "Dummy diagnostic SMS payload for schema check",
        "sentStamp": 1700000000000,
        "receivedStamp": 1700000001000,
        "sim": "SIM1",
    }

    # Unconfigured secret fails closed (503).
    reset_engine()
    app_no_secret = create_app(test_settings)
    with TestClient(app_no_secret) as client:
        res_unconfigured = client.post("/webhooks/sms-debug", json=dummy_payload)
        assert res_unconfigured.status_code == 503

    # Configured secret validates header and logs diagnostic-only payload without mutating orders/tickets.
    configured_settings = test_settings.model_copy(
        update={"SMS_DEBUG_WEBHOOK_SECRET": "test-sms-debug-secret"}
    )
    reset_engine()
    app = create_app(configured_settings)
    with TestClient(app) as client:
        res_missing = client.post("/webhooks/sms-debug", json=dummy_payload)
        assert res_missing.status_code == 403

        res_wrong = client.post(
            "/webhooks/sms-debug",
            headers={"X-Webhook-Secret": "wrong-secret"},
            json=dummy_payload,
        )
        assert res_wrong.status_code == 403

        res_ok = client.post(
            "/webhooks/sms-debug",
            headers={"X-Webhook-Secret": "test-sms-debug-secret"},
            json=dummy_payload,
        )
        assert res_ok.status_code == 200
        body = res_ok.json()
        assert body["status"] == "received_diagnostic_only"
        assert body["payment_processing_enabled"] is False
        assert body["real_payment_verified"] is False
        assert body["orders_modified"] is False
        assert body["received_fields"]["sim"] == "SIM1"
        assert body["received_fields"]["text_length"] == len(dummy_payload["text"])

        events_res = client.get(
            "/admin/sms-debug-events",
            headers={"X-Admin-API-Key": "test-admin-secret-key"},
        )
        assert events_res.status_code == 200
        assert len(events_res.json()["events"]) == 1
        assert events_res.json()["events"][0]["details"]["real_payment_verified"] is False

        # Active demo lottery remains completely untouched.
        active = client.get("/lotteries/active").json()
        assert active["tickets_assigned"] == 0
