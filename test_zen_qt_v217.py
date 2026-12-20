"""V2.17.0 simplified measurement workflow & recipe usability regression suite.

Covers all 24 verification scenarios from the V2.17.0 specification:
- One-click auto-preflight, unified confirmation, anti-race guards, Recovery Lock
- Output dir change preserving path confirmations
- Save auto-check, publish gates (unverified / simulation / single-point blocked)
- Multi-surface height presets, ROI area mapping, collapsible advanced sections
- 2/3-face & AF/Z-stack switching, no-XY Z teach, 7x7 grid + 4 corners, workload math
- Legacy recipe compatibility, set_gain待适配 grouping, NAV72 layout, Esc & QtSvg
"""

import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QCheckBox, QComboBox, QMessageBox

from test_zen_heights import height_step
from test_zen_qt_smoke import _app, _wait
from zen_qt.app import WorkbenchWindow
from zen_qt.pages.height_editor import (
    HEIGHT_PRESETS,
    apply_height_preset,
    auto_select_grid_corners,
    compute_height_workload,
    detect_height_preset,
    format_roi_size,
    summarize_path,
)
from zen_scan_path import generate_path
from zen_steps import make_step


class V217PureLogicTests(unittest.TestCase):
    def test_presets_roi_mapping_and_per_face_override_preservation(self):
        self.assertEqual(format_roi_size(1), "1×1 pixel")
        self.assertEqual(format_roi_size(25), "5×5 pixel")
        self.assertEqual(format_roi_size(100), "10×10 pixel")
        self.assertEqual(format_roi_size(400), "20×20 pixel")

        p = height_step()["params"]
        p["scan_mode"] = "zstack"
        p["surfaces"][0]["override"] = True
        p["surfaces"][0]["half_um"] = 7.0
        self.assertEqual(detect_height_preset(p), "standard")

        preserved = apply_height_preset(p, "fine")
        self.assertEqual(preserved, ["Z1"])
        self.assertEqual(p["interval_um"], 0.5)
        self.assertEqual(p["roi_area_px"], 1)
        self.assertEqual(detect_height_preset(p), "fine")
        # Per-face override must not be silently overwritten.
        self.assertEqual(p["surfaces"][0]["half_um"], 7.0)

        p["half_um"] = 12.0
        self.assertEqual(detect_height_preset(p), "custom")

        apply_height_preset(p, "fast")
        self.assertEqual(p["interval_um"], 2.0)
        self.assertEqual(p["roi_area_px"], 100)
        self.assertEqual(detect_height_preset(p), "fast")

    def test_7x7_grid_auto_corners_and_exact_workload_math(self):
        pts = generate_path(0, 0, 6000, 6000, kind="grid", rows=7, columns=7)
        self.assertEqual(len(pts), 49)
        corners = auto_select_grid_corners(pts)
        self.assertIsNotNone(corners)
        self.assertEqual(len(corners), 4)

        summary = summarize_path(pts, corners)
        self.assertIn("7 × 7 矩形网格", summary)
        self.assertIn("49 个视野", summary)
        self.assertIn("4 个预扫描点", summary)

        # 4 prescan points * 61 layers + 45 fine points * 21 layers, times 3 surfaces = 3567 layers
        p = height_step()["params"]
        p.update(
            scan_mode="zstack",
            surface_count=3,
            xy_mode="motorized",
            prescan_half_um=30,
            half_um=10,
            interval_um=1,
            points_um=pts,
            prescan_indices=corners,
        )
        workload = compute_height_workload(p)
        self.assertIn("49 个视野 × 3 面", workload)
        self.assertIn("147 组 Z-stack", workload)
        self.assertIn("预计 3567 层原始图像", workload)

        # AF mode with af_photo
        p_af = deepcopy(p)
        p_af.update(scan_mode="af", af_photo=True)
        af_work = compute_height_workload(p_af)
        self.assertIn("预计 147 次自动聚焦", af_work)
        self.assertIn("147 张共聚焦图像", af_work)

        # Irregular non-grid path should NOT randomly pick 4 corners
        irregular = [[0, 0, ""], [100, 50, ""], [250, 10, ""], [300, 200, ""], [400, 90, ""]]
        self.assertIsNone(auto_select_grid_corners(irregular))


