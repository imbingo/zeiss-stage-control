"""Multi-face editing, guarded Z teaching and actual runtime/archive display."""

import tempfile, unittest, json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from PySide6.QtWidgets import QComboBox, QCheckBox, QMessageBox
from test_zen_qt_smoke import _app, _wait
from zen_qt.app import WorkbenchWindow
from test_zen_heights import height_step
from zen_stack_data import load_stack
from zen_heights import validate_height_trial


class HeightUiTests(unittest.TestCase):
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
        self.n = height_step(current=True)
        self.p._body["program_steps"] = [self.n]
        self.p._selected_step_id = self.n["step_id"]
        self.p.mark_dirty()
        self.p.refresh_step_tree()
        self.p.refresh_params()
        self.addCleanup(self.close)

    def close(self):
        if self.w.workflow and self.w.workflow.busy:
            self.w.stop()
            _wait(lambda: not self.w.workflow.busy)
        self.p._dirty = False
        self.w.close()

    def test_two_three_faces_and_override_controls_save(self):
        combo = next(
            c for c in self.p.form_host.findChildren(QComboBox) if c.findData(2) >= 0
        )
        combo.setCurrentIndex(combo.findData(2))
        _app().processEvents()
        self.assertEqual(len(self.p.height_z_edits), 2)
        box = next(
            b
            for b in self.p.form_host.findChildren(QCheckBox)
            if b.objectName() == "height_override_0"
        )
        box.click()
        _app().processEvents()
        self.assertTrue(self.n["params"]["surfaces"][0]["override"])
        self.assertTrue(self.p.save_new_version())
        self.p.check_recipe()
        version = self.p.library.get(self.p.current_id, self.p.current_rev)
        self.assertEqual(version["checks"]["result"], "passed")
        self.assertEqual(
            version["body"]["program_steps"][0]["params"]["surface_count"], 2
        )
        self.assertTrue(
            version["body"]["program_steps"][0]["params"]["surfaces"][0]["override"]
        )

    def test_no_xy_z_teach_and_late_response_rejected(self):
        self.w.set_xy_mode("no_xy")
        self.w.connect_demo("marks")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))

        def forbidden():
            raise AssertionError("must not read XY")

        self.w.workflow.device.read_xy = forbidden
        self.w.workflow.device.z = 42e-6
        self.p.teach_height_z(1)
        self.assertTrue(_wait(lambda: self.n["params"]["surfaces"][1]["z_um"] == 42))
        token = (
            self.p.current_id,
            self.p.current_rev,
            self.n["step_id"],
            1,
            json.dumps(self.n["params"], sort_keys=True),
        )
        self.n["params"]["surfaces"][1]["z_um"] = 50
        self.p.on_rpc_result(
            "heights_teach",
            dict(
                target=token,
                device=id(self.w.workflow.device),
                generation=getattr(self.w.workflow, "action_generation", 0),
                z=10e-6,
            ),
        )
        self.assertEqual(self.n["params"]["surfaces"][1]["z_um"], 50)
        self.assertEqual(self.w.workflow.device.z_moves, [])

    def run_current(self, fault=False, capture_transform=None):
        self.w.set_xy_mode("no_xy")
        self.w.connect_demo("sequence")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        if fault:
            original = self.w.workflow.device.autofocus

            def fail(timeout):
                if self.w.workflow.device.experiment == "Demo Z3":
                    raise TimeoutError("third face timeout")
                return original(timeout)

            self.w.workflow.device.autofocus = fail
        if capture_transform is not None:
            capture = self.w.workflow.device.capture_stack
            self.w.workflow.device.capture_stack = lambda *args: capture_transform(capture(*args))
        self.assertTrue(self.p.save_new_version())
        c = self.w.pages["sequence"]
        c.select_recipe(self.p.current_id, self.p.current_rev, mode="simulation")
        self.w.sample_edit.setText("HEIGHT1")
        self.w.operator_edit.setText("E1")
        c.path_confirm.setChecked(True)
        c.load_confirm.setChecked(True)
        c.start()
        self.assertTrue(_wait(lambda: c._verdict_kind in ("ok", "bad", "warn"), 30))
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        return c

    def test_current_scan_table_archive_and_new_task_reset(self):
        c = self.run_current()
        self.assertEqual(self.w.workflow.sequence_report["state"], "complete")
        self.assertEqual(c.heights.table.rowCount(), 1)
        self.assertIn("XY 未自动核验", c.heights.summary.text())
        self.assertIn("采集及安全 Z 返回完成", c.heights.summary.text())
        self.assertNotIn("待 SOMA", c.verdict.text())
        self.w.navigate("records")
        records = self.w.pages["records"]
        records.table.selectRow(0)
        _app().processEvents()
        self.assertEqual(records.height_view.table.rowCount(), 1)
        self.assertIn("多面高度", records.detail.text())
        records.height_view.update_report({})
        self.assertEqual(records.height_view.table.rowCount(), 0)
        self.w.sample_edit.setText("NEXT")
        self.assertEqual(c.heights.table.rowCount(), 0)

    def test_failed_surface_table_keeps_blanks_and_partial_status(self):
        c = self.run_current(fault=True)
        self.assertEqual(c._verdict_kind, "bad")
        fields = [
            c.heights.table.horizontalHeaderItem(i).text()
            for i in range(c.heights.table.columnCount())
        ]
        self.assertEqual(c.heights.table.item(0, fields.index("Z3 · µm")).text(), "")
        self.assertEqual(c.heights.table.item(0, fields.index("Z3−Z2 · µm")).text(), "")
        self.assertEqual(
            c.heights.table.item(0, fields.index("状态")).text(), "部分完成"
        )

    def test_zstack_roi_validity_and_rejection_codes_in_run_and_archive(self):
        self.n["params"].update(scan_mode="zstack", half_um=3)

        def weaken_first_roi(frames):
            weakened = []
            for index, frame in enumerate(frames):
                pixels = frame.array().copy()
                pixels[:10, :10] = 1001 if index == len(frames) // 2 else 1000
                weakened.append(replace(frame, data=pixels.tobytes()))
            return weakened

        c = self.run_current(capture_transform=weaken_first_roi)
        report = self.w.workflow.sequence_report
        self.assertEqual(report["state"], "complete", report.get("error"))
        scan, = report["height_scans"].values()
        self.assertEqual(scan["rows"][0]["faces"][0]["roi_rejection_counts"], {"low_prominence": 1})
        self.w.navigate("records")
        records = self.w.pages["records"]
        records.table.selectRow(0)
        _app().processEvents()
        for table in (c.heights.table, records.height_view.table):
            fields = [table.horizontalHeaderItem(i).text() for i in range(table.columnCount())]
            for face in scan["rows"][0]["faces"]:
                column = fields.index(f"Z{face['surface']} · 有效 ROI")
                self.assertEqual(table.item(0, column).text(), "107/108（low_prominence 1）")

    def test_cancel_dirty_single_point_preview_leaves_recipe_unchanged(self):
        self.assertTrue(self.p.save_new_version())
        identity = (self.p.current_id, self.p.current_rev)
        saved_hash = self.p.library.get(*identity)["content_sha256"]
        self.w.navigate("recipes")
        self.p.height_z_edits[0].setText("101")
        self.assertTrue(self.p._dirty)
        with (
            patch.object(QMessageBox, "exec", return_value=QMessageBox.Cancel) as prompt,
            patch.object(self.p, "save_new_version", wraps=self.p.save_new_version) as save,
        ):
            self.p.prepare_height_preview()
            prompt.assert_called_once()
            save.assert_not_called()
        self.assertEqual(self.p.library.get(*identity)["content_sha256"], saved_hash)
        self.assertTrue(self.p._dirty)
        self.assertEqual(self.p.height_z_edits[0].text(), "101")
        self.assertIs(self.w.stack.currentWidget(), self.w.page_containers["recipes"])

    def test_single_point_preview_presents_live_windows_and_requires_confirmations(self):
        self.w.connect_demo("sequence")
        self.assertTrue(_wait(lambda: not self.w.workflow.busy))
        motorized = height_step()["params"]
        self.n["params"].update(
            xy_mode="motorized", scan_mode="zstack", half_um=3,
            points_um=motorized["points_um"], prescan_indices=motorized["prescan_indices"],
        )
        self.p.refresh_params()
        self.assertIn("预扫描 70 至 130 µm · 61 层", self.p.height_windows.text())
        self.assertIn("精扫描 预测 Z ± 3 µm · 7 层", self.p.height_windows.text())
        self.p.height_z_edits[0].setText("101")
        self.assertIn("单点试扫 98 至 104 µm · 7 层", self.p.height_windows.text())
        self.p.param_edits["interval_um"].setText("2")
        self.assertIn("单点试扫 98 至 104 µm · 4 层", self.p.height_windows.text())
        self.p.param_edits["interval_um"].setText("1")
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.Save) as prompt:
            self.p.prepare_height_preview()
            prompt.assert_called_once()
        c = self.w.pages["sequence"]
        plan = c.build_plan()
        self.assertEqual(len(plan.steps), 1)
        self.assertEqual(plan.steps[0]["params"]["xy_mode"], "current")
        self.assertEqual(plan.steps[0]["params"]["points_um"], [])
        self.assertEqual(plan.recipe_identity["execution_scope"], self.n["step_id"])
        saved = self.p.library.get(self.p.current_id, self.p.current_rev)
        self.assertEqual(saved["body"]["program_steps"][0]["params"]["xy_mode"], "motorized")
        self.assertEqual(saved["body"]["program_steps"][0]["params"]["surfaces"][0]["z_um"], 101)
        self.assertIn("当前位置单点试扫", c.summary.text())
        self.w.sample_edit.setText("TRIAL")
        self.w.operator_edit.setText("E1")
        c.start()
        self.assertIn("人工核对装夹", c.status.text())
        self.assertIn("人工核对实验", c.status.text())
        c.path_confirm.setChecked(True)
        c.load_confirm.setChecked(True)
        c.start()
        self.assertTrue(_wait(lambda: c.heights.table.rowCount() == 1 and not self.w.workflow.busy))
        report = self.w.workflow.sequence_report
        self.assertEqual(report["state"], "complete", report.get("error"))
        self.assertEqual(self.w.workflow.device.xy, (0.0, 0.0))

    def test_fit_failure_opens_retained_raw_stack_from_run_and_archive(self):
        self.n["params"].update(scan_mode="zstack", half_um=3)
        self.n["params"]["surfaces"][0]["z_um"] = 90
        c = self.run_current()
        report = self.w.workflow.sequence_report
        self.assertEqual(report["state"], "failed")
        failure, = report["stack_fit_failures"]
        self.assertRegex(failure["error"], r"Z-stack 峰值质检失败：有效 ROI 0/\d+（flat_top \d+）")
        for directory in failure["directories"]:
            folder = Path(directory)
            metadata = json.loads((folder / "stack.json").read_text(encoding="utf-8"))
            self.assertTrue(metadata["complete"])
            self.assertIsNone(metadata["gaussian_fit"])
            self.assertIsNotNone(metadata["fit_error"])
            self.assertEqual(load_stack(folder / "stack.xml").pixels.shape[0], 7)
        with patch("zen_qt.pages.height_view.QDesktopServices.openUrl", return_value=True) as open_url:
            self.assertFalse(c.failed_stack.isHidden())
            c.failed_stack.click()
            opened_folder = Path(open_url.call_args.args[0].toLocalFile())
            self.assertTrue(opened_folder.samefile(failure["directories"][0]))
            self.w.navigate("records")
            records = self.w.pages["records"]
            records.table.selectRow(0)
            _app().processEvents()
            self.assertFalse(records.failed_stack.isHidden())
            records.failed_stack.click()
            self.assertEqual(open_url.call_count, 2)

        first = records.runs[0]
        second = {
            **first, "run_id": "different-run", "session": {"sample": "OTHER"},
            "sequence": {**first["sequence"], "stack_fit_failures": []},
        }
        records.runs.append(second)
        records.search.setText("OTHER")
        self.assertEqual(records._selected_run()["run_id"], second["run_id"])
        self.assertTrue(records.failed_stack.isHidden())
        self.assertEqual(records.failed_stack.folders, [])
        records.search.clear()
        self.assertEqual(records._selected_run()["run_id"], first["run_id"])
        self.assertFalse(records.failed_stack.isHidden())

    def test_repeated_z_keeps_diagnostic_stack_but_not_complete_manifest(self):
        self.n["params"].update(scan_mode="zstack", half_um=3)
        self.p._body["common_params"]["z_tolerance_um"] = 1

        def repeat_z(frames):
            frames = list(frames)
            z = (frames[2].xyz_m[2] + frames[3].xyz_m[2]) / 2
            for index in (2, 3):
                frames[index] = replace(frames[index], xyz_m=(*frames[index].xyz_m[:2], z))
            return frames

        c = self.run_current(capture_transform=repeat_z)
        report = self.w.workflow.sequence_report
        self.assertEqual(report["state"], "failed")
        failure, = report["stack_fit_failures"]
        self.assertIn("不能重复或混序", failure["stack_validation_error"])
        for directory in failure["directories"]:
            folder = Path(directory)
            metadata = json.loads((folder / "stack.json").read_text(encoding="utf-8"))
            self.assertFalse(metadata["complete"])
            self.assertEqual(metadata["stack_validation_error"], failure["stack_validation_error"])
            self.assertEqual(len(list(folder.glob("z_*.tif"))), 7)
            self.assertEqual(metadata["planes"][2]["z_m"], metadata["planes"][3]["z_m"])
            with self.assertRaisesRegex(ValueError, "不是受支持的完整堆栈清单"):
                load_stack(folder / "stack.xml")
        with patch("zen_qt.pages.height_view.QDesktopServices.openUrl", return_value=True) as open_url:
            self.assertFalse(c.failed_stack.isHidden())
            c.failed_stack.click()
            opened_folder = Path(open_url.call_args.args[0].toLocalFile())
            self.assertTrue(opened_folder.samefile(failure["directories"][0]))

    def test_peak_quality_fit_rejection_keeps_importable_raw_stack(self):
        self.n["params"].update(scan_mode="zstack", half_um=3)

        def weaken_all_but_one_roi(frames):
            weakened = []
            for index, frame in enumerate(frames):
                pixels = frame.array().copy()
                strong_roi = pixels[:10, :10].copy()
                pixels.fill(1001 if index == len(frames) // 2 else 1000)
                pixels[:10, :10] = strong_roi
                weakened.append(replace(frame, data=pixels.tobytes()))
            return weakened

        c = self.run_current(capture_transform=weaken_all_but_one_roi)
        report = self.w.workflow.sequence_report
        self.assertEqual(report["state"], "failed")
        failure, = report["stack_fit_failures"]
        self.assertRegex(failure["error"], r"Z-stack 峰值质检失败：有效 ROI 1/\d+（low_prominence \d+）")
        self.assertIsNone(failure["stack_validation_error"])
        self.assertFalse(c.failed_stack.isHidden())
        table = c.heights.table
        fields = [table.horizontalHeaderItem(i).text() for i in range(table.columnCount())]
        self.assertEqual(table.item(0, fields.index("Z1 · 有效 ROI")).text(), "1/108（low_prominence 107）")
        self.assertEqual(table.item(0, fields.index("Z2 · 有效 ROI")).text(), "")
        for directory in failure["directories"]:
            folder = Path(directory)
            metadata = json.loads((folder / "stack.json").read_text(encoding="utf-8"))
            self.assertTrue(metadata["complete"])
            self.assertEqual(metadata["fit_error"], failure["error"])
            raw = load_stack(folder / "stack.xml")
            self.assertEqual(raw.pixels.shape[0], 7)
            self.assertEqual(raw.pixels[:, 10, 10].tolist(), [1000, 1000, 1000, 1001, 1000, 1000, 1000])


class HeightEvidenceTests(unittest.TestCase):
    def test_incomplete_empty_missing_fingerprint_or_loop_trial_cannot_release(self):
        s = height_step(current=True)
        body = {"program_steps": [s]}
        report = {"experiment_fingerprints": {}, "height_scans": {}}
        with self.assertRaises(ValueError):
            validate_height_trial(body, report)
        report["experiment_fingerprints"] = {f"Demo Z{i}": "hash" for i in (1, 2, 3)}
        with self.assertRaises(ValueError):
            validate_height_trial(body, report)
        scan = dict(
            step_path=s["step_id"],
            state="complete",
            data_complete=True,
            return_complete=True,
            surface_count=3,
            rows=[],
        )
        report["height_scans"] = {s["step_id"]: scan}
        with self.assertRaises(ValueError):
            validate_height_trial(body, report)
        row = {
            "point_no": 1,
            "status": "complete",
            "faces": [],
            "Z1_um": 100,
            "Z2_um": 160,
            "Z3_um": 230,
        }
        for i in (1, 2, 3):
            row["faces"].append(
                dict(
                    state="complete",
                    surface=i,
                    experiment=f"Demo Z{i}",
                    experiment_sha256="hash",
                )
            )
        scan["rows"] = [row]
        validate_height_trial(body, report)
        loop = dict(
            step_id="LOOP",
            kind="point_loop",
            params={"points_um": [[0, 0], [1, 1]]},
            children=[s],
        )
        with self.assertRaises(ValueError):
            validate_height_trial({"program_steps": [loop]}, report)
        scan["return_complete"] = False
        with self.assertRaises(ValueError):
            validate_height_trial(body, report)
