"""Comprehensive automated tests for ZEN native Tile Scan verification.

Covers all 28 required scenarios in Section 15 + strict read-only zero-write
assertions + Qt TileVerifyDialog 3-stage integration tests.
"""

import csv
import json
from math import isclose
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

import tifffile

from zen_hardware.tiles_capture import (
    SimulatedTileDevice,
    run_tile_scan_trial,
)
from zen_hardware.tiles_gateway import (
    TILES_V1_SERVICE,
    TILES_V1BETA_SERVICE,
    TileCapabilityError,
    m_to_um,
    prepare_tile_experiment,
    probe_tile_scan_capabilities,
    um_to_m,
)


def _prepare_ok(dev, **kwargs):
    defaults = dict(
        experiment_name="Navigator_Confocal",
        center_x_um=10000.0,
        center_y_um=10000.0,
        z_um=1250.0,
        width_um=4855.6,
        height_um=3776.6,
        load_confirmed=True,
    )
    defaults.update(kwargs)
    return prepare_tile_experiment(dev, **defaults)


class TileScanProtocolAndSafetyTests(unittest.TestCase):
    def test_01_read_only_probe_zero_write_calls_v1beta_and_v1(self):
        for api_ver, expected_svc in (
            ("v1beta", TILES_V1BETA_SERVICE),
            ("v1", TILES_V1_SERVICE),
        ):
            dev = SimulatedTileDevice(api_version=api_ver, xy_enabled=True)
            rep = probe_tile_scan_capabilities(dev)
            self.assertEqual(rep["active_tiles_service"], expected_svc)
            self.assertFalse(rep["device_write_calls_performed"])
            # Critical assertion: read-only probe MUST make ZERO write/motion calls!
            for forbidden in ("Load", "Clone", "Clear", "AddRectangleTileRegion", "RunExperiment", "MoveTo", "AF"):
                self.assertEqual(dev.call_counts[forbidden], 0, f"{forbidden} must be 0 in read-only probe")

    def test_02_reflection_unavailable_reports_unknown_not_unsupported(self):
        dev = SimulatedTileDevice(api_version="v1beta", reflection_enabled=False)
        rep = probe_tile_scan_capabilities(dev)
        self.assertIsNone(rep["services_registered"])
        by_item = {r["item"]: r["result"] for r in rep["matrix"]}
        self.assertIn("未知", by_item["TilesService v1beta (ZEN 3.12)"])
        self.assertIn("未知", by_item["AddRectangleTileRegion"])
        self.assertEqual(dev.call_counts["Load"], 0)

    def test_03_service_absent_and_method_unimplemented(self):
        dev_none = SimulatedTileDevice(api_version="none")
        rep = probe_tile_scan_capabilities(dev_none)
        self.assertIsNone(rep["active_tiles_service"])
        with self.assertRaises(Exception):
            _prepare_ok(dev_none)

        dev_missing = SimulatedTileDevice(
            api_version="v1", missing_method="AddRectangleTileRegion"
        )
        rep2 = probe_tile_scan_capabilities(dev_missing)
        by_item = {r["item"]: r["result"] for r in rep2["matrix"]}
        self.assertIn("未在服务描述符中发现", by_item["AddRectangleTileRegion"])
        with self.assertRaises(Exception):
            _prepare_ok(dev_missing)

    def test_04_no_xy_allows_read_only_probe_but_forbids_tile_scan(self):
        dev = SimulatedTileDevice(api_version="v1beta", xy_enabled=False)
        rep = probe_tile_scan_capabilities(dev)
        self.assertFalse(rep["xy_enabled"])
        self.assertIsNone(rep["xy_m"])
        self.assertIsNotNone(rep["z_m"])
        for forbidden in ("Load", "Clone", "Clear", "RunExperiment", "MoveTo", "AF"):
            self.assertEqual(dev.call_counts[forbidden], 0)

        prep = _prepare_ok(dev)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TileCapabilityError):
                run_tile_scan_trial(
                    dev, prep, output_dir=tmp, safety_confirmed=True
                )
        self.assertEqual(dev.call_counts["RunExperiment"], 0)

    def test_05_tiles_dimension_disabled_rejected_cleanly(self):
        dev = SimulatedTileDevice(is_tiles_experiment=False)
        with self.assertRaises(TileCapabilityError) as ctx:
            _prepare_ok(dev)
        self.assertIn("未启用 Tiles 维度", str(ctx.exception))
        self.assertEqual(dev.call_counts["Clone"], 0)
        self.assertEqual(dev.call_counts["Clear"], 0)

    def test_06_clone_invalid_id_never_clears_original_experiment(self):
        for mode in ("empty_id", "same_id"):
            dev = SimulatedTileDevice(clone_mode=mode)
            with self.assertRaises(TileCapabilityError):
                _prepare_ok(dev)
            self.assertEqual(dev.cleared_ids, [])
            self.assertEqual(dev.added_regions, [])

    def test_07_unit_conversion_um_to_m_and_rectangle_parameters(self):
        self.assertTrue(isclose(um_to_m(10000), 0.01, rel_tol=1e-12))
        self.assertTrue(isclose(m_to_um(0.0048556), 4855.6, rel_tol=1e-9))
        dev = SimulatedTileDevice(api_version="v1")
        prep = _prepare_ok(
            dev,
            center_x_um=12345.5,
            center_y_um=6789.25,
            z_um=1250.0,
            width_um=4855.6,
            height_um=3776.6,
        )
        self.assertEqual(prep["state"], "prepared_only")
        self.assertFalse(prep["scan_started"])
        self.assertEqual(dev.call_counts["RunExperiment"], 0)
        # Clear ONLY called on cloned_id, NEVER original_id
        self.assertEqual(dev.cleared_ids, [prep["cloned_experiment_id"]])
        self.assertNotIn(prep["original_experiment_id"], dev.cleared_ids)
        # Verify exact metre values passed to AddRectangleTileRegion
        reg = dev.added_regions[-1]
        self.assertEqual(reg["experiment_id"], prep["cloned_experiment_id"])
        self.assertAlmostEqual(reg["center_x"], 12345.5e-6, places=12)
        self.assertAlmostEqual(reg["center_y"], 6789.25e-6, places=12)
        self.assertAlmostEqual(reg["width"], 4855.6e-6, places=12)
        self.assertAlmostEqual(reg["height"], 3776.6e-6, places=12)
        self.assertAlmostEqual(reg["z"], 1250.0e-6, places=12)

    def test_08_load_mutating_hardware_state_is_detected_and_reported(self):
        for mutation in ("optics", "position"):
            dev = SimulatedTileDevice(load_mutates_hardware=mutation)
            prep = _prepare_ok(dev)
            self.assertTrue(prep["hardware_changed_on_load"])
            self.assertTrue(len(prep["hardware_changes"]) >= 1)
            self.assertTrue(any("Load 实验后检测到设备状态变化" in w for w in prep["warnings"]))

    def test_09_permission_denied_does_not_retry_other_write_api(self):
        dev = SimulatedTileDevice(tile_scenario="permission_denied")
        with self.assertRaises(Exception):
            _prepare_ok(dev)
        self.assertEqual(dev.call_counts["AddRectangleTileRegion"], 0)

    def test_10_normal_2x2_tile_scan_lossless_export_and_timings(self):
        dev = SimulatedTileDevice(api_version="v1beta", tile_scenario="normal_2x2")
        prep = _prepare_ok(dev)
        with tempfile.TemporaryDirectory() as tmp:
            rep = run_tile_scan_trial(dev, prep, output_dir=tmp, safety_confirmed=True)
            self.assertEqual(rep["verdict"], "complete")
            self.assertEqual(rep["received_tiles_count"], 4)
            self.assertEqual(rep["file_save_status"], "saved")
            self.assertIsNotNone(rep["estimate_30x30mm"])
            self.assertEqual(rep["estimate_30x30mm"]["assumed_tiles"], 221)
            # Verify all required files exist
            out_dir = Path(rep["output_dir"])
            for fname in ("report.json", "tiles.csv", "rpc_log.txt", "experiment_metadata.json"):
                self.assertTrue((out_dir / fname).is_file(), f"missing {fname}")
            for i in range(4):
                tif = out_dir / f"M00{i}.tif"
                self.assertTrue(tif.is_file())
                arr = tifffile.imread(tif)
                self.assertEqual(arr.shape, (112, 144))
                self.assertEqual(arr.dtype.name, "uint8")  # raw bit depth preserved
            # Verify CSV rows
            with (out_dir / "tiles.csv").open(encoding="utf-8-sig") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 4)
            # Verify timings keys exist
            for tk in (
                "load_s",
                "clone_s",
                "tile_region_config_s",
                "stream_subscribe_s",
                "run_experiment_rpc_s",
                "first_frame_s",
                "mean_tile_interval_s",
                "actual_experiment_s",
                "disk_save_s",
                "total_test_s",
            ):
                self.assertIn(tk, rep["timings_s"])

    def test_11_out_of_order_missing_duplicate_foreign_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Out-of-order (still complete 4 distinct valid tiles)
            dev_ooo = SimulatedTileDevice(tile_scenario="out_of_order")
            rep_ooo = run_tile_scan_trial(
                dev_ooo, _prepare_ok(dev_ooo), output_dir=tmp, safety_confirmed=True
            )
            self.assertEqual(rep_ooo["verdict"], "complete")
            self.assertTrue(rep_ooo["out_of_order_received"])

            # Missing tile -> partial, NOT complete
            dev_miss = SimulatedTileDevice(tile_scenario="missing_tile")
            rep_miss = run_tile_scan_trial(
                dev_miss, _prepare_ok(dev_miss), output_dir=tmp, safety_confirmed=True
            )
            self.assertEqual(rep_miss["verdict"], "partial")
            self.assertEqual(rep_miss["missing_tile_indices"], [2])

            # Duplicate tile -> unique filenames (no overwrite), partial
            dev_dup = SimulatedTileDevice(tile_scenario="duplicate_tile")
            rep_dup = run_tile_scan_trial(
                dev_dup, _prepare_ok(dev_dup), output_dir=tmp, safety_confirmed=True
            )
            self.assertEqual(rep_dup["verdict"], "partial")
            self.assertEqual(rep_dup["duplicate_tile_indices"], [1])
            names = [t["filename"] for t in rep_dup["tiles"]]
            self.assertEqual(len(names), len(set(names)))
            self.assertIn("M001_dup1.tif", names)

            # Foreign/historical frame filtered cleanly
            dev_for = SimulatedTileDevice(tile_scenario="foreign_frame")
            rep_for = run_tile_scan_trial(
                dev_for, _prepare_ok(dev_for), output_dir=tmp, safety_confirmed=True
            )
            self.assertEqual(rep_for["ignored_foreign_frames"], 1)
            self.assertEqual(rep_for["received_tiles_count"], 4)
            self.assertEqual(rep_for["verdict"], "complete")

    def test_12_no_xy_invalid_cal_partial_frame_and_single_composite(self):
        with tempfile.TemporaryDirectory() as tmp:
            for sc, check_field in (
                ("no_xy", "missing_xy_count"),
                ("invalid_calibration", "invalid_calibration_count"),
                ("partial_frame", "partial_frames_count"),
            ):
                dev = SimulatedTileDevice(tile_scenario=sc)
                rep = run_tile_scan_trial(
                    dev, _prepare_ok(dev), output_dir=tmp, safety_confirmed=True
                )
                self.assertNotEqual(rep["verdict"], "complete", f"{sc} must not report complete")
                self.assertGreater(rep[check_field], 0)

            # Single stitched composite image
            dev_comp = SimulatedTileDevice(tile_scenario="single_composite")
            rep_comp = run_tile_scan_trial(
                dev_comp, _prepare_ok(dev_comp), output_dir=tmp, safety_confirmed=True
            )
            self.assertTrue(rep_comp["single_composite_suspected"])
            self.assertEqual(rep_comp["verdict"], "partial")
            self.assertIsNotNone(rep_comp["zen_image_output_path"])

    def test_13_timeout_stream_drop_unknown_status_stop_and_file_save_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Timeout -> requires_recovery_verification
            dev_to = SimulatedTileDevice(tile_scenario="timeout")
            rep_to = run_tile_scan_trial(
                dev_to, _prepare_ok(dev_to), output_dir=tmp, timeout_s=0.15, safety_confirmed=True
            )
            self.assertEqual(rep_to["completion_state"], "timeout")
            self.assertTrue(rep_to["requires_recovery_verification"])
            self.assertNotEqual(rep_to["verdict"], "complete")

            # Stream drop -> never complete, requires recovery
            dev_sd = SimulatedTileDevice(tile_scenario="stream_drop")
            rep_sd = run_tile_scan_trial(
                dev_sd, _prepare_ok(dev_sd), output_dir=tmp, safety_confirmed=True
            )
            self.assertNotEqual(rep_sd["verdict"], "complete")
            self.assertTrue(rep_sd["requires_recovery_verification"])

            # Unknown end status -> requires recovery
            dev_us = SimulatedTileDevice(tile_scenario="unknown_end_status")
            rep_us = run_tile_scan_trial(
                dev_us, _prepare_ok(dev_us), output_dir=tmp, safety_confirmed=True
            )
            self.assertEqual(rep_us["completion_state"], "unknown_end_status")
            self.assertTrue(rep_us["requires_recovery_verification"])

            # Software stop
            dev_st = SimulatedTileDevice(tile_scenario="timeout")
            ev = Event()
            ev.set()
            rep_st = run_tile_scan_trial(
                dev_st, _prepare_ok(dev_st), output_dir=tmp, stop_event=ev, safety_confirmed=True
            )
            self.assertEqual(rep_st["verdict"], "stopped")

            # File save failure -> degrades verdict
            dev_fs = SimulatedTileDevice(tile_scenario="normal_2x2")
            with patch("zen_hardware.tiles_capture._write_tile_tiff", side_effect=OSError("disk full")):
                rep_fs = run_tile_scan_trial(
                    dev_fs, _prepare_ok(dev_fs), output_dir=tmp, safety_confirmed=True
                )
            self.assertEqual(rep_fs["file_save_status"], "failed")
            self.assertNotEqual(rep_fs["verdict"], "complete")

    def test_14_recovery_lock_blocks_prepare_and_trial_and_large_region_blocked(self):
        dev = SimulatedTileDevice()
        with self.assertRaises(TileCapabilityError):
            _prepare_ok(dev, recovery_locked=True)
        prep = _prepare_ok(dev)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TileCapabilityError):
                run_tile_scan_trial(
                    dev, prep, output_dir=tmp, recovery_locked=True, safety_confirmed=True
                )
            # 30x30 mm direct scan blocked on first small-region verification
            prep_big = _prepare_ok(dev, width_um=30000.0, height_um=30000.0)
            with self.assertRaises(ValueError):
                run_tile_scan_trial(
                    dev, prep_big, output_dir=tmp, safety_confirmed=True
                )


class TileVerifyDialogQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from test_zen_qt_smoke import _app

        _app()

    def setUp(self):
        from zen_qt.app import WorkbenchWindow

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = WorkbenchWindow(Path(self.tmp.name) / "data")
        self.w.z_timer.stop()
        self.addCleanup(self._close)

    def _close(self):
        from test_zen_qt_smoke import _wait

        if self.w.workflow and self.w.workflow.busy:
            self.w.stop()
            _wait(lambda: not self.w.workflow.busy)
        self.w.close()

    def test_hardware_entry_and_full_3_stage_simulated_dialog(self):
        from test_zen_qt_smoke import _app, _wait
        from zen_qt.pages.tile_verify import TileVerifyDialog

        self.w.connect_demo("sequence")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        hw = self.w.pages["hardware"]
        self.assertTrue(hasattr(hw, "tile_verify_button"))

        dlg = TileVerifyDialog(hw, self.w)
        dlg.show()
        _app().processEvents()

        # Stage 1: read-only probe
        dlg.run_probe()
        self.assertTrue(_wait(lambda: dlg._probe_report is not None and not dlg._busy, 15))
        self.assertGreaterEqual(dlg.matrix_table.rowCount(), 16)
        self.assertFalse(dlg._probe_report["device_write_calls_performed"])

        # Stage 2: prepare clone
        dlg.load_confirm_box.setChecked(True)
        dlg.run_prepare()
        self.assertTrue(_wait(lambda: dlg._prepared is not None and not dlg._busy, 15))
        self.assertEqual(dlg._prepared["state"], "prepared_only")
        self.assertFalse(dlg._prepared["scan_started"])

        # Parameter edit invalidates prepared clone
        dlg.width_edit.setText("4800")
        self.assertIsNone(dlg._prepared)
        dlg.run_prepare()
        self.assertTrue(_wait(lambda: dlg._prepared is not None and not dlg._busy, 15))

        # Stage 3: small-region trial (duplicate click prevented)
        dlg.output_dir_edit.setText(str(Path(self.tmp.name) / "tile_out"))
        dlg.scan_confirm_box.setChecked(True)
        dlg.run_trial()
        dlg.run_trial()  # duplicate click must be ignored
        self.assertTrue(_wait(lambda: dlg._trial_report is not None and not dlg._busy, 20))
        self.assertEqual(dlg._trial_report["verdict"], "complete")
        self.assertEqual(dlg.tile_table.rowCount(), 4)
        self.assertFalse(dlg.preview_label.pixmap().isNull())
        dlg.close()

    def test_no_xy_dialog_allows_stage1_and_disables_stage3(self):
        from test_zen_qt_smoke import _app, _wait
        from zen_qt.pages.tile_verify import TileVerifyDialog

        self.w.set_xy_mode("no_xy")
        self.w.connect_demo("marks")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        dlg = TileVerifyDialog(self.w.pages["hardware"], self.w)
        dlg.show()
        _app().processEvents()
        dlg.run_probe()
        self.assertTrue(_wait(lambda: dlg._probe_report is not None and not dlg._busy, 15))
        self.assertFalse(dlg._probe_report["xy_enabled"])
        self.assertFalse(dlg.start_trial_button.isEnabled())
        dlg.close()


if __name__ == "__main__":
    unittest.main()
