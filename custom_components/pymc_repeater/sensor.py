"""Sensor platform for openHop Repeater."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, PERCENTAGE, UnitOfInformation, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .monitoring import finite_number, measurement_class, reading_usable
from .api import get_repeater_name_from_stats
from .const import (
    CONF_DATA_SIZE_UNIT,
    CONF_UPTIME_UNIT,
    DEFAULT_DATA_SIZE_UNIT,
    DEFAULT_UPTIME_UNIT,
    DOMAIN,
    MANUFACTURER,
    MODEL,
)


def _nested(data: dict[str, Any], *keys: str) -> Any:
    value: Any = data
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _parse_datetime(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _packet_drop_rate(data: dict[str, Any]) -> float | None:
    total = _nested(data, "packet_stats", "total_packets")
    dropped = _nested(data, "packet_stats", "dropped_packets")
    if not total:
        return 0.0
    if dropped is None:
        return None
    return round((float(dropped) / float(total)) * 100, 1)


def _mqtt_connected_count(data: dict[str, Any]) -> int:
    brokers = _nested(data, "mqtt_status", "brokers") or []
    return sum(1 for broker in brokers if _nested(broker, "status", "connected"))


def _mqtt_neighbors_status(data: dict[str, Any]) -> dict[str, Any]:
    status = _nested(data, "mqtt_status", "neighbors") or {}
    return status if isinstance(status, dict) else {}


def _radio_status(data: dict[str, Any]) -> str | None:
    """Return only known aggregate runtime states, never inferred RF health."""
    stats = _nested(data, "stats")
    if not isinstance(stats, dict) or stats.get("error") or stats.get("success") is False:
        return None
    status = stats.get("radio_status")
    return status if isinstance(status, str) and status in ("ok", "degraded", "disabled") else None


def _radio_error(data: dict[str, Any]) -> bool | None:
    """Expose presence only: backend exception text can contain private data."""
    stats = _nested(data, "stats")
    if not isinstance(stats, dict) or stats.get("error") or stats.get("success") is False:
        return None
    error = stats.get("radio_error")
    if isinstance(error, str) and error.strip():
        return True
    # get_stats omits radio_error when clear. Without a known runtime state,
    # omission is not evidence of health (older backends omit both fields).
    if error is None or isinstance(error, str):
        return False if _radio_status(data) is not None else None
    return None


def _radio_problem(data: dict[str, Any]) -> bool | None:
    """Disabled/degraded or an explicit aggregate error is a radio problem."""
    status = _radio_status(data)
    error = _radio_error(data)
    if status in ("degraded", "disabled") or error is True:
        return True
    return False if status == "ok" and error is False else None


def _radio_stack(data: dict[str, Any]) -> dict[str, Any]:
    stack = _nested(data, "stats", "radio_stack") or {}
    return stack if isinstance(stack, dict) else {}


def _configured_radio_ids(data: dict[str, Any]) -> list[str]:
    radio_ids = _radio_stack(data).get("radio_ids") or []
    return [str(radio_id) for radio_id in radio_ids] if isinstance(radio_ids, list) else []


def _update_channel_options(data: dict[str, Any]) -> list[str]:
    current = _nested(data, "update_status", "channel") or _nested(
        data, "update_channels", "current_channel"
    )
    options = ["main", "dev"]
    if isinstance(current, str) and current and current not in options:
        return [current, *options]
    return options


def _gps_position_attrs(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "gps_position": _nested(data, "gps", "gps_position"),
        "manual_position": _nested(data, "gps", "manual_position"),
        "position_source": _nested(data, "gps", "position_meta", "source"),
        "position_source_label": _nested(data, "gps", "position_meta", "source_label"),
        "position_policy": _nested(data, "gps", "position_meta", "policy"),
        "manual_config_available": _nested(
            data, "gps", "position_meta", "manual_config_available"
        ),
        "gps_fix_valid": _nested(data, "gps", "position_meta", "gps_fix_valid"),
    }


def _transport_key_count(data: dict[str, Any]) -> int:
    keys = data.get("transport_keys") or []
    return len(keys) if isinstance(keys, list) else 0


def _transport_key_names(data: dict[str, Any]) -> list[str]:
    keys = data.get("transport_keys") or []
    names: list[str] = []
    if not isinstance(keys, list):
        return names
    for key in keys:
        if not isinstance(key, dict):
            continue
        raw_name = str(key.get("name") or "").strip()
        if not raw_name:
            continue
        display_name = raw_name[1:] if raw_name.startswith("#") else raw_name
        if display_name and display_name not in names:
            names.append(display_name)
    return names


def _default_region(data: dict[str, Any]) -> str | None:
    configured = _nested(data, "default_region", "default_region")
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    stats_region = _nested(data, "stats", "config", "mesh", "default_region")
    if isinstance(stats_region, str) and stats_region.strip():
        return stats_region.strip()
    return None


def _lbt_summary(data: dict[str, Any]) -> dict[str, Any]:
    summary = _nested(data, "lbt_diagnostics", "summary") or {}
    return summary if isinstance(summary, dict) else {}


def _packet_type_totals(data: dict[str, Any]) -> dict[str, Any]:
    stats = data.get("packet_type_stats") or {}
    totals = stats.get("packet_type_totals") if isinstance(stats, dict) else None
    return totals if isinstance(totals, dict) else {}


def _packet_type_count(data: dict[str, Any]) -> int:
    return len(_packet_type_totals(data))


def _neighbor_links(data: dict[str, Any]) -> list[dict[str, Any]]:
    links = _nested(data, "neighbor_links", "links") or []
    return links if isinstance(links, list) else []


def _active_neighbor_link_count(data: dict[str, Any]) -> int:
    return sum(
        1
        for link in _neighbor_links(data)
        if isinstance(link, dict) and link.get("active")
    )


def _room_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    payload = data.get("room_stats") or {}
    rooms = payload.get("rooms") if isinstance(payload, dict) else None
    return rooms if isinstance(rooms, list) else []


def _companion_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    payload = data.get("companions") or []
    return payload if isinstance(payload, list) else []


def _external_sensor_readings(data: dict[str, Any]) -> list[dict[str, Any]]:
    readings = _nested(data, "stats", "sensors", "readings") or []
    return readings if isinstance(readings, list) else []


def _external_sensor_identity(reading: dict[str, Any]) -> str:
    name = str(reading.get("name") or "sensor")
    sensor_type = str(reading.get("type") or "sensor")
    # Preserve existing Home Assistant unique IDs across the Repeater plug-in rename.
    if sensor_type == "openhop_modem":
        sensor_type = "pymc_modem"
    return slugify(f"{name}_{sensor_type}") or "sensor"


def _external_sensor_payload(reading: dict[str, Any]) -> dict[str, Any]:
    """Return a normalized copy while preserving original sensor fields."""
    raw_payload = reading.get("data") or {}
    if not isinstance(raw_payload, dict):
        return {}
    payload = dict(raw_payload)
    if "battery_percent" not in payload and "battery_percentage" in payload:
        payload["battery_percent"] = payload["battery_percentage"]
    return payload


def _external_sensor_data_items(data: dict[str, Any]) -> list[tuple[dict[str, Any], str, Any]]:
    items: list[tuple[dict[str, Any], str, Any]] = []
    for reading in _external_sensor_readings(data):
        if not isinstance(reading, dict):
            continue
        payload = _external_sensor_payload(reading)
        for key, value in payload.items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                items.append((reading, str(key), value))
    return items


def _normalize_external_sensor_value(value: Any, *, has_unit: bool) -> Any:
    """Coerce measurement strings and reject invalid measurement states."""
    if not has_unit:
        return value
    return finite_number(value)


def _external_sensor_ok_count(data: dict[str, Any]) -> int:
    return sum(1 for reading in _external_sensor_readings(data) if reading.get("ok"))


def _running_companion_bridges(data: dict[str, Any]) -> int:
    return sum(1 for item in _companion_items(data) if item.get("is_running"))


def _convert_uptime(seconds: float | int | None, unit: str) -> float | int | None:
    if seconds is None:
        return None
    value = float(seconds)
    if unit == "seconds":
        return round(value, 0)
    if unit == "minutes":
        return round(value / 60, 2)
    if unit == "hours":
        return round(value / 3600, 2)
    if unit == "days":
        return round(value / 86400, 2)
    return round(value / 3600, 2)


DATA_SIZE_SENSOR_KEYS = {
    "database_size",
    "rrd_size",
    "memory_used",
    "network_bytes_sent",
    "network_bytes_recv",
}


def _convert_data_size(value_bytes: float | int | None, unit: str) -> float | int | None:
    if value_bytes is None:
        return None
    value = float(value_bytes)
    if unit == "bytes":
        return round(value, 0)
    if unit == "kibibytes":
        return round(value / 1024, 2)
    if unit == "mebibytes":
        return round(value / (1024 * 1024), 2)
    if unit == "gibibytes":
        return round(value / (1024 * 1024 * 1024), 3)
    return round(value / (1024 * 1024), 2)


@dataclass(frozen=True, kw_only=True)
class PyMCSensorDescription(SensorEntityDescription):
    """Describes an openHop sensor."""

    value_fn: Callable[[dict[str, Any]], Any]
    attrs_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None


SENSORS: tuple[PyMCSensorDescription, ...] = (
    PyMCSensorDescription(
        key="mcp_status",
        translation_key="mcp_status",
        name="MCP status",
        icon="mdi:server-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "stats", "mcp", "state"),
    ),
    PyMCSensorDescription(
        key="mcp_reason",
        translation_key="mcp_reason",
        name="MCP reason",
        icon="mdi:information-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "stats", "mcp", "reason"),
    ),
    PyMCSensorDescription(
        key="requested_tx_power",
        translation_key="requested_tx_power",
        name="Requested TX power",
        icon="mdi:transmission-tower",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="dBm",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: finite_number(_nested(data, "stats", "config", "radio", "tx_power")),
    ),
    PyMCSensorDescription(
        key="modem_tx_power",
        translation_key="modem_tx_power",
        name="Modem TX power",
        icon="mdi:transmission-tower",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="dBm",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: finite_number(_nested(data, "stats", "config", "radio", "tx_power_actual")),
    ),
    # Aggregate engine counters restart at zero with the Repeater process.
    PyMCSensorDescription(
        key="recv_flood_count",
        translation_key="recv_flood_count",
        name="Flood packets received",
        icon="mdi:download-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="packets",
        value_fn=lambda data: _nested(data, "stats", "recv_flood_count"),
    ),
    PyMCSensorDescription(
        key="recv_direct_count",
        translation_key="recv_direct_count",
        name="Direct packets received",
        icon="mdi:download-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="packets",
        value_fn=lambda data: _nested(data, "stats", "recv_direct_count"),
    ),
    PyMCSensorDescription(
        key="sent_flood_count",
        translation_key="sent_flood_count",
        name="Flood packets transmitted",
        icon="mdi:upload-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="packets",
        value_fn=lambda data: _nested(data, "stats", "sent_flood_count"),
    ),
    PyMCSensorDescription(
        key="sent_direct_count",
        translation_key="sent_direct_count",
        name="Direct packets transmitted",
        icon="mdi:upload-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="packets",
        value_fn=lambda data: _nested(data, "stats", "sent_direct_count"),
    ),
    PyMCSensorDescription(
        key="flood_dup_count",
        translation_key="flood_dup_count",
        name="Flood duplicates",
        icon="mdi:content-duplicate",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="packets",
        value_fn=lambda data: _nested(data, "stats", "flood_dup_count"),
    ),
    PyMCSensorDescription(
        key="direct_dup_count",
        translation_key="direct_dup_count",
        name="Direct duplicates",
        icon="mdi:content-duplicate",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="packets",
        value_fn=lambda data: _nested(data, "stats", "direct_dup_count"),
    ),
    PyMCSensorDescription(
        key="repeater_version",
        translation_key="repeater_version",
        name="Repeater version",
        icon="mdi:information-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "stats", "version"),
        attrs_fn=lambda data: {
            "core_version": _nested(data, "stats", "core_version"),
            "image_name": _nested(data, "stats", "image_name"),
            "image_version": _nested(data, "stats", "image_version"),
            "node_name": get_repeater_name_from_stats(_nested(data, "stats") or {}),
        },
    ),
    PyMCSensorDescription(
        key="radio_status",
        translation_key="radio_status",
        name="Radio status",
        icon="mdi:radio-tower",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENUM,
        options=["ok", "degraded", "disabled"],
        value_fn=_radio_status,
        attrs_fn=lambda data: {"radio_error": _radio_error(data)},
    ),
    PyMCSensorDescription(
        key="radio_stack_mode",
        translation_key="radio_stack_mode",
        name="Radio stack mode",
        icon="mdi:radio-tower",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _radio_stack(data).get("mode"),
        attrs_fn=lambda data: {
            "radio_ids": _configured_radio_ids(data),
            "default_radio": _radio_stack(data).get("default_radio"),
            "tx_mode": _radio_stack(data).get("tx_mode"),
            "fabric": _radio_stack(data).get("fabric"),
        },
    ),
    PyMCSensorDescription(
        key="configured_radio_count",
        translation_key="configured_radio_count",
        name="Configured radio count",
        icon="mdi:counter",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: len(_configured_radio_ids(data)),
    ),
    PyMCSensorDescription(
        key="update_latest_version",
        name="Update latest version",
        icon="mdi:update",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "update_status", "latest_version"),
        attrs_fn=lambda data: {
            "current_version": _nested(data, "update_status", "current_version"),
            "has_update": _nested(data, "update_status", "has_update"),
            "channel": _nested(data, "update_status", "channel"),
            "state": _nested(data, "update_status", "state"),
            "last_checked": _nested(data, "update_status", "last_checked"),
            "error": _nested(data, "update_status", "error"),
            "rate_limit_until": _nested(data, "update_status", "rate_limit_until"),
        },
    ),
    PyMCSensorDescription(
        key="update_channel",
        name="Update channel",
        icon="mdi:source-branch",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "update_status", "channel")
        or _nested(data, "update_channels", "current_channel"),
        attrs_fn=lambda data: {
            "available_channels": _update_channel_options(data),
        },
    ),
    PyMCSensorDescription(
        key="update_state",
        name="Update state",
        icon="mdi:progress-clock",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "update_status", "state"),
        attrs_fn=lambda data: {
            "error": _nested(data, "update_status", "error"),
            "last_checked": _nested(data, "update_status", "last_checked"),
        },
    ),
    PyMCSensorDescription(
        key="gps_state",
        name="GPS state",
        icon="mdi:crosshairs-gps",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "gps", "status", "state"),
        attrs_fn=lambda data: {
            "enabled": _nested(data, "gps", "enabled"),
            "running": _nested(data, "gps", "running"),
            "fix_valid": _nested(data, "gps", "status", "fix_valid"),
            "stale": _nested(data, "gps", "status", "stale"),
            "age_seconds": _nested(data, "gps", "status", "age_seconds"),
            "last_update": _nested(data, "gps", "status", "last_update"),
            "last_error": _nested(data, "gps", "status", "last_error"),
            "source": _nested(data, "gps", "source"),
            "time_sync_state": _nested(data, "gps", "time_sync", "state"),
            **_gps_position_attrs(data),
        },
    ),
    PyMCSensorDescription(
        key="gps_position_source",
        name="GPS position source",
        icon="mdi:crosshairs-question",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "gps", "position_meta", "source_label")
        or _nested(data, "gps", "position_meta", "source"),
        attrs_fn=_gps_position_attrs,
    ),
    PyMCSensorDescription(
        key="gps_quality",
        name="GPS quality",
        icon="mdi:satellite-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "gps", "fix", "quality_label")
        or _nested(data, "gps", "fix", "status"),
        attrs_fn=lambda data: {
            "quality_code": _nested(data, "gps", "fix", "quality"),
            "gsa_fix_type": _nested(data, "gps", "fix", "gsa_fix_type"),
            "gsa_fix_type_label": _nested(data, "gps", "fix", "gsa_fix_type_label"),
        },
    ),
    PyMCSensorDescription(
        key="gps_latitude",
        name="GPS latitude",
        icon="mdi:latitude",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "position", "latitude"),
        attrs_fn=_gps_position_attrs,
    ),
    PyMCSensorDescription(
        key="gps_longitude",
        name="GPS longitude",
        icon="mdi:longitude",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "position", "longitude"),
        attrs_fn=_gps_position_attrs,
    ),
    PyMCSensorDescription(
        key="gps_altitude",
        name="GPS altitude",
        icon="mdi:image-filter-hdr",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="m",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "position", "altitude_m"),
    ),
    PyMCSensorDescription(
        key="gps_geoid_separation",
        name="GPS geoid separation",
        icon="mdi:image-filter-center-focus",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="m",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "position", "geoid_separation_m"),
    ),
    PyMCSensorDescription(
        key="gps_speed",
        name="GPS speed",
        icon="mdi:speedometer",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="km/h",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "motion", "speed_kmh"),
        attrs_fn=lambda data: {
            "speed_knots": _nested(data, "gps", "motion", "speed_knots"),
            "course_degrees": _nested(data, "gps", "motion", "course_degrees"),
            "magnetic_variation_degrees": _nested(
                data, "gps", "motion", "magnetic_variation_degrees"
            ),
        },
    ),
    PyMCSensorDescription(
        key="gps_course",
        name="GPS course",
        icon="mdi:compass-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="°",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "motion", "course_degrees"),
        attrs_fn=lambda data: {
            "magnetic_variation_degrees": _nested(
                data, "gps", "motion", "magnetic_variation_degrees"
            ),
        },
    ),
    PyMCSensorDescription(
        key="gps_magnetic_variation",
        name="GPS magnetic variation",
        icon="mdi:compass-rose",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="°",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(
            data, "gps", "motion", "magnetic_variation_degrees"
        ),
    ),
    PyMCSensorDescription(
        key="gps_hdop",
        name="GPS HDOP",
        icon="mdi:map-marker-radius",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "accuracy", "hdop"),
        attrs_fn=lambda data: {
            "pdop": _nested(data, "gps", "accuracy", "pdop"),
            "vdop": _nested(data, "gps", "accuracy", "vdop"),
        },
    ),
    PyMCSensorDescription(
        key="gps_pdop",
        name="GPS PDOP",
        icon="mdi:map-marker-distance",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "accuracy", "pdop"),
    ),
    PyMCSensorDescription(
        key="gps_vdop",
        name="GPS VDOP",
        icon="mdi:axis-z-arrow",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "accuracy", "vdop"),
    ),
    PyMCSensorDescription(
        key="gps_datetime_utc",
        name="GPS UTC time",
        icon="mdi:clock-time-eight-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: _parse_datetime(_nested(data, "gps", "time", "datetime_utc")),
        attrs_fn=lambda data: {
            "utc_time": _nested(data, "gps", "time", "utc_time"),
            "date": _nested(data, "gps", "time", "date"),
        },
    ),
    PyMCSensorDescription(
        key="gps_time_sync_state",
        name="GPS time sync state",
        icon="mdi:clock-sync-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "gps", "time_sync", "state"),
        attrs_fn=lambda data: {
            "enabled": _nested(data, "gps", "time_sync", "enabled"),
            "last_attempt": _nested(data, "gps", "time_sync", "last_attempt"),
            "last_success": _nested(data, "gps", "time_sync", "last_success"),
            "last_error": _nested(data, "gps", "time_sync", "last_error"),
            "last_gps_time": _nested(data, "gps", "time_sync", "last_gps_time"),
            "last_offset_seconds": _nested(
                data, "gps", "time_sync", "last_offset_seconds"
            ),
        },
    ),
    PyMCSensorDescription(
        key="gps_location_update_state",
        name="GPS location update state",
        icon="mdi:map-marker-path",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "gps", "location_update", "state"),
        attrs_fn=lambda data: {
            "enabled": _nested(data, "gps", "location_update", "enabled"),
            "last_attempt": _nested(data, "gps", "location_update", "last_attempt"),
            "last_success": _nested(data, "gps", "location_update", "last_success"),
            "last_error": _nested(data, "gps", "location_update", "last_error"),
            "last_latitude": _nested(data, "gps", "location_update", "last_latitude"),
            "last_longitude": _nested(data, "gps", "location_update", "last_longitude"),
            "interval_seconds": _nested(data, "gps", "location_update", "interval_seconds"),
        },
    ),
    PyMCSensorDescription(
        key="gps_checksum_valid_count",
        name="GPS valid checksums",
        icon="mdi:check-decagram-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "nmea", "valid_checksum_count"),
        attrs_fn=lambda data: {
            "invalid_checksum_count": _nested(
                data, "gps", "nmea", "invalid_checksum_count"
            ),
            "missing_checksum_count": _nested(
                data, "gps", "nmea", "missing_checksum_count"
            ),
        },
    ),
    PyMCSensorDescription(
        key="gps_last_sentence_type",
        name="GPS last sentence type",
        icon="mdi:message-text-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "gps", "nmea", "last_sentence_type"),
        attrs_fn=lambda data: {
            "last_talker": _nested(data, "gps", "nmea", "last_talker"),
            "last_sentence": _nested(data, "gps", "nmea", "last_sentence"),
            "seen_sentence_types": _nested(data, "gps", "nmea", "seen_sentence_types"),
            "sentence_counters": _nested(data, "gps", "nmea", "sentence_counters"),
            "recent_sentences": _nested(data, "gps", "nmea", "recent_sentences"),
            "raw_attributes": _nested(data, "gps", "raw_attributes"),
        },
    ),
    PyMCSensorDescription(
        key="gps_satellites_used",
        name="GPS satellites used",
        icon="mdi:satellite-uplink",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "satellites", "used_count"),
        attrs_fn=lambda data: {
            "used_prns": _nested(data, "gps", "satellites", "used_prns"),
        },
    ),
    PyMCSensorDescription(
        key="gps_satellites_in_view",
        name="GPS satellites in view",
        icon="mdi:satellite-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "gps", "satellites", "in_view_count"),
        attrs_fn=lambda data: {
            "snr_min": _nested(data, "gps", "satellites", "snr", "min"),
            "snr_max": _nested(data, "gps", "satellites", "snr", "max"),
            "snr_avg": _nested(data, "gps", "satellites", "snr", "avg"),
            "in_view": _nested(data, "gps", "satellites", "in_view"),
        },
    ),
    PyMCSensorDescription(
        key="packets_24h",
        translation_key="packets_24h",
        name="Packets (24h)",
        icon="mdi:radio-tower",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats", "total_packets"),
        attrs_fn=lambda data: {
            "packet_types": _nested(data, "packet_stats", "packet_types"),
            "drop_reasons": _nested(data, "packet_stats", "drop_reasons"),
            "route_totals": _nested(data, "route_stats", "route_totals"),
        },
    ),
    PyMCSensorDescription(
        key="transmitted_packets_24h",
        translation_key="transmitted_packets_24h",
        name="Transmitted packets (24h)",
        icon="mdi:send",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats", "transmitted_packets"),
    ),
    PyMCSensorDescription(
        key="dropped_packets_24h",
        translation_key="dropped_packets_24h",
        name="Dropped packets (24h)",
        icon="mdi:delete-alert-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats", "dropped_packets"),
    ),
    PyMCSensorDescription(
        key="packet_drop_rate_24h",
        translation_key="packet_drop_rate_24h",
        name="Packet drop rate (24h)",
        icon="mdi:percent",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_packet_drop_rate,
    ),
    PyMCSensorDescription(
        key="avg_rssi_24h",
        translation_key="avg_rssi_24h",
        name="Average RSSI (24h)",
        icon="mdi:signal",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="dBm",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats", "avg_rssi"),
    ),
    PyMCSensorDescription(
        key="avg_snr_24h",
        translation_key="avg_snr_24h",
        name="Average SNR (24h)",
        icon="mdi:waves",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="dB",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats", "avg_snr"),
    ),
    PyMCSensorDescription(
        key="avg_tx_delay_24h",
        translation_key="avg_tx_delay_24h",
        name="Average TX delay (24h)",
        icon="mdi:timer-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats", "avg_tx_delay"),
    ),
    PyMCSensorDescription(
        key="avg_score_24h",
        translation_key="avg_score_24h",
        name="Average score (24h)",
        icon="mdi:chart-line",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats", "avg_score"),
    ),
    PyMCSensorDescription(
        key="avg_payload_length_24h",
        translation_key="avg_payload_length_24h",
        name="Average payload length (24h)",
        icon="mdi:package-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats", "avg_payload_length"),
    ),
    PyMCSensorDescription(
        key="avg_noise_floor_24h",
        translation_key="avg_noise_floor_24h",
        name="Average noise floor (24h)",
        icon="mdi:chart-bell-curve",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="dBm",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "noise_floor_stats", "avg_noise_floor"),
        attrs_fn=lambda data: {
            "measurement_count": _nested(data, "noise_floor_stats", "measurement_count"),
            "min_noise_floor": _nested(data, "noise_floor_stats", "min_noise_floor"),
            "max_noise_floor": _nested(data, "noise_floor_stats", "max_noise_floor"),
        },
    ),
    PyMCSensorDescription(
        key="current_noise_floor",
        translation_key="current_noise_floor",
        name="Current noise floor",
        icon="mdi:waveform",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="dBm",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "stats", "noise_floor_dbm"),
    ),
    PyMCSensorDescription(
        key="crc_errors_24h",
        translation_key="crc_errors_24h",
        name="CRC errors (24h)",
        icon="mdi:alert-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "crc_error_count", "crc_error_count"),
    ),
    PyMCSensorDescription(
        key="mqtt_connected_brokers",
        translation_key="mqtt_connected_brokers",
        name="Connected MQTT brokers",
        icon="mdi:lan-connect",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_mqtt_connected_count,
        attrs_fn=lambda data: {
            "handler_active": _nested(data, "mqtt_status", "handler_active"),
            "brokers": _nested(data, "mqtt_status", "brokers"),
        },
    ),
    # Aggregate session snapshots can fall when one broker is recreated or
    # removed. MEASUREMENT deliberately avoids misleading lifetime totals.
    PyMCSensorDescription(
        key="mqtt_sent_messages",
        translation_key="mqtt_sent_messages",
        name="MQTT session messages sent",
        icon="mdi:message-arrow-right-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="messages",
        value_fn=lambda data: _nested(data, "mqtt_status", "sent", "messages"),
    ),
    PyMCSensorDescription(
        key="mqtt_sent_payload_bytes",
        translation_key="mqtt_sent_payload_bytes",
        name="MQTT session payload sent",
        icon="mdi:upload-network-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        value_fn=lambda data: _nested(data, "mqtt_status", "sent", "payload_bytes"),
    ),
    PyMCSensorDescription(
        key="mqtt_neighbors_phase",
        translation_key="mqtt_neighbors_phase",
        name="MQTT neighbors phase",
        icon="mdi:access-point-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _mqtt_neighbors_status(data).get("phase"),
        attrs_fn=lambda data: {
            "seconds_until_next": _mqtt_neighbors_status(data).get("secs_until_next"),
            "last_result": _mqtt_neighbors_status(data).get("last_result"),
            "last_publish_at": _mqtt_neighbors_status(data).get("last_publish_at"),
            "interval_hours": _mqtt_neighbors_status(data).get("interval_hours"),
        },
    ),
    PyMCSensorDescription(
        key="running_companion_bridges",
        name="Running companion bridges",
        icon="mdi:account-link",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_running_companion_bridges,
        attrs_fn=lambda data: {"companions": _companion_items(data)},
    ),
    PyMCSensorDescription(
        key="external_sensors_loaded",
        name="External sensors loaded",
        icon="mdi:chip",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "stats", "sensors", "loaded"),
        attrs_fn=lambda data: {
            "enabled": _nested(data, "stats", "sensors", "enabled"),
            "configured": _nested(data, "stats", "sensors", "configured"),
            "running": _nested(data, "stats", "sensors", "running"),
            "poll_interval_seconds": _nested(
                data, "stats", "sensors", "poll_interval_seconds"
            ),
        },
    ),
    PyMCSensorDescription(
        key="external_sensor_readings_ok",
        name="External sensor readings OK",
        icon="mdi:check-network-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_external_sensor_ok_count,
        attrs_fn=lambda data: {"readings": _external_sensor_readings(data)},
    ),
    PyMCSensorDescription(
        key="room_servers",
        name="Room servers",
        icon="mdi:chat-processing-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "room_stats", "total_rooms") or len(_room_items(data)),
        attrs_fn=lambda data: {"rooms": _room_items(data)},
    ),
    PyMCSensorDescription(
        key="rx_per_hour",
        translation_key="rx_per_hour",
        name="Packets received per hour",
        icon="mdi:download-network-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats_1h", "total_packets")
        or _nested(data, "stats", "rx_per_hour"),
        attrs_fn=lambda data: {
            "source": "packet_stats_1h"
            if _nested(data, "packet_stats_1h", "total_packets") is not None
            else "stats",
            "legacy_stats_rx_per_hour": _nested(data, "stats", "rx_per_hour"),
        },
    ),
    PyMCSensorDescription(
        key="forwarded_per_hour",
        translation_key="forwarded_per_hour",
        name="Packets forwarded per hour",
        icon="mdi:upload-network-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "packet_stats_1h", "transmitted_packets")
        or _nested(data, "stats", "forwarded_per_hour"),
        attrs_fn=lambda data: {
            "source": "packet_stats_1h"
            if _nested(data, "packet_stats_1h", "transmitted_packets") is not None
            else "stats",
            "legacy_stats_forwarded_per_hour": _nested(
                data, "stats", "forwarded_per_hour"
            ),
        },
    ),
    PyMCSensorDescription(
        key="radio_utilization",
        translation_key="radio_utilization",
        name="Radio utilization",
        icon="mdi:chart-arc",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "stats", "utilization_percent"),
    ),
    PyMCSensorDescription(
        key="current_airtime",
        translation_key="current_airtime",
        name="Current airtime",
        icon="mdi:timer-sand",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "stats", "current_airtime_ms"),
    ),
    PyMCSensorDescription(
        key="acl_total_clients",
        translation_key="acl_total_clients",
        name="ACL clients",
        icon="mdi:account-multiple-check-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "acl_stats", "total_clients"),
        attrs_fn=lambda data: {
            "admin_clients": _nested(data, "acl_stats", "admin_clients"),
            "guest_clients": _nested(data, "acl_stats", "guest_clients"),
            "total_identities": _nested(data, "acl_stats", "total_identities"),
            "by_identity_type": _nested(data, "acl_stats", "by_identity_type"),
        },
    ),
    PyMCSensorDescription(
        key="acl_authenticated_clients",
        translation_key="acl_authenticated_clients",
        name="Authenticated clients",
        icon="mdi:account-check-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "acl_info", "total_authenticated_clients"),
        attrs_fn=lambda data: {
            "acls": _nested(data, "acl_info", "acls"),
        },
    ),
    PyMCSensorDescription(
        key="identities_registered",
        translation_key="identities_registered",
        name="Registered identities",
        icon="mdi:badge-account-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "identities", "total_registered"),
        attrs_fn=lambda data: {
            "total_configured": _nested(data, "identities", "total_configured"),
            "total_configured_companions": _nested(
                data, "identities", "total_configured_companions"
            ),
        },
    ),
    PyMCSensorDescription(
        key="configured_companions",
        translation_key="configured_companions",
        name="Configured companions",
        icon="mdi:account-group-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "identities", "total_configured_companions"),
        attrs_fn=lambda data: {
            "configured_companions": _nested(data, "identities", "configured_companions"),
        },
    ),
    PyMCSensorDescription(
        key="database_size",
        translation_key="database_size",
        name="Database size",
        icon="mdi:database",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "db_stats", "database_size_bytes"),
        attrs_fn=lambda data: {
            "rrd_size_bytes": _nested(data, "db_stats", "rrd_size_bytes"),
            "tables": _nested(data, "db_stats", "tables"),
        },
    ),
    PyMCSensorDescription(
        key="rrd_size",
        translation_key="rrd_size",
        name="Metrics history size",
        icon="mdi:database-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "db_stats", "rrd_size_bytes"),
    ),
    PyMCSensorDescription(
        key="metrics_data_source",
        name="Metrics data source",
        icon="mdi:database-sync-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "db_stats", "metrics_data_source"),
        attrs_fn=lambda data: {
            "rrd_enabled": _nested(data, "db_stats", "rrd_enabled"),
            "rrd_available": _nested(data, "db_stats", "rrd_available"),
        },
    ),
    PyMCSensorDescription(
        key="plugins_installed",
        translation_key="plugins_installed",
        name="Installed plugins",
        icon="mdi:puzzle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "plugin_summary", "installed"),
    ),
    PyMCSensorDescription(
        key="plugins_enabled",
        translation_key="plugins_enabled",
        name="Enabled plugins",
        icon="mdi:puzzle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "plugin_summary", "enabled"),
    ),
    PyMCSensorDescription(
        key="plugins_running",
        translation_key="plugins_running",
        name="Running plugins",
        icon="mdi:puzzle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "plugin_summary", "running"),
    ),
    PyMCSensorDescription(
        key="plugins_failed",
        translation_key="plugins_failed",
        name="Failed plugins",
        icon="mdi:puzzle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "plugin_summary", "failed"),
    ),
    PyMCSensorDescription(
        key="neighbor_link_count",
        name="Observed neighbor links",
        icon="mdi:access-point-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "neighbor_links", "count"),
        attrs_fn=lambda data: {
            "active_within_seconds": _nested(
                data, "neighbor_links", "active_within_seconds"
            ),
            "limit": _nested(data, "neighbor_links", "limit"),
        },
    ),
    PyMCSensorDescription(
        key="active_neighbor_link_count",
        name="Active neighbor links",
        icon="mdi:access-point-network-off",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_active_neighbor_link_count,
    ),
    PyMCSensorDescription(
        key="transport_key_count",
        translation_key="transport_key_count",
        name="Transport keys",
        icon="mdi:key-chain",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_transport_key_count,
        attrs_fn=lambda data: {"keys": data.get("transport_keys")},
    ),
    PyMCSensorDescription(
        key="default_region",
        name="Default region",
        icon="mdi:map-marker-radius-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _default_region(data) or "None",
        attrs_fn=lambda data: {"available_regions": _transport_key_names(data)},
    ),
    PyMCSensorDescription(
        key="packet_types_24h",
        name="Packet types (24h)",
        icon="mdi:format-list-bulleted-type",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_packet_type_count,
        attrs_fn=lambda data: {
            "packet_type_totals": _packet_type_totals(data),
            "packet_type_percentages": _nested(data, "packet_type_stats", "packet_type_percentages"),
            "total_packets": _nested(data, "packet_type_stats", "total_packets"),
            "hours": _nested(data, "packet_type_stats", "hours"),
        },
    ),
    PyMCSensorDescription(
        key="lbt_transmissions_24h",
        name="LBT transmissions (24h)",
        icon="mdi:radio-handheld",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _lbt_summary(data).get("total_transmissions"),
        attrs_fn=lambda data: {
            "total_attempts": _lbt_summary(data).get("total_attempts"),
            "attempts_1": _lbt_summary(data).get("attempts_1"),
            "attempts_2": _lbt_summary(data).get("attempts_2"),
            "attempts_3": _lbt_summary(data).get("attempts_3"),
            "attempts_4_plus": _lbt_summary(data).get("attempts_4_plus"),
            "busy_channel_events": _lbt_summary(data).get("busy_channel_events"),
            "severe_attempt_threshold": _lbt_summary(data).get("severe_attempt_threshold"),
            "bucket_seconds": _nested(data, "lbt_diagnostics", "bucket_seconds"),
        },
    ),
    PyMCSensorDescription(
        key="lbt_retry_rate_24h",
        name="LBT retry rate (24h)",
        icon="mdi:repeat-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _lbt_summary(data).get("retry_rate_pct"),
        attrs_fn=lambda data: {
            "retry_packets": _lbt_summary(data).get("retry_packets"),
            "first_attempt_success_rate_pct": _lbt_summary(data).get(
                "first_attempt_success_rate_pct"
            ),
            "worst_bucket": _lbt_summary(data).get("worst_bucket"),
            "correlations": _nested(data, "lbt_diagnostics", "correlations"),
        },
    ),
    PyMCSensorDescription(
        key="lbt_average_attempts_24h",
        name="LBT average attempts (24h)",
        icon="mdi:counter",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _lbt_summary(data).get("avg_attempts"),
        attrs_fn=lambda data: {
            "median_attempts": _lbt_summary(data).get("median_attempts"),
            "p95_attempts": _lbt_summary(data).get("p95_attempts"),
            "max_attempts": _lbt_summary(data).get("max_attempts"),
        },
    ),
    PyMCSensorDescription(
        key="lbt_severe_contention_24h",
        name="LBT severe contention (24h)",
        icon="mdi:alert-octagon-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _lbt_summary(data).get("severe_contention_count"),
        attrs_fn=lambda data: {
            "severe_contention_pct": _lbt_summary(data).get("severe_contention_pct"),
            "attempts_3_plus": _lbt_summary(data).get("attempts_3_plus"),
            "attempts_3_plus_pct": _lbt_summary(data).get("attempts_3_plus_pct"),
            "attempts_4_plus_pct": _lbt_summary(data).get("attempts_4_plus_pct"),
            "packet_types": _nested(data, "lbt_diagnostics", "packet_types"),
        },
    ),
    PyMCSensorDescription(
        key="advert_tier",
        translation_key="advert_tier",
        name="Advert tier",
        icon="mdi:stairs",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _nested(data, "advert_rate_limit_stats", "adaptive", "current_tier"),
        attrs_fn=lambda data: {
            "adaptive": _nested(data, "advert_rate_limit_stats", "adaptive"),
            "metrics": _nested(data, "advert_rate_limit_stats", "metrics"),
            "effective_limits": _nested(data, "advert_rate_limit_stats", "effective_limits"),
        },
    ),
    PyMCSensorDescription(
        key="adverts_allowed",
        translation_key="adverts_allowed",
        name="Adverts allowed",
        icon="mdi:check-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "advert_rate_limit_stats", "stats", "adverts_allowed"),
    ),
    PyMCSensorDescription(
        key="adverts_dropped",
        translation_key="adverts_dropped",
        name="Adverts dropped",
        icon="mdi:cancel",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "advert_rate_limit_stats", "stats", "adverts_dropped"),
    ),
    PyMCSensorDescription(
        key="advert_drop_rate",
        translation_key="advert_drop_rate",
        name="Advert drop rate",
        icon="mdi:percent-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: (
            round(float(_nested(data, "advert_rate_limit_stats", "stats", "drop_rate") or 0) * 100, 2)
        ),
    ),
    PyMCSensorDescription(
        key="advert_tracked_hashes",
        translation_key="advert_tracked_hashes",
        name="Tracked advert hashes",
        icon="mdi:pound-box-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "advert_rate_limit_stats", "dedupe", "tracked_hashes"),
    ),
    PyMCSensorDescription(
        key="advert_tracked_pubkeys",
        translation_key="advert_tracked_pubkeys",
        name="Tracked advert pubkeys",
        icon="mdi:key-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "advert_rate_limit_stats", "tracked_pubkeys"),
    ),
    PyMCSensorDescription(
        key="cpu_usage",
        translation_key="cpu_usage",
        name="CPU usage",
        icon="mdi:cpu-64-bit",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "hardware_stats", "cpu", "usage_percent"),
    ),
    PyMCSensorDescription(
        key="memory_usage",
        translation_key="memory_usage",
        name="Memory usage",
        icon="mdi:memory",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "hardware_stats", "memory", "usage_percent"),
    ),
    PyMCSensorDescription(
        key="memory_used",
        translation_key="memory_used",
        name="Memory used",
        icon="mdi:memory-arrow-down",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "hardware_stats", "memory", "used"),
    ),
    PyMCSensorDescription(
        key="disk_usage",
        translation_key="disk_usage",
        name="Disk usage",
        icon="mdi:harddisk",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "hardware_stats", "disk", "usage_percent"),
    ),
    PyMCSensorDescription(
        key="network_bytes_sent",
        translation_key="network_bytes_sent",
        name="Network bytes sent",
        icon="mdi:upload",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _nested(data, "hardware_stats", "network", "bytes_sent"),
    ),
    PyMCSensorDescription(
        key="network_bytes_recv",
        translation_key="network_bytes_recv",
        name="Network bytes received",
        icon="mdi:download",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _nested(data, "hardware_stats", "network", "bytes_recv"),
    ),
    PyMCSensorDescription(
        key="network_packets_sent",
        translation_key="network_packets_sent",
        name="Network packets sent",
        icon="mdi:upload-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _nested(data, "hardware_stats", "network", "packets_sent"),
    ),
    PyMCSensorDescription(
        key="network_packets_recv",
        translation_key="network_packets_recv",
        name="Network packets received",
        icon="mdi:download-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _nested(data, "hardware_stats", "network", "packets_recv"),
    ),
    PyMCSensorDescription(
        key="total_processes",
        translation_key="total_processes",
        name="Total processes",
        icon="mdi:format-list-bulleted-square",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "hardware_processes", "total_processes"),
        attrs_fn=lambda data: {
            "processes": _nested(data, "hardware_processes", "processes"),
        },
    ),
    PyMCSensorDescription(
        key="system_uptime",
        translation_key="system_uptime",
        name="System uptime",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _nested(data, "hardware_stats", "system", "uptime"),
    ),
)


def _mqtt_usage_brokers(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return complete counters for unambiguous, named brokers only.

    Names use the existing MQTT slug convention, never list positions or hosts.
    Count identities before validating counters so a malformed duplicate cannot
    silently lend its identity to another row.
    """
    status = _nested(data, "mqtt_status")
    if not isinstance(status, dict) or status.get("error") or status.get("handler_active") is not True:
        return {}
    rows = status.get("brokers")
    if not isinstance(rows, list) or len(rows) > 100:
        return {}
    candidates: dict[str, dict[str, Any]] = {}
    ambiguous: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        identity = slugify(name)
        if not identity:
            continue
        if identity in candidates:
            ambiguous.add(identity)
        candidates[identity] = row
    return {
        identity: row for identity, row in candidates.items()
        if identity not in ambiguous and not row.get("error")
        and isinstance(row.get("sent"), dict)
        and all(type(row["sent"].get(field)) is int
                and 0 <= row["sent"][field] <= 2**63 - 1
                for field in ("messages", "payload_bytes"))
    }


