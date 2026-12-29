"""UI contracts for preview, explicit step scope, live charts and window chrome."""

import tempfile, unittest
from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox
from test_zen_qt_smoke import _app, _wait
from zen_qt.app import WorkbenchWindow
from zen_steps import make_step


class ProgramUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _app()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = WorkbenchWindow(Path(self.tmp.name) / "data")
        self.w.z_timer.stop()
        self.p = self.w.pages["recipes"]
        self.p.seed_demo()
        self.c = self.w.pages["sequence"]
        self.addCleanup(self.cleanup)

    def cleanup(self):
        if self.w.workflow and self.w.workflow.busy:
            self.w.stop()
            _wait(lambda: not self.w.workflow.busy)
        self.p._dirty = False
        self.w.close()

    def select(self, **kw):
        self.c.select_recipe(self.p.current_id, self.p.current_rev, **kw)

    def test_actual_window_is_frameless_and_brand_is_lsm(self):
        self.assertTrue(self.w.windowFlags() & Qt.FramelessWindowHint)
        self.assertIn("LSM测量工作站", self.w.windowTitle())
        self.assertEqual(self.c.tabs.count(), 4)
        self.assertFalse(self.c.tabs.isTabVisible(self.c.image_tab))
        self.assertTrue(
            self.w.chrome.edges(
                __import__("PySide6.QtCore", fromlist=["QPoint"]).QPoint(1, 1)
            )
            & Qt.LeftEdge
        )

    def test_invalid_draft_preview_is_visible_without_connection(self):
        self.p._body["program_steps"][0]["params"]["experiment"] = ""
        self.p.mark_dirty()
        self.assertTrue(self.p.save_new_version())
        self.select(mode="production")
        self.assertEqual(
            self.c.steps.topLevelItemCount(), len(self.p._body["program_steps"])
        )
        self.c.preflight()
        self.assertIsNone(self.c._checked)
        self.assertGreater(self.c.steps.topLevelItemCount(), 0)

    def test_single_move_never_implicitly_loads_experiment(self):
        target = next(n for n in self.p._body["program_steps"] if n["kind"] == "move_z")
        self.select(step=target["step_id"])
        plan = self.c.build_plan()
        self.assertEqual([n["kind"] for n in plan.steps], ["move_z"])
        self.assertEqual(self.c.steps.topLevelItemCount(), 1)

    def test_single_capture_displays_its_explicit_load_and_nothing_else(self):
        target = next(
            n for n in self.p._body["program_steps"] if n["kind"] == "capture_upper"
        )
        self.select(step=target["step_id"])
        self.assertEqual(
            [n["kind"] for n in self.c.build_plan().steps],
            ["load_experiment", "capture_upper"],
        )
        self.assertEqual(self.c.steps.topLevelItemCount(), 2)
        load = next(
            n
            for n in reversed(self.p._body["program_steps"])
            if n["kind"] == "load_experiment"
        )
        self.select(step=load["step_id"], from_here=True)
        plan = self.c.build_plan()
        self.assertEqual(plan.steps[0]["step_id"], load["step_id"])
        self.assertEqual(sum(n["kind"] == "load_experiment" for n in plan.steps), 1)

    def test_from_here_revalidates_missing_results_and_shows_actual_scope(self):
        target = next(
            n for n in self.p._body["program_steps"] if n["kind"] == "angle_gate"
        )
        self.select(step=target["step_id"], from_here=True)
        with self.assertRaises(ValueError):
            self.c.build_plan()
        self.assertEqual(
            self.c.steps.topLevelItemCount(), len(self.p._body["program_steps"]) - 1
        )

    def test_measured_scatter_uses_real_event_z_and_new_recipe_clears_it(self):
        self.select()
        sid = self.p._body["program_steps"][0]["step_id"]
        self.c.on_workflow_event("measurement_begin", [{"step_id": sid}], None)
        self.c.on_workflow_event(
            "measurement_point",
            [{"step_id": sid, "x_um": 3, "y_um": 4, "z_um": 123.456}],
            None,
        )
        self.assertEqual(self.c.measure.samples[sid][0]["z_um"], 123.456)
        self.p.seed_demo()
        self.select()
        self.assertEqual(self.c.measure.samples, {})

    def test_no_xy_configuration_allows_pair_program_and_blocks_xy(self):
        self.w.xy_mode = "no_xy"
        self.w.connect_demo("sequence")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        self.p._body["program_steps"] = [
            make_step("load_experiment", experiment="Upper"),
            make_step("capture_upper"),
        ]
        self.p.mark_dirty()
        self.assertTrue(self.p.save_new_version())
        self.select(mode="simulation")
        self.w.sample_edit.setText("W1")
        self.w.operator_edit.setText("E1")
        self.c.preflight()
        self.assertTrue(_wait(lambda: self.c._checked is not None))
        self.assertFalse(self.w.workflow.xy_enabled)

    def test_gain_is_configurable_but_not_executable(self):
        self.p.add_kind("set_gain")
        step = self.p._body["program_steps"][-1]
        self.assertEqual(step["kind"], "set_gain")
        self.assertIn("value", self.p.param_edits)
        step["params"].update(channel="1", value=500)
        self.p.mark_dirty()
        self.assertTrue(self.p.save_new_version())
        self.select()
        with self.assertRaisesRegex(ValueError, "主增益"):
            self.c.build_plan()

    def test_measure_angle_scan_mode_toggle_shows_interval_and_roi_area_px(self):
        step = self.p._body["program_steps"][0]
        self.assertEqual(step["kind"], "measure_angle")
        self.p._selected_step_id = step["step_id"]
        self.p.refresh_params()
        self.assertNotIn("interval_um", self.p.param_edits)
        self.assertNotIn("roi_area_px", self.p.param_edits)
        self.assertIsNone(self.p.findChild(QCheckBox, "zstack_xy_registration"))
        step["params"]["scan_mode"] = "zstack"
        self.p.refresh_params()
        self.assertIn("interval_um", self.p.param_edits)
        self.assertIn("roi_area_px", self.p.param_edits)
        self.p.param_edits["interval_um"].setText("1.0")
        self.p.param_edits["roi_area_px"].setText("100")
        enable = self.p.findChild(QCheckBox, "zstack_xy_registration")
        self.assertFalse(enable.isChecked())
        enable.setChecked(True)
        _wait(lambda: "xx" in self.p.param_edits)
        for field, value in {"xx": 0, "xy": -1, "yx": 1, "yy": 0, "offset_x_um": 3}.items():
            self.p.param_edits[field].setText(str(value))
        self.p.mark_dirty()
        self.assertTrue(self.p.save_new_version())
        self.select()
        plan = self.c.build_plan()
        self.assertFalse(self.c.include_mip.isHidden())
        previous = self.c.fingerprint()
        self.c.include_mip.setChecked(False)
        self.assertNotEqual(previous, self.c.fingerprint())
        self.assertEqual(plan.steps[0]["params"]["scan_mode"], "zstack")
        self.assertEqual(plan.steps[0]["params"]["interval_um"], 1.0)
        self.assertEqual(plan.steps[0]["params"]["roi_area_px"], 100)
        self.assertEqual(plan.steps[0]["params"]["zstack_xy_registration"], {
            "xx": 0.0, "xy": -1.0, "yx": 1.0, "yy": 0.0,
            "offset_x_um": 3.0, "offset_y_um": 0.0,
        })

    def test_zstack_mip_preview_updates_and_clears_on_reset(self):
        import numpy as np, tifffile

        mip_path = Path(self.tmp.name) / "mip.tif"
        arr = np.arange(120, dtype=np.uint16).reshape(10, 12) * 100
        tifffile.imwrite(mip_path, arr)
        self.assertFalse(self.c.mip_preview.isVisible())
        self.c.on_workflow_event(
            "zstack_mip",
            [
                {
                    "mip_path": str(mip_path),
                    "planes": 7,
                    "z_um": 102.345,
                    "mip_stats": {"width": 12, "height": 10},
                }
            ],
            None,
        )
        self.assertEqual(self.c.mip_preview.mip_path, str(mip_path))
        self.assertFalse(self.c.mip_preview.thumb.pixmap().isNull())
        self.assertIn("102.345", self.c.mip_preview.info.text())
        viewer = self.c.mip_preview
        viewer.wide.click()
        self.assertTrue(viewer.wide.isChecked())
        self.assertFalse(self.c.stop_button.isHidden())
        viewer.wide.click()
        viewer.review(0)
        self.c.on_workflow_event("zstack_mip", [dict(mip_path=str(mip_path),
            view_label="P02 · Z2", z_um=333.0)], None)
        self.assertEqual(viewer.selector.currentIndex(), 0)
        self.assertIn("102.345", viewer.info.text())
        viewer.follow.setChecked(True)
        self.assertEqual(viewer.selector.currentText(), "P02 · Z2")
        self.assertIn("333.000", viewer.info.text())
        viewer.mode_combo.setCurrentIndex(2)
        self.assertIsNone(viewer.thumb)
        self.assertIn("不可用", viewer.info.text())
        self.c.on_workflow_event("af_photo", [dict(photo_path=str(mip_path), view_label="P01 · AF")], None)
        self.assertEqual(viewer.mode_combo.currentData(), "photo")
        self.assertIn("单帧", viewer.info.text())
        self.assertFalse(viewer.thumb.pixmap().isNull())
        self.c._hold_tab(0)
        self.c.tabs.setCurrentIndex(0)
        self.c.on_workflow_event("zstack_mip", [dict(mip_path=str(mip_path))], None)
        self.assertEqual(self.c.tabs.currentIndex(), 0)
        self.c.reset_result()
        self.assertEqual(viewer.selector.count(), 0)
        self.assertIsNone(self.c.mip_preview.mip_path)
        self.assertFalse(self.c.mip_preview.isVisible())

    def test_space_optimization_layout_targets_and_persistence(self):
        import numpy as np, tifffile

        self.w.resize(1366, 768)
        self.w.show()
        _app().processEvents()
        # 1. Slim primary navigation rail (68-76px) with short labels & full tooltips
        self.assertTrue(68 <= self.w.nav_rail.width() <= 76, self.w.nav_rail.width())
        expected_nav = {
            "sequence": "测量",
            "recipes": "配方",
            "device": "设备",
            "records": "记录",
            "settings": "设置",
        }
        for key, label_text in expected_nav.items():
            btn = self.w.nav_buttons[key]
            self.assertEqual(btn.text(), label_text)
            self.assertFalse(btn.icon().isNull())
            self.assertTrue(len(btn.toolTip()) > len(label_text))
        # 2. Task panel default width (240-260px), collapsible to 24-32px rail, no horizontal scrollbars
        self.assertTrue(240 <= self.c.task_scroll.width() <= 260, self.c.task_scroll.width())
        self.assertEqual(self.w.page_containers["sequence"].horizontalScrollBar().maximum(), 0)
        self.assertEqual(self.c.task_scroll.horizontalScrollBar().maximum(), 0)
        self.assertTrue(self.w.dock.collapsed)
        # 3. Center viewport >= 950px, image viewport height >= 400px, wide mode width >= 1200px
        self.assertGreaterEqual(self.c.center_panel.width(), 950)
        mip_path = Path(self.tmp.name) / "layout_mip.tif"
        tifffile.imwrite(mip_path, np.zeros((120, 160), dtype=np.uint16))
        self.c.on_workflow_event("zstack_mip", [dict(mip_path=str(mip_path), planes=5, z_um=100.0)], None)
        _app().processEvents()
        self.assertGreaterEqual(self.c.mip_preview.view.height(), 400)
        self.c.set_task_collapsed(True)
        _app().processEvents()
        self.assertTrue(24 <= self.c.task_rail.width() <= 32, self.c.task_rail.width())
        self.assertTrue(self.c.task_rail.isVisible())
        self.assertFalse(self.c.task_scroll.isVisible())
        self.c.set_task_collapsed(False)
        _app().processEvents()
        self.c.mip_preview.wide.click()
        _app().processEvents()
        self.assertGreaterEqual(self.c.mip_preview.view.width(), 1200)
        self.assertFalse(self.c.stop_button.isHidden())
        self.c.mip_preview.wide.click()
        # 4. Persistence of collapsed state and custom width across restarts
        self.c._task_width = 256
        self.c.set_task_collapsed(True)
        w2 = WorkbenchWindow(Path(self.tmp.name) / "data")
        w2.z_timer.stop()
        try:
            c2 = w2.pages["sequence"]
            self.assertEqual(c2._task_width, 256)
            self.assertTrue(c2._task_collapsed)
        finally:
            w2.pages["recipes"]._dirty = False
            w2.close()




