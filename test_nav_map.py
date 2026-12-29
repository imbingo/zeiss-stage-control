"""Unit and Qt offscreen integration tests for Keyence-style Navigation Map (V2.19.0)."""

import csv
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np
import tifffile

from zen_navmap import (
    NavTile,
    StageAxisConvention,
    build_demo_tiles,
    export_points_csv,
    generate_nav_grid,
    load_tile_scan_folder,
    stitch_tiles,
    verify_tile_overlap_orientation,
)
from zen_preferences import Preferences, sanitize


class TestNavMapCore(unittest.TestCase):
    def test_verified_stage_axis_convention_matches_real_tiles_csv(self):
        """Real ZEN 3.14 tiles.csv: M001 has larger Y (+1788.92 um) so M001 must sit ABOVE M000."""
        conv = StageAxisConvention()  # default (-1, -1)
        self.assertEqual(conv.x_sign, -1)
        self.assertEqual(conv.y_sign, -1)

        img0 = np.full((448, 576), 100, dtype=np.uint8)
        img1 = np.full((448, 576), 180, dtype=np.uint8)
        tiles = [
            NavTile("M000", 0, 29675.642, 70102.95, 1863.009, 4.4368, 4.4368, img0),
            NavTile("M001", 1, 29675.642, 71891.87, 1863.009, 4.4368, 4.4368, img1),
        ]
        nav = stitch_tiles(tiles, conv)
        p0 = next(p for p in nav.placements if p.tile_id == "M000")
        p1 = next(p for p in nav.placements if p.tile_id == "M001")
        # M001 has larger Y => sample TOP => smaller canvas v
        self.assertLess(p1.v0, p0.v0)
        # Same X => same u0
        self.assertAlmostEqual(p0.u0, p1.u0, delta=1.0)

        # Round-trip coordinate transform accuracy
        for x, y in ((29675.642, 70102.95), (29675.642, 71891.87), (29000.0, 71000.0)):
            u, v = nav.stage_to_canvas(x, y)
            rx, ry = nav.canvas_to_stage(u, v)
            self.assertAlmostEqual(rx, x, places=5)
            self.assertAlmostEqual(ry, y, places=5)

        # Clicking right (+u) decreases X; clicking down (+v) decreases Y
        uc, vc = nav.stage_to_canvas(29675.642, 71000.0)
        xr, yr = nav.canvas_to_stage(uc + 100.0, vc)
        xd, yd = nav.canvas_to_stage(uc, vc + 100.0)
        self.assertLess(xr, 29675.642)
        self.assertAlmostEqual(yr, 71000.0, places=5)
        self.assertAlmostEqual(xd, 29675.642, places=5)
        self.assertLess(yd, 71000.0)

    def test_load_tile_scan_folder_and_stitch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "TileScan_Test_20261228_115030"
            root.mkdir()
            tiles = build_demo_tiles(rows=2, cols=2)
            with (root / "tiles.csv").open("w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(
                    [
                        "tile_id", "m_index", "frame_number", "x_um", "y_um", "z_um",
                        "width", "height", "bit_depth", "scale_x_um", "scale_y_um",
                        "arrival_s", "status", "filename", "anomalies",
                    ]
                )
                for t in tiles:
                    tifffile.imwrite(str(root / t.filename), t.image)
                    w.writerow([
                        t.tile_id, t.m_index, t.m_index, t.x_um, t.y_um, t.z_um,
                        t.width_px, t.height_px, "8-bit Gray", t.scale_x_um, t.scale_y_um,
                        1.0, "完成", t.filename, "",
                    ])
            (root / "report.json").write_text(
                json.dumps({"simulated": False, "data_source": "现场 ZEN Gateway"}),
                encoding="utf-8",
            )
            loaded, meta = load_tile_scan_folder(root)
            self.assertEqual(len(loaded), 4)
            self.assertFalse(meta["simulated"])
            nav = stitch_tiles(loaded, source_label=meta["source_label"], simulated=meta["simulated"])
            self.assertEqual(len(nav.placements), 4)
            self.assertTrue(nav.valid_mask.any())
            self.assertEqual(nav.canvas_u8.dtype, np.uint8)

    def test_downsample_large_canvas_preserves_coordinate_accuracy(self):
        tiles = build_demo_tiles(rows=3, cols=3)
        nav = stitch_tiles(tiles, max_canvas_dim=256)
        self.assertLessEqual(max(nav.width_px, nav.height_px), 256)
        for t in tiles:
            u, v = nav.stage_to_canvas(t.x_um, t.y_um)
            rx, ry = nav.canvas_to_stage(u, v)
            self.assertAlmostEqual(rx, t.x_um, places=4)
            self.assertAlmostEqual(ry, t.y_um, places=4)

    def test_overlap_orientation_auto_check(self):
        normal_tiles = build_demo_tiles(rows=2, cols=2, convention=StageAxisConvention(-1, -1, False, False))
        res_ok = verify_tile_overlap_orientation(normal_tiles, StageAxisConvention(-1, -1, False, False))
        self.assertTrue(res_ok["checked"])
        self.assertEqual(res_ok["recommended"], (False, False))
        self.assertGreater(res_ok["best_score"], 0.8)

        flipped_tiles = build_demo_tiles(rows=2, cols=2, convention=StageAxisConvention(-1, -1, True, False))
        res_flip = verify_tile_overlap_orientation(flipped_tiles, StageAxisConvention(-1, -1, False, False))
        self.assertTrue(res_flip["checked"])
        self.assertEqual(res_flip["recommended"], (True, False))

    def test_grid_generation_sample_order_serpentine_and_csv(self):
        pts = generate_nav_grid(
            28000.0, 70000.0, 31000.0, 72000.0, 3, 3, serpentine=True, convention=StageAxisConvention(-1, -1)
        )
        self.assertEqual(len(pts), 9)
        # First point is sample top-left => max X (31000), max Y (72000)
        self.assertAlmostEqual(pts[0].x_um, 31000.0)
        self.assertAlmostEqual(pts[0].y_um, 72000.0)
        # Row 0 moves left-to-right => X decreases
        self.assertGreater(pts[0].x_um, pts[2].x_um)
        # Row 1 reverses (serpentine) => X increases from pts[3] to pts[5]
        self.assertLess(pts[3].x_um, pts[5].x_um)
        # Exactly 4 corner pre-scan points
        self.assertEqual(sum(1 for p in pts if p.is_corner), 4)

        with tempfile.TemporaryDirectory() as tmp:
            out = export_points_csv(Path(tmp) / "grid.csv", pts)
            lines = out.read_text(encoding="utf-8-sig").strip().splitlines()
            self.assertEqual(len(lines), 10)  # header + 9 rows

    def test_nav_map_preferences_round_trip(self):
        data = sanitize(
            {
                "nav_map": {
                    "x_sign": -1,
                    "y_sign": -1,
                    "flip_tile_x": True,
                    "flip_tile_y": False,
                    "show_tile_grid": False,
                    "grid_rows": 5,
                    "grid_cols": 7,
                    "grid_serpentine": True,
                    "experiment_name": "Navigator_Confocal",
                }
            }
        )
        self.assertEqual(data["nav_map"]["x_sign"], -1)
        self.assertEqual(data["nav_map"]["grid_rows"], 5)
        self.assertEqual(data["nav_map"]["experiment_name"], "Navigator_Confocal")
        with tempfile.TemporaryDirectory() as tmp:
            prefs = Preferences(Path(tmp) / "ui.json")
            self.assertTrue(prefs.update(nav_map=data["nav_map"]))
            reloaded = Preferences(Path(tmp) / "ui.json")
            self.assertEqual(reloaded.data["nav_map"]["grid_cols"], 7)


class TestNavMapQtIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.qapp = QApplication.instance() or QApplication([])

    def test_workbench_navmap_tab_demo_grid_and_safe_click_move(self):
        from PySide6.QtWidgets import QMessageBox
        from zen_qt.app import WorkbenchWindow
        from zen_qt.pages.tile_verify import TileVerifyDialog

        with tempfile.TemporaryDirectory() as tmp:
            w = WorkbenchWindow(Path(tmp) / "data")
            w.resize(1366, 768)
            w.show()
            self.qapp.processEvents()
            try:
                self.assertEqual(w.nav_rail.width(), 72)
                self.assertIn("2.19.0", w.windowTitle())
                self.assertIn("navmap", w.pages)

                w.navigate("navmap")
                self.qapp.processEvents()
                nav = w.pages["navmap"]
                nav.load_demo_map()
                self.qapp.processEvents()
                self.assertIsNotNone(nav._nav_map)
                self.assertEqual(len(nav._nav_map.placements), 9)

                # Box select generates 3x3 grid
                nav._on_box_selected(28500.0, 70200.0, 30500.0, 71800.0)
                self.assertEqual(nav.points_table.rowCount(), 9)

                # Connect simulated device and verify safe click-to-move executes move_xy
                w.connect_demo("sequence")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not w.device_ready():
                    self.qapp.processEvents()
                    time.sleep(0.02)
                self.assertTrue(w.device_ready())

                nav.safe_z_edit.setText("100")
                nav.low_z_edit.setText("0")
                nav.high_z_edit.setText("5000")
                nav._on_target_picked(250.0, 300.0, False)
                self.assertTrue(nav.move_btn.isEnabled())

                with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                    nav.confirm_and_move_to_target()

                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline and w.action_busy():
                    self.qapp.processEvents()
                    time.sleep(0.02)
                self.qapp.processEvents()
                self.assertEqual(w.workflow.state, "就绪")
                x_m, y_m = w.workflow.device.read_xy()
                self.assertAlmostEqual(x_m * 1e6, 250.0, delta=2.0)
                self.assertAlmostEqual(y_m * 1e6, 300.0, delta=2.0)

                # Verify TileVerifyDialog has open_navmap_button
                dlg = TileVerifyDialog(w.pages["hardware"], w)
                self.assertTrue(hasattr(dlg, "open_navmap_button"))
                dlg.close()
            finally:
                w.close()
                self.qapp.processEvents()


if __name__ == "__main__":
    unittest.main()