def _setup_mqtt_usage_sensors(entry, coordinator, async_add_entities) -> None:
    """Discover cached broker counters now and on updates; own listener on unload."""
    created: set[str] = set()

    def discover() -> None:
        entities = []
        for identity, broker in _mqtt_usage_brokers(coordinator.data).items():
            for field in ("messages", "payload_bytes"):
                entity = PyMCMqttBrokerUsageSensor(entry, coordinator, identity, broker["name"], field)
                if entity.unique_id not in created:
                    created.add(entity.unique_id)
                    entities.append(entity)
        if entities:
            async_add_entities(entities)

    discover()
    entry.async_on_unload(coordinator.async_add_listener(discover))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up openHop Repeater sensors."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    entities: list[SensorEntity] = [
        PyMCSensorEntity(entry, coordinator, description) for description in SENSORS
    ]

    for route_name in ((_nested(coordinator.data, "route_stats", "route_totals") or {}).keys()):
        entities.append(PyMCRouteTotalSensor(entry, coordinator, str(route_name)))

    tables = _nested(coordinator.data, "db_stats", "tables") or []
    for table in tables:
        if isinstance(table, dict) and table.get("name"):
            entities.append(PyMCDatabaseTableSensor(entry, coordinator, str(table["name"])))

    temps = _nested(coordinator.data, "hardware_stats", "temperatures") or {}
    for temp_name in temps.keys():
        entities.append(PyMCTemperatureSensor(entry, coordinator, str(temp_name)))

    for room in _room_items(coordinator.data):
        if isinstance(room, dict) and room.get("room_name"):
            entities.extend(
                [
                    PyMCRoomMetricSensor(entry, coordinator, str(room["room_name"]), "total_messages"),
                    PyMCRoomMetricSensor(entry, coordinator, str(room["room_name"]), "total_clients"),
                    PyMCRoomMetricSensor(entry, coordinator, str(room["room_name"]), "active_clients"),
                ]
            )

    for companion in _companion_items(coordinator.data):
        if isinstance(companion, dict) and companion.get("companion_name"):
            entities.extend(
                [
                    PyMCCompanionMetricSensor(
                        entry, coordinator, str(companion["companion_name"]), "contacts_count"
                    ),
                    PyMCCompanionMetricSensor(
                        entry, coordinator, str(companion["companion_name"]), "channels_count"
                    ),
                ]
            )

    external_sensor_unique_ids: set[str] = set()

    def add_external_sensor_entities() -> None:
        new_entities: list[SensorEntity] = []
        for reading, field, _value in _external_sensor_data_items(coordinator.data):
            if not isinstance(reading, dict) or not reading.get("name"):
                continue
            entity = PyMCExternalSensorMetricSensor(entry, coordinator, reading, field)
            unique_id = str(entity.unique_id)
            if unique_id in external_sensor_unique_ids:
                continue
            external_sensor_unique_ids.add(unique_id)
            new_entities.append(entity)
        if new_entities:
            async_add_entities(new_entities)

    from .monitoring_entities import setup_monitoring_sensors
    setup_monitoring_sensors(entry, coordinator, async_add_entities)
    async_add_entities(entities)
    _setup_mqtt_usage_sensors(entry, coordinator, async_add_entities)
    add_external_sensor_entities()
    entry.async_on_unload(coordinator.async_add_listener(add_external_sensor_entities))