class ResultsPanelTests(unittest.TestCase):
    def test_point_scope_partial_and_stats(self):
        _app()
        from zen_qt.pages.results_panel import ResultsPanel
        p=ResultsPanel()
        h=make_step('measure_heights',surface_count=2)
        sid=h['step_id']
        body={'program_steps':[h],'result_display':{sid+':Z1_um':{'visible':False},sid+':Z2_um':{'name':'C 面','digits':1}}}
        r={'steps':[dict(step_id=sid,path=sid,title='测高',kind='measure_heights',state='running')],'height_scans':{sid:{'rows':[dict(point_no=4,status='complete',Z2_um=24.32),dict(point_no=1,status='running')]}}}
        p.update_report(body,r)
        self.assertEqual(p.table.item(1,0).text(),'C 面')
        self.assertEqual(p.table.item(1,1).text(),'—')
        p.scope.setCurrentIndex(1)
        self.assertEqual(p.table.item(1,1).text(),'24.3')
        p.scope.setCurrentIndex(0)
        p.stat.setCurrentIndex(1)
        self.assertEqual(p.table.item(1,1).text(),'24.3')
        p.update_report(body,{})
        self.assertEqual(p.table.item(1,1).text(),'—')
        self.assertEqual(p.stat.currentIndex(),0)
