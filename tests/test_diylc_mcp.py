#!/usr/bin/env python3
"""Smoke tests for the DIYLC Control MCP server (no DIYLC install required)."""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SERVER = Path(__file__).resolve().parent.parent / "servers" / "diylc_mcp.py"
spec = importlib.util.spec_from_file_location("diylc_mcp", SERVER)
mcp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mcp)


class DiylcMcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "layout.diy")
        json.loads(mcp.tool_create_project({
            "path": self.path, "width_in": 3.0, "height_in": 2.0,
            "origin_x": 0.2, "origin_y": 0.2,
        }))

    def tearDown(self):
        self.tmp.cleanup()

    def test_batch_place_route_and_validate(self):
        added = json.loads(mcp.tool_add_components({
            "path": self.path,
            "items": [
                {"type": "pin_header", "x": 0.5, "y": 0.5, "pins_x": 4, "pins_y": 1,
                 "name": "J1", "pin_names": ["5V", "GND", "SIG", "X"]},
                {"type": "resistor", "x": 0.5, "y": 1.0, "span": 0.4, "value": "10k"},
            ],
        }))
        self.assertEqual(added["added"], 6)  # header + resistor + 4 pin labels

        routes = json.loads(mcp.tool_add_routes({
            "path": self.path,
            "traces": [
                {"start": [0.5, 0.5], "end": [1.4, 0.5], "role": "power"},
                {"start": [0.5, 1.0], "end": [0.9, 1.0]},
                {"start": [0.9, 1.0], "end": [0.9, 1.6]},
            ],
            "jumpers": [{"start": [0.5, 0.5], "end": [0.8, 0.5]}],
            "links": [{"start": [0.8, 0.5], "end": [0.9, 0.6]}],
        }))
        self.assertEqual((routes["traces"], routes["jumpers"], routes["links"]), (3, 1, 1))

        result = json.loads(mcp.tool_validate({
            "path": self.path,
            "nets": {
                "PWR": [[0.5, 0.5], [1.4, 0.5]],
                "SIG": [[0.5, 1.0], [0.9, 1.0], [0.9, 1.6]],
            },
        }))
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["netlist"], {"checked": 2, "opens": [], "shorts": []})
        route = result["route"]
        self.assertEqual(route["bottom_trace_segments"], 3)
        self.assertEqual(route["bottom_power_segments"], 1)
        self.assertEqual(route["top_jumper_count"], 1)
        self.assertEqual(route["bottom_link_count"], 1)
        self.assertEqual(route["same_layer_crossings"], 0)
        self.assertEqual(route["non_manhattan"], 0)

    def test_netlist_detects_short_and_open(self):
        mcp.tool_add_components({"path": self.path, "items": [
            {"type": "pin_header", "x": 0.5, "y": 0.5, "pins_x": 3, "pins_y": 1, "name": "J1"},
        ]})
        mcp.tool_add_routes({"path": self.path, "traces": [
            {"start": [0.5, 0.5], "end": [1.2, 0.5], "role": "power"},
            {"start": [0.5, 1.0], "end": [1.2, 1.0]},
        ]})
        short = json.loads(mcp.tool_validate({
            "path": self.path,
            "nets": {"A": [[0.5, 0.5], [1.2, 0.5]], "B": [[0.5, 1.0], [1.2, 1.0], [0.8, 0.5]]},
        }))
        self.assertFalse(short["ok"])
        self.assertTrue(short["netlist"]["shorts"])
        self.assertTrue(any("short" in e for e in short["errors"]))

        opened = json.loads(mcp.tool_validate({
            "path": self.path,
            "nets": {"A": [[0.5, 0.5], [2.7, 1.8]]},
        }))
        self.assertFalse(opened["ok"])
        self.assertTrue(opened["netlist"]["opens"])
        self.assertTrue(any("open" in e for e in opened["errors"]))

    def test_diagonal_trace_rejected_without_changing_file(self):
        before = Path(self.path).read_bytes()
        with self.assertRaises(mcp.ToolError):
            mcp.tool_add_routes({"path": self.path, "traces": [
                {"start": [0.5, 0.5], "end": [0.8, 0.8]},
            ]})
        self.assertEqual(Path(self.path).read_bytes(), before)

    def test_diylyc_binary_discovery(self):
        fake = os.path.join(self.tmp.name, "fake-diylyc")
        Path(fake).write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(fake, 0o755)
        with mock.patch.dict(os.environ, {"DIYLC_BIN": fake}, clear=False):
            os.environ.pop("DIYLC_APPIMAGE", None)
            self.assertEqual(mcp._diylyc_bin(), fake)
        with mock.patch.dict(os.environ, {"DIYLC_APPIMAGE": fake}, clear=False):
            os.environ.pop("DIYLC_BIN", None)
            self.assertEqual(mcp._diylyc_bin(), fake)
        with mock.patch.dict(os.environ, {"DIYLC_BIN": os.path.join(self.tmp.name, "missing")}, clear=False):
            with self.assertRaises(mcp.ToolError):
                mcp._diylyc_bin()
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(mcp, "_diylyc_candidates", return_value=[]):
            with self.assertRaises(mcp.ToolError):
                mcp._diylyc_bin()


if __name__ == "__main__":
    unittest.main()