class PyMCBaseEntity(CoordinatorEntity):
    """Common entity behavior for openHop Repeater."""

    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, coordinator) -> None:
        super().__init__(coordinator)
        self._entry = entry

    @property
    def device_info(self) -> DeviceInfo:
        stats = self.coordinator.data.get("stats", {})
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.unique_id or self._entry.entry_id)},
            name=get_repeater_name_from_stats(stats) or self._entry.title,
            manufacturer=MANUFACTURER,
            model=MODEL,
            sw_version=stats.get("version"),
            configuration_url=f"http://{self._entry.data[CONF_HOST]}:{self._entry.data[CONF_PORT]}",
        )


class PyMCSensorEntity(PyMCBaseEntity, SensorEntity):
    """Representation of an openHop Repeater sensor."""

    entity_description: PyMCSensorDescription

    def __init__(self, entry: ConfigEntry, coordinator, description: PyMCSensorDescription) -> None:
        super().__init__(entry, coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.unique_id or entry.entry_id}_{description.key}"

    @property
    def native_value(self) -> Any:
        if self.entity_description.key == "system_uptime":
            raw_seconds = self.entity_description.value_fn(self.coordinator.data)
            return _convert_uptime(
                raw_seconds,
                self._entry.options.get(CONF_UPTIME_UNIT, DEFAULT_UPTIME_UNIT),
            )
        if self.entity_description.key in DATA_SIZE_SENSOR_KEYS:
            raw_bytes = self.entity_description.value_fn(self.coordinator.data)
            return _convert_data_size(
                raw_bytes,
                self._entry.options.get(CONF_DATA_SIZE_UNIT, DEFAULT_DATA_SIZE_UNIT),
            )
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def native_unit_of_measurement(self) -> str | None:
        if self.entity_description.key in DATA_SIZE_SENSOR_KEYS:
            unit = self._entry.options.get(CONF_DATA_SIZE_UNIT, DEFAULT_DATA_SIZE_UNIT)
            return {
                "bytes": UnitOfInformation.BYTES,
                "kibibytes": UnitOfInformation.KIBIBYTES,
                "mebibytes": UnitOfInformation.MEBIBYTES,
                "gibibytes": UnitOfInformation.GIBIBYTES,
            }.get(unit, UnitOfInformation.MEBIBYTES)

        if self.entity_description.key != "system_uptime":
            return self.entity_description.native_unit_of_measurement

        unit = self._entry.options.get(CONF_UPTIME_UNIT, DEFAULT_UPTIME_UNIT)
        return {
            "seconds": UnitOfTime.SECONDS,
            "minutes": UnitOfTime.MINUTES,
            "hours": UnitOfTime.HOURS,
            "days": UnitOfTime.DAYS,
        }.get(unit, UnitOfTime.HOURS)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attrs = self.entity_description.attrs_fn(self.coordinator.data) if self.entity_description.attrs_fn else None
        if self.entity_description.key in DATA_SIZE_SENSOR_KEYS:
            raw_bytes = self.entity_description.value_fn(self.coordinator.data)
            merged = dict(attrs or {})
            merged["raw_bytes"] = raw_bytes
            merged["display_unit"] = self._entry.options.get(
                CONF_DATA_SIZE_UNIT, DEFAULT_DATA_SIZE_UNIT
            )
            return merged

        if self.entity_description.key != "system_uptime":
            return attrs

        raw_seconds = self.entity_description.value_fn(self.coordinator.data)
        merged = dict(attrs or {})
        merged["raw_seconds"] = raw_seconds
        merged["display_unit"] = self._entry.options.get(CONF_UPTIME_UNIT, DEFAULT_UPTIME_UNIT)
        return merged


