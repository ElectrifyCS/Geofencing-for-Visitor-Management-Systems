"""Small WSGI REST adapter for embedding the geofencing engine in a VMS.

The host application supplies authentication and mounts this WSGI callable
behind its existing authenticated gateway. The adapter does not make access
decisions; it only translates visitor lifecycle and position requests into the
existing integration API and exposes its event log.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import uuid
from collections import OrderedDict
from io import BytesIO
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, Optional, Tuple
from urllib.parse import parse_qs, unquote

from .badge import BadgeEvent
from .integrated import IntegratedVisitorManagement
from .models import Visitor
from .tracking import PositionSample

WSGIEnvironment = Dict[str, Any]
StartResponse = Callable[[str, list[Tuple[str, str]]], None]
MAX_BODY_BYTES = 64 * 1024
MAX_EVENT_PAGE_SIZE = 500
_VISITOR_PATH = re.compile(r"^/v1/visitors/([^/]+)/(positions|badge-events|check-out)$")


class BadRequest(Exception):
    """Raised only for invalid values supplied by an HTTP caller."""


class RestApi:
    """WSGI application that adapts REST requests to an integrated VMS."""

    def __init__(
        self,
        integrated: IntegratedVisitorManagement,
        authorize: Callable[[WSGIEnvironment], bool],
    ) -> None:
        self.integrated = integrated
        self.authorize = authorize
        self._lock = threading.RLock()
        self._idempotency: OrderedDict[str, Tuple[str, str, list[Tuple[str, str]], bytes]] = OrderedDict()
        self.stream_id = uuid.uuid4().hex

    def __call__(self, environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")

        if path == "/health" and method == "GET":
            return self._respond(start_response, "200 OK", {"status": "ok"})

        if not self.authorize(environ):
            return self._respond(start_response, "401 Unauthorized", {"error": "unauthorized"})

        if method == "POST":
            return self._idempotent_post(environ, start_response)
        return self._dispatch(environ, start_response)

    def _dispatch(self, environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")
        try:
            if method == "GET" and path == "/v1/events":
                return self._list_events(environ, start_response)
            if method == "POST" and path == "/v1/visitors/check-in":
                return self._check_in(environ, start_response)

            match = _VISITOR_PATH.fullmatch(path)
            if match and method == "POST":
                visitor_id, action = (unquote(part) for part in match.groups())
                if not visitor_id:
                    return self._respond(start_response, "400 Bad Request", {"error": "visitor_id is required"})
                if action == "positions":
                    return self._position_update(visitor_id, environ, start_response)
                if action == "badge-events":
                    return self._badge_event(visitor_id, environ, start_response)
                return self._check_out(visitor_id, start_response)

            if method not in ("GET", "POST"):
                return self._respond(
                    start_response,
                    "405 Method Not Allowed",
                    {"error": "method not allowed"},
                    headers=[("Allow", "GET, POST")],
                )
            return self._respond(start_response, "404 Not Found", {"error": "not found"})
        except BadRequest as exc:
            return self._respond(start_response, "400 Bad Request", {"error": str(exc)})

    def _idempotent_post(
        self, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterable[bytes]:
        key = environ.get("HTTP_IDEMPOTENCY_KEY", "").strip()
        if not key or len(key) > 128:
            return self._respond(
                start_response,
                "400 Bad Request",
                {"error": "POST requests require an Idempotency-Key of 1 to 128 characters"},
            )
        try:
            content_length = int(environ.get("CONTENT_LENGTH") or "0")
        except (TypeError, ValueError):
            return self._respond(start_response, "400 Bad Request", {"error": "Content-Length must be an integer"})
        if content_length < 0:
            return self._respond(start_response, "400 Bad Request", {"error": "Content-Length must be non-negative"})
        if content_length > MAX_BODY_BYTES:
            return self._respond(
                start_response,
                "413 Payload Too Large",
                {"error": f"request body exceeds {MAX_BODY_BYTES} bytes"},
            )

        body = environ["wsgi.input"].read(content_length)
        environ["wsgi.input"] = BytesIO(body)
        identity = "\n".join(
            (
                environ.get("REQUEST_METHOD", "POST"),
                environ.get("PATH_INFO", ""),
                environ.get("QUERY_STRING", ""),
            )
        ).encode("utf-8") + b"\n" + body
        fingerprint = hashlib.sha256(identity).hexdigest()

        with self._lock:
            cached = self._idempotency.get(key)
            if cached:
                cached_fingerprint, status, headers, response_body = cached
                if cached_fingerprint != fingerprint:
                    return self._respond(
                        start_response,
                        "409 Conflict",
                        {"error": "Idempotency-Key was already used with a different request"},
                    )
                self._idempotency.move_to_end(key)
                start_response(status, headers)
                return [response_body]

            captured: Dict[str, object] = {}

            def capture_start_response(status: str, headers: list[Tuple[str, str]]) -> None:
                captured["status"] = status
                captured["headers"] = headers

            response_body = b"".join(self._dispatch(environ, capture_start_response))
            status = captured.get("status")
            headers = captured.get("headers")
            if not isinstance(status, str) or not isinstance(headers, list):
                raise RuntimeError("REST handler did not produce an HTTP response")
            self._idempotency[key] = (fingerprint, status, headers, response_body)
            if len(self._idempotency) > 10_000:
                self._idempotency.popitem(last=False)
            start_response(status, headers)
            return [response_body]

    def _list_events(self, environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        query = parse_qs(environ.get("QUERY_STRING", ""), strict_parsing=False)
        after_id = self._query_int(query, "after_id", 0)
        limit = self._query_int(query, "limit", 100)
        requested_stream = query.get("stream_id", [None])[-1]
        if after_id < 0:
            raise BadRequest("after_id must be non-negative")
        if not 1 <= limit <= MAX_EVENT_PAGE_SIZE:
            raise BadRequest(f"limit must be between 1 and {MAX_EVENT_PAGE_SIZE}")
        if requested_stream is not None and not re.fullmatch(r"[a-f0-9]{32}", requested_stream):
            raise BadRequest("stream_id must be a 32-character hexadecimal ID")
        if requested_stream is not None and requested_stream != self.stream_id:
            after_id = 0

        with self._lock:
            events = sorted(
                (event for event in self.integrated.event_log.query() if event.event_id > after_id),
                key=lambda event: event.event_id,
            )
            page = events[:limit]
        serialized = [event.to_dict() for event in page]
        next_after_id = page[-1].event_id if page else after_id
        return self._respond(
            start_response,
            "200 OK",
            {"events": serialized, "next_after_id": next_after_id, "stream_id": self.stream_id},
        )

    def _check_in(self, environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        payload = self._read_json(environ)
        visitor_id = self._required_string(payload, "visitor_id")
        name = self._required_string(payload, "name")
        tag_id = self._required_string(payload, "tag_id")
        tag_type = self._required_string(payload, "tag_type")
        if tag_type not in ("standard", "escorted"):
            raise BadRequest("tag_type must be 'standard' or 'escorted'")

        destinations = payload.get("destinations", [])
        if (
            not isinstance(destinations, list)
            or any(not isinstance(zone, str) or not zone.strip() for zone in destinations)
        ):
            raise BadRequest("destinations must be an array of non-empty zone names")

        duration_hours = self._number(payload.get("duration_hours", 8.0), "duration_hours")
        if duration_hours <= 0:
            raise BadRequest("duration_hours must be greater than zero")
        entry_time = payload.get("entry_time")
        if entry_time is None:
            checked_in_at = datetime.now()
        elif isinstance(entry_time, str):
            try:
                checked_in_at = datetime.fromisoformat(entry_time.replace("Z", "+00:00"))
            except ValueError as exc:
                raise BadRequest("entry_time must be an ISO-8601 datetime") from exc
            if checked_in_at.tzinfo is not None:
                checked_in_at = checked_in_at.astimezone().replace(tzinfo=None)
        else:
            raise BadRequest("entry_time must be an ISO-8601 datetime")

        host_id = payload.get("host_id")
        if host_id is not None and (not isinstance(host_id, str) or not host_id.strip()):
            raise BadRequest("host_id must be a non-empty string when supplied")

        with self._lock:
            if visitor_id in self.integrated.vms.active_visitors:
                return self._respond(start_response, "409 Conflict", {"error": "visitor is already checked in"})
            if self.integrated.tag_registry.assignment_for_guest(visitor_id):
                return self._respond(start_response, "409 Conflict", {"error": "visitor already has an assigned tag"})
            try:
                self.integrated.assign_tag(
                    tag_id, visitor_id, checked_in_at.timestamp(), guest_name=name, tag_type=tag_type
                )
            except ValueError as exc:
                return self._respond(start_response, "409 Conflict", {"error": str(exc)})

            visitor = Visitor(
                visitor_id=visitor_id,
                name=name,
                badge_tag=tag_id,
                entry_time=checked_in_at,
                allowed_areas=list(destinations),
            )
            self.integrated.vms.register_visitor(visitor)
            permits = self.integrated.check_in_visitor(
                visitor_id,
                list(destinations),
                checked_in_at,
                duration_hours=duration_hours,
                tag_type=tag_type,
                host_id=host_id,
            )

        return self._respond(
            start_response,
            "201 Created",
            {"visitor_id": visitor_id, "tag_id": tag_id, "permits": permits},
        )

    def _position_update(
        self, visitor_id: str, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterable[bytes]:
        payload = self._read_json(environ)
        raw_position = payload.get("position")
        if (
            not isinstance(raw_position, list)
            or len(raw_position) != 3
        ):
            raise BadRequest("position must be an [x, y, z] array in metres")
        x, y, z = (self._number(value, "position coordinate") for value in raw_position)
        position = (x, y, z)
        timestamp_s = self._timestamp(payload.get("timestamp_s"), "timestamp_s")
        sigma_m = self._number(payload.get("sigma_m", 0.3), "sigma_m")
        if sigma_m <= 0:
            raise BadRequest("sigma_m must be greater than zero")
        badge_risk = self._number(payload.get("badge_risk", 0.0), "badge_risk")
        if not 0 <= badge_risk <= 1:
            raise BadRequest("badge_risk must be between 0 and 1")
        zone_name = payload.get("zone_id")
        if zone_name is not None and (not isinstance(zone_name, str) or not zone_name.strip()):
            raise BadRequest("zone_id must be a non-empty string when supplied")
        host_id = payload.get("host_id")
        if host_id is not None and (not isinstance(host_id, str) or not host_id.strip()):
            raise BadRequest("host_id must be a non-empty string when supplied")

        sample = PositionSample(
            entity_id=visitor_id,
            timestamp_s=timestamp_s,
            position=position,
            sigma_m=sigma_m,
        )
        with self._lock:
            result = self.integrated.update_visitor_position(
                visitor_id,
                sample,
                zone_name=zone_name,
                badge_risk=badge_risk,
                host_id=host_id,
            )
        if result.get("status") != "success":
            return self._respond(start_response, "404 Not Found", {"error": result.get("message", "visitor or zone not found")})
        return self._respond(start_response, "200 OK", result)

    def _check_out(self, visitor_id: str, start_response: StartResponse) -> Iterable[bytes]:
        with self._lock:
            result = self.integrated.check_out_visitor(visitor_id)
            if result.get("status") != "SUCCESS":
                return self._respond(start_response, "404 Not Found", {"error": result.get("message", "visitor not found")})
        return self._respond(start_response, "200 OK", result)

    def _badge_event(
        self, visitor_id: str, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterable[bytes]:
        payload = self._read_json(environ)
        badge_tag = self._required_string(payload, "badge_tag")
        reader_location = self._required_string(payload, "reader_location")
        event_type = self._required_string(payload, "event_type") if payload.get("event_type") else "entry"
        timestamp_s = self._timestamp(payload.get("timestamp_s"), "timestamp_s")
        reader_xy = self._coordinate_pair(payload.get("reader_position"), "reader_position")
        gps_position = payload.get("gps_position")
        gps_xy = self._coordinate_pair(gps_position, "gps_position") if gps_position is not None else None

        with self._lock:
            visitor = self.integrated.vms.active_visitors.get(visitor_id)
            if visitor is None:
                return self._respond(start_response, "404 Not Found", {"error": "visitor is not checked in"})
            if badge_tag != visitor.badge_tag:
                return self._respond(start_response, "409 Conflict", {"error": "badge_tag does not match the visitor's issued tag"})

            badge_event = BadgeEvent(
                timestamp=datetime.fromtimestamp(timestamp_s),
                visitor_id=visitor_id,
                badge_tag=badge_tag,
                reader_location=reader_location,
                reader_position=reader_xy,
                gps_position=gps_xy,
                event_type=event_type,
            )
            result = self.integrated.vms.record_badge_event(visitor_id, badge_event)
            correlation = self.integrated.vms.badge_gps_correlations[visitor_id][-1]
            if correlation.is_anomalous():
                self.integrated.event_log.log(
                    timestamp_s,
                    "badge_gps_mismatch",
                    visitor_id,
                    correlation.alert_reason or correlation.correlation_status,
                    source_module="badge",
                )
        return self._respond(start_response, "200 OK", result)

    def _read_json(self, environ: WSGIEnvironment) -> Dict:
        raw_length = environ.get("CONTENT_LENGTH", "")
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as exc:
            raise BadRequest("Content-Length must be a valid integer") from exc
        if length <= 0:
            raise BadRequest("request body is required")
        if length > MAX_BODY_BYTES:
            raise BadRequest(f"request body exceeds {MAX_BODY_BYTES} bytes")
        body = environ["wsgi.input"].read(length)
        try:
            payload = json.loads(body, parse_constant=self._reject_json_constant)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise BadRequest("request body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise BadRequest("request body must be a JSON object")
        return payload

    @staticmethod
    def _required_string(payload: Dict, key: str) -> str:
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            raise BadRequest(f"{key} must be a non-empty string")
        return value.strip()

    @classmethod
    def _coordinate_pair(cls, value: object, key: str) -> Tuple[float, float]:
        if not isinstance(value, list) or len(value) != 2:
            raise BadRequest(f"{key} must be an [x, y] array in metres")
        x, y = (cls._number(coordinate, f"{key} coordinate") for coordinate in value)
        return x, y

    @staticmethod
    def _number(value: object, key: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise BadRequest(f"{key} must be a finite number")
        try:
            number = float(value)
        except OverflowError as exc:
            raise BadRequest(f"{key} must be a finite number") from exc
        if not math.isfinite(number):
            raise BadRequest(f"{key} must be a finite number")
        return number

    @classmethod
    def _timestamp(cls, value: object, key: str) -> float:
        timestamp_s = cls._number(value, key)
        try:
            datetime.fromtimestamp(timestamp_s)
        except (OverflowError, OSError, ValueError) as exc:
            raise BadRequest(f"{key} is outside the supported timestamp range") from exc
        return timestamp_s

    @staticmethod
    def _reject_json_constant(value: str) -> None:
        raise BadRequest(f"{value} is not a valid JSON number")

    @classmethod
    def _query_int(cls, query: Dict[str, list], key: str, default: int) -> int:
        raw_values = query.get(key)
        if not raw_values:
            return default
        try:
            return int(raw_values[-1])
        except ValueError as exc:
            raise BadRequest(f"{key} must be an integer") from exc

    @staticmethod
    def _respond(
        start_response: StartResponse,
        status: str,
        body: Dict,
        headers: Optional[list[Tuple[str, str]]] = None,
    ) -> list[bytes]:
        encoded = json.dumps(body, separators=(",", ":"), default=RestApi._json_default).encode("utf-8")
        response_headers = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(encoded))),
            ("Cache-Control", "no-store"),
        ]
        if headers:
            response_headers.extend(headers)
        start_response(status, response_headers)
        return [encoded]

    @staticmethod
    def _json_default(value: object) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        if hasattr(value, "value"):
            return str(value.value)
        raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def create_app(
    integrated: IntegratedVisitorManagement,
    authorize: Callable[[WSGIEnvironment], bool],
) -> RestApi:
    """Create the WSGI app; pass the host VMS's authentication policy."""
    return RestApi(integrated, authorize)
