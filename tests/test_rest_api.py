import io
import json
import unittest
from typing import Dict, List, Optional, Tuple
from wsgiref.util import setup_testing_defaults

from geofencing import (
    BuildingLayout,
    IntegratedVisitorManagement,
    TransitionGraph,
    VisitorManagementSystem,
    ZoneProfile,
)
from geofencing.rest_api import create_app


class RestApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.vms = VisitorManagementSystem()
        lobby = ZoneProfile(
            zone_name="lobby",
            center=(0.0, 0.0),
            radius=30.0,
            vertices=[(-20, -20), (20, -20), (20, 20), (-20, 20)],
            risk_level="public",
        )
        self.vms.set_building_layout(
            BuildingLayout("Test facility", zones=[lobby], transition_graph=TransitionGraph())
        )
        self.integrated = IntegratedVisitorManagement(self.vms)
        self.integrated.setup_zones_with_hierarchy([lobby])
        self.app = create_app(self.integrated, lambda _environ: True)
        self.request_counter = 0

    def request(
        self,
        method: str,
        path: str,
        body: Optional[Dict] = None,
        query: str = "",
        authorized: bool = True,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[str, Dict, bytes]:
        environ: Dict = {}
        setup_testing_defaults(environ)
        encoded = json.dumps(body).encode("utf-8") if body is not None else b""
        environ.update(
            {
                "REQUEST_METHOD": method,
                "PATH_INFO": path,
                "QUERY_STRING": query,
                "CONTENT_LENGTH": str(len(encoded)) if encoded else "",
                "CONTENT_TYPE": "application/json",
                "wsgi.input": io.BytesIO(encoded),
            }
        )
        if method == "POST":
            self.request_counter += 1
            environ["HTTP_IDEMPOTENCY_KEY"] = idempotency_key or f"request-{self.request_counter}"
        app = self.app if authorized else create_app(self.integrated, lambda _env: False)
        captured: Dict = {}

        def start_response(status: str, headers: List[Tuple[str, str]]) -> None:
            captured["status"] = status
            captured["headers"] = dict(headers)

        response = b"".join(app(environ, start_response))
        return captured["status"], json.loads(response), response

    def check_in(self) -> None:
        status, _, _ = self.request(
            "POST",
            "/v1/visitors/check-in",
            {
                "visitor_id": "V-1",
                "name": "Test Visitor",
                "tag_id": "TAG-1",
                "tag_type": "standard",
                "destinations": ["lobby"],
            },
        )
        self.assertEqual(status, "201 Created")

    def test_check_in_position_and_event_polling(self) -> None:
        self.check_in()
        for timestamp in (100.0, 101.0, 102.0):
            status, result, _ = self.request(
                "POST",
                "/v1/visitors/V-1/positions",
                {
                    "timestamp_s": timestamp,
                    "position": [0.0, 0.0, 1.5],
                    "sigma_m": 0.4,
                    "zone_id": "lobby",
                },
            )
            self.assertEqual(status, "200 OK")
            self.assertEqual(result["status"], "success")

        status, page, _ = self.request("GET", "/v1/events", query="after_id=0&limit=2")
        self.assertEqual(status, "200 OK")
        self.assertEqual(len(page["events"]), 2)
        self.assertEqual(page["next_after_id"], page["events"][-1]["event_id"])
        self.assertRegex(page["stream_id"], r"^[a-f0-9]{32}$")

        status, next_page, _ = self.request(
            "GET",
            "/v1/events",
            query=f"after_id={page['next_after_id']}&limit=10&stream_id={page['stream_id']}",
        )
        self.assertEqual(status, "200 OK")
        self.assertTrue(all(event["event_id"] > page["next_after_id"] for event in next_page["events"]))

    def test_authentication_and_invalid_position_are_rejected(self) -> None:
        status, body, _ = self.request("GET", "/v1/events", authorized=False)
        self.assertEqual(status, "401 Unauthorized")
        self.assertEqual(body["error"], "unauthorized")

        self.check_in()
        status, body, _ = self.request(
            "POST",
            "/v1/visitors/V-1/positions",
            {"timestamp_s": 1, "position": [0, float("nan"), 1], "zone_id": "lobby"},
        )
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("valid JSON number", body["error"])
        self.assertNotIn("V-1", self.integrated.last_known_positions)

    def test_check_out_releases_visitor_and_tag(self) -> None:
        self.check_in()
        self.request(
            "POST",
            "/v1/visitors/V-1/badge-events",
            {
                "timestamp_s": 99.0,
                "badge_tag": "TAG-1",
                "reader_location": "lobby-gate",
                "reader_position": [0.0, 0.0],
            },
        )
        for timestamp in (100.0, 101.0, 102.0):
            self.request(
                "POST",
                "/v1/visitors/V-1/positions",
                {
                    "timestamp_s": timestamp,
                    "position": [0.0, 0.0, 1.5],
                    "zone_id": "lobby",
                },
            )
        self.assertEqual(self.integrated.zone_lock_trackers["V-1"].locked_zone, "lobby")

        status, result, _ = self.request("POST", "/v1/visitors/V-1/check-out")
        self.assertEqual(status, "200 OK")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertNotIn("V-1", self.vms.active_visitors)
        self.assertIsNone(self.integrated.tag_registry.tag_for_guest("V-1"))
        self.assertNotIn("V-1", self.integrated.zone_lock_trackers)
        self.assertIsNone(self.integrated.state_store.get("zone_lock:V-1"))
        self.assertFalse(self.integrated.presence_tracker.is_present("V-1"))
        self.assertNotIn("V-1", self.vms.badge_gps_correlations)
        self.assertNotIn("V-1", self.vms.badge_system.visitor_badge_map)
        status, _, _ = self.request(
            "POST",
            "/v1/visitors/check-in",
            {
                "visitor_id": "V-1",
                "name": "Test Visitor",
                "tag_id": "TAG-2",
                "tag_type": "standard",
                "destinations": ["lobby"],
            },
        )
        self.assertEqual(status, "201 Created")
        self.assertNotIn("V-1", self.integrated.zone_lock_trackers)

    def test_badge_mismatch_is_correlated_and_added_to_event_feed(self) -> None:
        self.check_in()
        status, result, _ = self.request(
            "POST",
            "/v1/visitors/V-1/badge-events",
            {
                "timestamp_s": 103.0,
                "badge_tag": "TAG-1",
                "reader_location": "lobby-gate",
                "reader_position": [0.0, 0.0],
                "gps_position": [600.0, 0.0],
                "event_type": "entry",
            },
        )
        self.assertEqual(status, "200 OK")
        self.assertEqual(result["correlation"], "SPOOFING_ALERT")
        status, page, _ = self.request("GET", "/v1/events", query="after_id=0")
        self.assertEqual(status, "200 OK")
        mismatch = next(event for event in page["events"] if event["event_type"] == "badge_gps_mismatch")
        self.assertEqual(mismatch["severity"], "alert")

    def test_event_page_validation(self) -> None:
        status, body, _ = self.request("GET", "/v1/events", query="after_id=-1")
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("non-negative", body["error"])

    def test_post_retries_are_idempotent_and_key_reuse_is_rejected(self) -> None:
        payload = {
            "visitor_id": "V-1",
            "name": "Test Visitor",
            "tag_id": "TAG-1",
            "tag_type": "standard",
            "destinations": ["lobby"],
        }
        status, first, _ = self.request(
            "POST", "/v1/visitors/check-in", payload, idempotency_key="upstream-event-1"
        )
        self.assertEqual(status, "201 Created")
        status, retry, _ = self.request(
            "POST", "/v1/visitors/check-in", payload, idempotency_key="upstream-event-1"
        )
        self.assertEqual(status, "201 Created")
        self.assertEqual(retry, first)
        self.assertEqual(len(self.vms.active_visitors), 1)

        status, body, _ = self.request(
            "POST",
            "/v1/visitors/check-in",
            {**payload, "name": "Different payload"},
            idempotency_key="upstream-event-1",
        )
        self.assertEqual(status, "409 Conflict")
        self.assertIn("different request", body["error"])


if __name__ == "__main__":
    unittest.main()