class PyMCMqttBrokerUsageSensor(PyMCBaseEntity, SensorEntity):
    """Successful local handoffs in this broker session, not network traffic."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_extra_state_attributes = None

    def __init__(self, entry, coordinator, identity: str, name: str, field: str) -> None:
        super().__init__(entry, coordinator)
        self._identity = identity
        self._broker_name = name
        self._field = field
        self._attr_unique_id = f"{entry.unique_id or entry.entry_id}_mqtt_broker_{identity}_sent_{field}"
        self._attr_translation_key = f"mqtt_broker_sent_{field}"
        self._attr_translation_placeholders = {"broker": name}
        suffix = "messages sent" if field == "messages" else "payload sent"
        self._attr_name = f"MQTT {name} session {suffix}"
        self._attr_icon = "mdi:message-arrow-right-outline" if field == "messages" else "mdi:upload-network-outline"
        self._attr_native_unit_of_measurement = "messages" if field == "messages" else UnitOfInformation.BYTES
        if field == "payload_bytes":
            self._attr_device_class = SensorDeviceClass.DATA_SIZE

    @property
    def native_value(self) -> int | None:
        broker = _mqtt_usage_brokers(self.coordinator.data).get(self._identity)
        # A different name with the same slug must not take over an existing entity.
        if broker is None or broker["name"] != self._broker_name:
            return None
        return broker["sent"][self._field]

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None


class PyMCRouteTotalSensor(PyMCBaseEntity, SensorEntity):
    """Named route total sensor."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:routes"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry: ConfigEntry, coordinator, route_name: str) -> None:
        super().__init__(entry, coordinator)
        self._route_name = route_name
        self._attr_name = f"Route {route_name}"
        self._attr_unique_id = (
            f"{entry.unique_id or entry.entry_id}_route_{slugify(route_name) or 'route'}"
        )

    @property
    def native_value(self) -> Any:
        return (_nested(self.coordinator.data, "route_stats", "route_totals") or {}).get(
            self._route_name
        )


