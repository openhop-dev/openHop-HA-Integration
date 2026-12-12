"""Run dev monitoring client and entity value functions without importing HA."""
from __future__ import annotations

import ast
import json
import runpy
import unittest
from unittest.mock import AsyncMock

from test_installed_api_behavior import COMPONENT, client_namespace


class DevMonitoringTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.ns = runpy.run_path(str(COMPONENT / "monitoring.py"))
        cls.fields = {}
        translations = json.loads((COMPONENT / "translations/en.json").read_text())["entity"]
        for platform in ("sensor", "binary_sensor"):
            tree = ast.parse((COMPONENT / f"{platform}.py").read_text())
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name == "_nested":
                    exec(compile(ast.Module(body=[node], type_ignores=[]), "sensor.py", "exec"), cls.ns)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fields = {kw.arg: kw.value for kw in node.keywords}
                key_node = fields.get("key")
                if not isinstance(key_node, ast.Constant) or "value_fn" not in fields:
                    continue
                key = key_node.value
                cls.fields[key] = (fields, translations[platform].get(key))

    def value(self, key, data):
        self.assertIn(key, self.fields.keys(), key)
        fields, translation = self.fields[key]
        self.assertEqual(ast.literal_eval(fields["translation_key"]), key)
        self.assertEqual(ast.literal_eval(fields["name"]), translation["name"])
        return eval(compile(ast.Expression(fields["value_fn"]), "entity", "eval"), self.ns)(data)

    def test_default_radio_power_is_reported_separately_and_never_imputed(self):
        radio = {"tx_power": 22, "tx_power_actual": 0}
        data = {"stats": {"config": {"radio": radio}, "radios": [{"id": "a"}, {"id": "b"}]}}
        self.assertEqual(self.value("requested_tx_power", data), 22)
        self.assertEqual(self.value("modem_tx_power", data), 0)
        self.assertNotIn("tx_power_actual", self.ns["RADIO_FIELDS"])
        radio["tx_power_actual"] = 18
        self.assertEqual(self.value("modem_tx_power", data), 18)
        for value in (None, True, "bad", float("inf")):
            radio["tx_power_actual"] = value
            self.assertIsNone(self.value("modem_tx_power", data))
        del radio["tx_power_actual"]
        self.assertIsNone(self.value("modem_tx_power", data))
        self.assertEqual(radio, {"tx_power": 22})
        self.assertIsNone(self.value("requested_tx_power", {}))

    def test_gnss_counts_discover_once_and_expire_independently(self):
        from types import SimpleNamespace
        from test_radio_telemetry import entity_namespace

        ns = entity_namespace()
        listeners, unload, entities = [], [], []
        entry = SimpleNamespace(unique_id="entry", entry_id="fallback", async_on_unload=unload.append)
        coordinator = SimpleNamespace(data={}, last_update_success=True, async_add_listener=listeners.append)
        ns["setup_monitoring_sensors"](entry, coordinator, entities.extend)
        self.assertFalse(any(e._key[0] == "gnss" for e in entities))
        groups = {"gps": ["01", "02"], "galileo": ["01"], "glonass": [], "beidou": ["14"],
                  "bogus": ["01"], "qzss": [None], "navic": "01"}
        coordinator.data = {"gps": {"satellites": {"used_by_constellation": groups}}}
        listeners[0]()
        listeners[0]()
        sensors = [e for e in entities if e._key[0] == "gnss"]
        self.assertEqual(len(sensors), 4)
        self.assertEqual({e._key[1]: e.native_value for e in sensors},
                         {"gps": 2, "galileo": 1, "glonass": 0, "beidou": 1})
        self.assertTrue(all(e._attr_state_class == "measurement" and e.available for e in sensors))
        self.assertEqual(len({e._attr_unique_id for e in sensors}), 4)
        del groups["gps"]
        gps = next(e for e in sensors if e._key[1] == "gps")
        self.assertFalse(gps.available)
        self.assertIsNone(gps.native_value)
        coordinator.data = {"gps": {"error": "offline"}}
        self.assertFalse(any(e.available for e in sensors))

    def test_acl_password_presence_uses_only_one_repeater_not_a_room(self):
        key = "acl_read_only_password"
        room = {"type": "room_server", "has_ro_password": True}
        repeater = {"type": "repeater", "has_ro_password": False, "allow_read_only": True}
        data = {"acl_info": {"acls": [room, repeater]}}
        self.assertIs(self.value(key, data), False)
        repeater["has_ro_password"] = True
        self.assertIs(self.value(key, data), True)
        for rows in ([], [room], [repeater, repeater], [{"type": "repeater"}],
                     [{"type": "repeater", "has_ro_password": 1}], None):
            self.assertIsNone(self.value(key, {"acl_info": {"acls": rows}}))
        self.assertIsNone(self.value(key, {"acl_info": {"error": "offline"}}))

    async def test_mcp_projection_and_listener_health(self):
        api = object.__new__(client_namespace()["PyMCRepeaterApiClient"])
        keys = ("mcp_enabled", "mcp_status", "mcp_reason", "mcp_running", "mcp_problem")
        for enabled, state, reason, running, problem in (
            (False, "disabled", "disabled", False, False),
            (True, "running", "ready", True, False),
            (True, "starting", "starting", False, False),
            (True, "failed", "bind_failed", False, True),
            (True, "stopped", "stopped", False, True),
        ):
            mcp = {"state": state, "enabled": enabled, "reason": reason,
                   "effective_endpoint": "private", "other": "private"}
            api._async_request_json = AsyncMock(return_value={"mcp": mcp, "rx_count": 0})
            data = {"stats": await api.async_get_stats()}
            self.assertNotIn("private", repr(data))
            self.assertEqual(data["stats"]["rx_count"], 0)
            self.assertEqual(tuple(self.value(key, data) for key in keys),
                             (enabled, state, reason, running, problem))
        for raw in ({}, {"mcp": []}, {"mcp": {"state": [], "enabled": 1}},
                    {"error": "offline", "mcp": mcp}):
            api._async_request_json = AsyncMock(return_value=raw)
            data = {"stats": await api.async_get_stats()}
            self.assertTrue(all(self.value(key, data) is None for key in keys))
        api._async_request_json = AsyncMock(return_value={"mcp": {**mcp, "reason": "private"}})
        self.assertNotIn("private", repr(await api.async_get_stats()))
        self.assertIn('"effective_endpoint"', (COMPONENT / "diagnostics.py").read_text())
