"""Real offscreen dialog: async import/export, stale-data invalidation, no hardware."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from test_zen_qt_smoke import _app, _wait
from zen_qt.pages.stack_data import StackDataDialog
from zen_stack_data import write_stack_xml
import numpy as np
import tifffile


class StackDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _app()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.d = StackDataDialog()
        self.d.show()
        self.addCleanup(self.d.close)
        for i in range(3):
            tifffile.imwrite(self.root / f"{i}.tif", np.full((3, 4), i, dtype="u2"))
        self.source = self.root / "stack.xml"
        write_stack_xml(
            self.source,
            [dict(file=f"{i}.tif", z_um=100 + i * 0.4) for i in range(3)],
            width=4,
            height=3,
            scale_x_um=0.2,
            scale_y_um=0.2,
            z_source="metadata",
        )

    def test_load_export_and_parameter_change_clears_old_result(self):
        self.d.read_path(self.source)
        self.assertTrue(_wait(lambda: not self.d.busy))
        self.assertIsNotNone(self.d.stack, self.d.status.text())
        self.assertEqual(self.d.table.item(1, 1).text(), "100.4")
        self.assertTrue(self.d.export_button.isEnabled())
        self.d.export_to(self.root / "out")
        self.assertTrue(_wait(lambda: not self.d.busy))
        self.assertTrue((self.root / "out" / "z_um.npy").is_file())
        self.d.indices[1].setValue(1)
        self.assertIsNone(self.d.stack)
        self.assertEqual(self.d.table.rowCount(), 0)
        self.assertFalse(self.d.export_button.isEnabled())

    def test_failed_new_input_does_not_keep_previous_data(self):
        self.d.read_path(self.source)
        self.assertTrue(_wait(lambda: not self.d.busy))
        bad = self.root / "bad.xml"
        bad.write_text("<Experiment/>")
        self.d.read_path(bad)
        self.assertTrue(_wait(lambda: not self.d.busy))
        self.assertIsNone(self.d.stack)
        self.assertFalse(self.d.export_button.isEnabled())
        self.assertIn("失败", self.d.status.text())

    def test_busy_blocks_duplicate_jobs_and_close(self):
        with patch.object(self.d, "launch") as run:
            self.d.read_path(self.source)
            self.d.read_path(self.source)
            self.assertEqual(run.call_count, 1)
            self.d.reject()
            self.assertTrue(self.d.isVisible())
            self.d.failed(self.d.tag + ":read", ValueError("test failure"))
        self.assertFalse(self.d.busy)

    def test_gaussian_fit_populates_roi_table_and_exports_artifacts(self):
        # Write a 5-slice stack with a clear Gaussian peak at Z=100.8 um
        z_vals = [100.0 + i * 0.4 for i in range(5)]
        for i, z in enumerate(z_vals):
            val = int(round(1000.0 + 40000.0 * np.exp(-0.5 * ((z - 100.8) / 0.5) ** 2)))
            tifffile.imwrite(
                self.root / f"g_{i}.tif", np.full((10, 10), val, dtype="u2")
            )
        g_xml = self.root / "g_stack.xml"
        write_stack_xml(
            g_xml,
            [dict(file=f"g_{i}.tif", z_um=z) for i, z in enumerate(z_vals)],
            width=10,
            height=10,
            scale_x_um=0.2,
            scale_y_um=0.2,
            z_source="metadata",
        )
        self.d.read_path(g_xml)
        self.assertTrue(_wait(lambda: not self.d.busy))
        self.assertTrue(self.d.fit_button.isEnabled())
        self.d.roi_area_spin.setValue(25)  # 5x5 block -> 2x2 = 4 ROIs
        self.d.stage_x_edit.setText("1000")
        self.d.stage_y_edit.setText("2000")
        self.d.run_gaussian_fit()
        self.assertTrue(_wait(lambda: not self.d.busy))
        self.assertIsNotNone(self.d.fit_result)
        self.assertEqual(self.d.roi_table.rowCount(), 4)
        self.assertAlmostEqual(
            float(self.d.roi_table.item(0, 4).text()), 100.8, places=2
        )
        self.d.export_to(self.root / "g_out")
        self.assertTrue(_wait(lambda: not self.d.busy))
        self.assertTrue((self.root / "g_out" / "mip.tif").is_file())
        self.assertTrue((self.root / "g_out" / "height_mip_overlay.png").is_file())
        self.assertTrue((self.root / "g_out" / "roi_gaussian.csv").is_file())
        self.assertTrue((self.root / "g_out" / "gaussian_fit.json").is_file())
        self.assertTrue((self.root / "g_out" / "roi_xyz_um.npy").is_file())
        self.assertIsNotNone(self.d.mip_array)
        self.assertTrue(self.d.save_mip_button.isEnabled())
        for mode in ("mip", "overlay", "height"):
            idx = self.d.view_mode_combo.findData(mode)
            self.assertGreaterEqual(idx, 0)
            self.d.view_mode_combo.setCurrentIndex(idx)
            self.assertFalse(self.d.mip_image.pixmap().isNull())
        mip_file = self.root / "saved_mip.tif"
        self.d.save_mip_to(mip_file)
        self.assertTrue(_wait(lambda: not self.d.busy))
        self.assertTrue(mip_file.is_file())
        np.testing.assert_array_equal(tifffile.imread(mip_file), self.d.mip_array)


if __name__ == "__main__":
    unittest.main()