class PyMCRoomMetricSensor(PyMCBaseEntity, SensorEntity):
    """Dynamic room metric sensor."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    _FIELD_NAMES = {
        "total_messages": "messages",
        "total_clients": "clients",
        "active_clients": "active clients",
    }
    _FIELD_ICONS = {
        "total_messages": "mdi:message-text-outline",
        "total_clients": "mdi:account-group-outline",
        "active_clients": "mdi:account-check-outline",
    }

    def __init__(self, entry: ConfigEntry, coordinator, room_name: str, field: str) -> None:
        super().__init__(entry, coordinator)
        self._room_name = room_name
        self._field = field
        self._attr_name = f"Room {room_name} {self._FIELD_NAMES[field]}"
        self._attr_icon = self._FIELD_ICONS[field]
        self._attr_unique_id = (
            f"{entry.unique_id or entry.entry_id}_room_{slugify(room_name) or 'room'}_{field}"
        )

    def _get_room(self) -> dict[str, Any] | None:
        for room in _room_items(self.coordinator.data):
            if isinstance(room, dict) and room.get("room_name") == self._room_name:
                return room
        return None

    @property
    def available(self) -> bool:
        return super().available and self._get_room() is not None

    @property
    def native_value(self) -> Any:
        room = self._get_room() or {}
        return room.get(self._field)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        room = self._get_room() or {}
        return {
            "room_hash": room.get("room_hash"),
            "sync_running": room.get("sync_running"),
            "max_posts": room.get("max_posts"),
        }


class PyMCCompanionMetricSensor(PyMCBaseEntity, SensorEntity):
    """Dynamic companion bridge metric sensor."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    _FIELD_NAMES = {
        "contacts_count": "contacts",
        "channels_count": "channels",
    }
    _FIELD_ICONS = {
        "contacts_count": "mdi:account-multiple-outline",
        "channels_count": "mdi:radio-handheld",
    }

    def __init__(self, entry: ConfigEntry, coordinator, companion_name: str, field: str) -> None:
        super().__init__(entry, coordinator)
        self._companion_name = companion_name
        self._field = field
        self._attr_name = f"Companion {companion_name} {self._FIELD_NAMES[field]}"
        self._attr_icon = self._FIELD_ICONS[field]
        self._attr_unique_id = (
            f"{entry.unique_id or entry.entry_id}_companion_bridge_"
            f"{slugify(companion_name) or 'companion'}_{field}"
        )

    def _get_companion(self) -> dict[str, Any] | None:
        for item in _companion_items(self.coordinator.data):
            if isinstance(item, dict) and item.get("companion_name") == self._companion_name:
                return item
        return None

    @property
    def available(self) -> bool:
        return super().available and self._get_companion() is not None

    @property
    def native_value(self) -> Any:
        companion = self._get_companion() or {}
        return companion.get(self._field)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        companion = self._get_companion() or {}
        return {
            "companion_hash": companion.get("companion_hash"),
            "node_name": companion.get("node_name"),
            "public_key": companion.get("public_key"),
            "is_running": companion.get("is_running"),
        }