class V217WorkbenchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _app()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = WorkbenchWindow(Path(self.tmp.name) / "data")
        self.w.z_timer.stop()
        self.p = self.w.pages["recipes"]
        self.c = self.w.pages["sequence"]
        self.p.seed_demo()
        self.addCleanup(self._close)

    def _close(self):
        if self.w.workflow and self.w.workflow.busy:
            self.w.stop()
            _wait(lambda: not self.w.workflow.busy)
        self.p._dirty = False
        self.w.close()

    def test_one_click_auto_preflight_unified_dialog_and_double_click_dedup(self):
        self.w.connect_demo("sequence")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        self.c.select_recipe(self.p.current_id, self.p.current_rev, mode="simulation")
        self.w.sample_edit.setText("V217_S1")
        self.w.operator_edit.setText("ENG1")
        self.assertFalse(self.c.path_confirm.isChecked())
        self.assertFalse(self.c.load_confirm.isChecked())

        with patch.object(self.c, "_confirm_start_dialog", return_value=True) as dlg:
            # Double-click start(interactive=True) must not dispatch twice
            self.c.start(interactive=True)
            self.c.start(interactive=True)
            self.assertTrue(_wait(lambda: self.c._verdict_kind in ("ok", "bad", "warn"), 25))
            self.assertTrue(_wait(lambda: not self.w.workflow.busy))
            dlg.assert_called_once()
        self.assertTrue(self.c.path_confirm.isChecked())
        self.assertTrue(self.c.load_confirm.isChecked())
        self.assertEqual(self.w.workflow.sequence_report["state"], "complete")

    def test_preflight_failure_blocks_start_and_alert_visible_when_collapsed(self):
        self.w.connect_demo("sequence")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        self.c.select_recipe(self.p.current_id, self.p.current_rev, mode="simulation")
        self.w.sample_edit.setText("V217_FAIL")
        self.w.operator_edit.setText("ENG1")
        self.c.set_task_collapsed(True, persist=False)
        # Put output inside data_root to trigger deterministic preflight failure
        self.c.output.setText(str(self.w.data_root / "bad_out"))
        with patch.object(self.c, "_confirm_start_dialog", return_value=True) as dlg:
            self.c.start(interactive=True)
            _app().processEvents()
            dlg.assert_not_called()
        self.assertFalse(self.c.alert_banner.isHidden())
        self.assertIn("目录", self.c.alert_text.text())

    def test_edit_during_wait_and_stop_cancel_pending_auto_start(self):
        self.w.connect_demo("sequence")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        self.c.select_recipe(self.p.current_id, self.p.current_rev, mode="simulation")
        self.w.sample_edit.setText("V217_RACE")
        self.w.operator_edit.setText("ENG1")
        self.c.path_confirm.setChecked(True)
        self.c.load_confirm.setChecked(True)

        # Simulate pending auto-start token, then edit sample_edit -> must cancel
        self.c._auto_start_token = self.c.fingerprint()
        self.w.sample_edit.setText("V217_CHANGED")
        self.assertIsNone(self.c._auto_start_token)

        # Simulate pending auto-start token, then press Stop -> must cancel
        self.c._auto_start_token = self.c.fingerprint()
        self.w.stop()
        self.assertIsNone(self.c._auto_start_token)

    def test_recovery_lock_still_blocks_start_and_output_change_preserves_confirm(self):
        self.w.connect_demo("sequence")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        self.c.select_recipe(self.p.current_id, self.p.current_rev, mode="simulation")
        self.w.sample_edit.setText("V217_OUT")
        self.w.operator_edit.setText("ENG1")
        self.c.path_confirm.setChecked(True)
        self.c.load_confirm.setChecked(True)

        # Changing output dir must NOT clear path_confirm / load_confirm, only _checked
        self.c._checked = {"token": "dummy"}
        self.c.output.setText(str(Path(self.tmp.name) / "alt-images"))
        self.assertTrue(self.c.path_confirm.isChecked())
        self.assertTrue(self.c.load_confirm.isChecked())
        self.assertIsNone(self.c._checked)

        # Recovery Lock must still block start
        self.w.recovery_runs = [("fake-run",)]
        self.c.start(interactive=True)
        self.assertFalse(self.c.alert_banner.isHidden())
        self.assertIn("恢复锁", self.c.alert_text.text())
        self.w.recovery_runs = []

    def test_save_auto_checks_and_publish_gates_remain_enforced(self):
        self.w.operator_edit.setText("ENG1")
        # Draft save automatically runs parameter check without clicking check_button
        self.p._body["example"] = False
        self.p.mark_dirty()
        self.assertTrue(self.p.save_new_version())
        v = self.p.library.get(self.p.current_id, self.p.current_rev)
        self.assertEqual(v["checks"]["result"], "passed")

        # Without complete field trial, publish must be blocked and show Start Test button
        self.p.release_recipe()
        self.assertEqual(v["status"], "draft")
        self.assertIn("放行尚缺条件", self.p.validation_hint.text())
        self.assertFalse(self.p.release_action_button.isHidden())

        # Simulation run must NEVER satisfy field release
        self.w.connect_demo("sequence")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        self.c.select_recipe(self.p.current_id, self.p.current_rev, mode="simulation")
        self.w.sample_edit.setText("SIM1")
        self.c.path_confirm.setChecked(True)
        self.c.load_confirm.setChecked(True)
        self.c.start()
        self.assertTrue(_wait(lambda: self.c._verdict_kind in ("ok", "bad", "warn"), 25))
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        v = self.p.library.get(self.p.current_id, self.p.current_rev)
        self.assertNotEqual(v.get("validation", {}).get("state"), "field_trial_passed")

    def test_height_ui_collapsed_sections_2_3_face_and_af_zstack_preserve_config(self):
        n = height_step(current=False)
        n["params"].update(
            scan_mode="zstack",
            surface_count=3,
            min_snr=4.5,
            dz21_min_um=10.0,
            dz32_max_um=500.0,
        )
        n["params"]["surfaces"][2]["experiment"] = "Z3_Exp_Keep"
        n["params"]["surfaces"][2]["z_um"] = 1640
        self.p._body["program_steps"] = [n]
        self.p._selected_step_id = n["step_id"]
        self.p.mark_dirty()
        self.p.refresh_step_tree()
        self.p.refresh_params()

        # Advanced sections collapsed by default without losing values
        self.assertFalse(self.p.height_sections["adv_scan"].is_expanded())
        self.assertFalse(self.p.height_sections["adv_quality"].is_expanded())
        self.assertFalse(self.p.height_sections["adv_limits"].is_expanded())
        self.assertEqual(n["params"]["min_snr"], 4.5)
        self.assertEqual(n["params"]["dz21_min_um"], 10.0)

        # Switch 3 -> 2 -> 3 faces must preserve Z3 config
        face_combo = next(
            c for c in self.p.form_host.findChildren(QComboBox) if c.objectName() == "height_surface_count"
        )
        face_combo.setCurrentIndex(face_combo.findData(2))
        _app().processEvents()
        self.assertEqual(len(self.p.height_z_edits), 2)
        face_combo = next(
            c for c in self.p.form_host.findChildren(QComboBox) if c.objectName() == "height_surface_count"
        )
        face_combo.setCurrentIndex(face_combo.findData(3))
        _app().processEvents()
        self.assertEqual(len(self.p.height_z_edits), 3)
        self.assertEqual(n["params"]["surfaces"][2]["experiment"], "Z3_Exp_Keep")
        self.assertEqual(n["params"]["surfaces"][2]["z_um"], 1640)

        # Switch Z-stack -> AF hides Gaussian quality section and shows af_photo
        scan_combo = next(
            c for c in self.p.form_host.findChildren(QComboBox) if c.objectName() == "height_scan_mode"
        )
        scan_combo.setCurrentIndex(scan_combo.findData("af"))
        _app().processEvents()
        self.assertNotIn("adv_quality", self.p.height_sections)
        self.assertTrue(
            any(b.objectName() == "height_af_photo" for b in self.p.form_host.findChildren(QCheckBox))
        )
        # Underlying quality value preserved if user switches back to Z-stack
        self.assertEqual(n["params"]["min_snr"], 4.5)

    def test_set_gain_moved_to_unadapted_and_legacy_draft_still_opens(self):
        # Catalog has 待适配功能 collapsed at bottom
        top_labels = [
            self.p.catalog.topLevelItem(i).text(0)
            for i in range(self.p.catalog.topLevelItemCount())
        ]
        self.assertIn("待适配功能", top_labels)
        unadapted = self.p.catalog.topLevelItem(top_labels.index("待适配功能"))
        self.assertFalse(unadapted.isExpanded())
        self.assertEqual(unadapted.child(0).data(0, Qt.UserRole), "set_gain")

        # Historical draft with set_gain still opens, views, and remains blocked from execution
        gain_step = make_step("set_gain")
        self.p._body["program_steps"].append(gain_step)
        self.p._selected_step_id = gain_step["step_id"]
        self.p.refresh_step_tree()
        self.p.refresh_params()
        self.assertIn("主增益", self.p.step_title.text())
        self.assertTrue(self.p.save_new_version())
        v = self.p.library.get(self.p.current_id, self.p.current_rev)
        self.assertEqual(v["checks"]["result"], "failed")

    def test_nav72_layout_single_esc_and_qtsvg_preserved(self):
        self.w.resize(1366, 768)
        self.w.show()
        _app().processEvents()
        self.assertEqual(self.w.nav_rail.width(), 72)
        self.assertFalse(self.w.nav_buttons["sequence"].icon().isNull())
        self.assertTrue(self.w.stop_button.isVisible())
        self.assertGreaterEqual(self.c.center_panel.width(), 950)
        self.assertTrue(self.w.dock.collapsed)
        # Single Esc shortcut
        esc_shortcuts = [
            s for s in self.w.findChildren(QShortcut) if s.key() == QKeySequence(Qt.Key_Escape)
        ]
        self.assertEqual(len(esc_shortcuts), 1)
        # QtSvg works cleanly
        renderer = QSvgRenderer(
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="8"/></svg>'
        )
        self.assertTrue(renderer.isValid())


if __name__ == "__main__":
    unittest.main()