class PyMCExternalSensorMetricSensor(PyMCBaseEntity, SensorEntity):
    """Dynamic sensor-manager metric from the repeater stats payload."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    # Only these fixed modem paths have the same semantics as the RF1 scalars.
    # Never collapse the full key used for lookup or entity identity.
    _MODEM_RADIO_HINTS = {
        f"modem:/radios/{slot}/{group}/{field}": field
        for slot in range(4)
        for group, fields in (
            ("radio", ("frequency_hz", "frequency_mhz", "bandwidth_hz", "bandwidth_khz", "tx_power_dbm")),
            ("counters", ("last_rssi_dbm", "last_snr_db", "noise_floor_dbm")),
        )
        for field in fields
    }
    _UNIT_HINTS = {
        "battery_percent": PERCENTAGE,
        "battery_percentage": PERCENTAGE,
        "gas_resistance_ohm": "Ω",
        "humidity_pct": PERCENTAGE,
        "voltage_v": "V",
        "voltage_mv": "mV",
        "battery_voltage_v": "V",
        "bus_voltage_v": "V",
        "shunt_voltage_v": "V",
        "battery_voltage_mv": "mV",
        "vbus_voltage_mv": "mV",
        "shunt_voltage_mv": "mV",
        "current_ma": "mA",
        "battery_current_ma": "mA",
        "vbus_current_ma": "mA",
        "power_mw": "mW",
        "vbus_power_mw": "mW",
        "remaining_capacity_mah": "mAh",
        "time_to_empty_min": UnitOfTime.MINUTES,
        "time_to_full_min": UnitOfTime.MINUTES,
        "temperature_c": "°C",
        "die_temperature_c": "°C",
        "temperature_f": "°F",
        "pressure_hpa": "hPa",
        "last_rssi_dbm": "dBm",
        "last_snr_db": "dB",
        "noise_floor_dbm": "dBm",
        "frequency_hz": "Hz",
        "frequency_mhz": "MHz",
        "bandwidth_hz": "Hz",
        "bandwidth_khz": "kHz",
        "tx_power_dbm": "dBm",
        "altitude_m": "m",
        "speed_kmh": "km/h",
        "course_degrees": "°",
        "solar_charge_rate_percent_per_hour": "%/h",
    }
    _ICON_HINTS = {
        "battery_percent": "mdi:battery",
        "charge_state": "mdi:battery-sync-outline",
        "temperature_c": "mdi:thermometer",
        "die_temperature_c": "mdi:thermometer",
        "temperature_f": "mdi:thermometer",
        "gas_resistance_ohm": "mdi:omega",
        "humidity_pct": "mdi:water-percent",
        "pressure_hpa": "mdi:gauge",
        "current_ma": "mdi:current-dc",
        "power_mw": "mdi:flash",
        "last_rssi_dbm": "mdi:signal",
        "last_snr_db": "mdi:signal",
        "noise_floor_dbm": "mdi:waveform",
    }

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator,
        reading: dict[str, Any],
        field: str,
    ) -> None:
        super().__init__(entry, coordinator)
        self._sensor_name = str(reading.get("name") or "sensor")
        self._sensor_type = str(reading.get("type") or "sensor")
        self._identity = _external_sensor_identity(reading)
        self._field = field
        friendly_field = field.replace("_", " ")
        self._attr_name = f"Sensor {self._sensor_name} {friendly_field}"
        self._attr_unique_id = (
            f"{entry.unique_id or entry.entry_id}_external_sensor_"
            f"{self._identity}_{slugify(field) or 'value'}"
        )
        hint = field
        if self._sensor_type in ("openhop_modem", "pymc_modem"):
            hint = self._MODEM_RADIO_HINTS.get(field, field)
        self._attr_icon = self._ICON_HINTS.get(hint, "mdi:chip")
        self._attr_native_unit_of_measurement = self._UNIT_HINTS.get(hint)
        self._attr_device_class = measurement_class(hint) if self._attr_native_unit_of_measurement else None
        self._attr_state_class = (
            SensorStateClass.MEASUREMENT if self._attr_native_unit_of_measurement else None
        )

    def _get_reading(self) -> dict[str, Any] | None:
        for reading in _external_sensor_readings(self.coordinator.data):
            if not isinstance(reading, dict):
                continue
            if _external_sensor_identity(reading) == self._identity:
                return reading
        return None

    @property
    def available(self) -> bool:
        reading = self._get_reading()
        payload = _external_sensor_payload(reading) if isinstance(reading, dict) else {}
        if (not super().available or self._field not in payload
                or not reading_usable(reading or {}, _nested(self.coordinator.data, "stats", "sensors", "poll_interval_seconds"))):
            return False
        return (
            _normalize_external_sensor_value(
                payload.get(self._field),
                has_unit=self._attr_native_unit_of_measurement is not None,
            )
            is not None
        )

    @property
    def native_value(self) -> Any:
        reading = self._get_reading() or {}
        payload = _external_sensor_payload(reading)
        return _normalize_external_sensor_value(
            payload.get(self._field),
            has_unit=self._attr_native_unit_of_measurement is not None,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        reading = self._get_reading() or {}
        return {
            "sensor_name": reading.get("name"),
            "sensor_type": reading.get("type"),
            "ok": reading.get("ok"),
            "timestamp": reading.get("timestamp"),
            "error": reading.get("error"),
        }


class PyMCDatabaseTableSensor(PyMCBaseEntity, SensorEntity):
    """Database table row count sensor."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:table"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry: ConfigEntry, coordinator, table_name: str) -> None:
        super().__init__(entry, coordinator)
        self._table_name = table_name
        self._attr_name = f"DB rows {table_name}"
        self._attr_unique_id = (
            f"{entry.unique_id or entry.entry_id}_db_table_{slugify(table_name) or 'table'}"
        )

    def _get_table(self) -> dict[str, Any] | None:
        tables = _nested(self.coordinator.data, "db_stats", "tables") or []
        for table in tables:
            if isinstance(table, dict) and table.get("name") == self._table_name:
                return table
        return None

    @property
    def available(self) -> bool:
        return super().available and self._get_table() is not None

    @property
    def native_value(self) -> Any:
        table = self._get_table() or {}
        return table.get("row_count")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        table = self._get_table() or {}
        return {
            "has_timestamp": table.get("has_timestamp"),
            "oldest_timestamp": table.get("oldest_timestamp"),
            "newest_timestamp": table.get("newest_timestamp"),
        }


class PyMCTemperatureSensor(PyMCBaseEntity, SensorEntity):
    """Temperature sensor from hardware stats."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = "°C"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermometer"

    def __init__(self, entry: ConfigEntry, coordinator, temp_name: str) -> None:
        super().__init__(entry, coordinator)
        self._temp_name = temp_name
        self._attr_name = f"Temperature {temp_name}"
        self._attr_unique_id = (
            f"{entry.unique_id or entry.entry_id}_temp_{slugify(temp_name) or 'temp'}"
        )

    @property
    def native_value(self) -> Any:
        return (_nested(self.coordinator.data, "hardware_stats", "temperatures") or {}).get(
            self._temp_name
        )
