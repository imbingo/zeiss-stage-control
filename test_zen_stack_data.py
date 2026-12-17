"""Actual-Z ingestion, explicit TIFF mapping and lossless algorithm handoff."""

import csv
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import numpy as np
import tifffile
from zen_stack_data import load_stack, export_stack, write_stack_xml


class StackDataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.array = np.arange(36, dtype=np.uint16).reshape(3, 3, 4)
        self.path = self.root / "stack.xml"
        for i, frame in enumerate(self.array):
            tifffile.imwrite(self.root / f"{i}.tif", frame, photometric="minisblack")
        write_stack_xml(
            self.path,
            [dict(file=f"{i}.tif", z_um=z) for i, z in enumerate([10, 10.3, 10.9])],
            width=4,
            height=3,
            scale_x_um=0.2,
            scale_y_um=0.25,
            z_source="api_frame_stage_position_z",
        )

    def mutate(self, fn):
        tree = ET.parse(self.path)
        fn(tree.getroot())
        tree.write(self.path, encoding="utf-8")

    def test_actual_nonuniform_z_roundtrip_and_lossless_algorithm_arrays(self):
        data = load_stack(self.path)
        np.testing.assert_array_equal(data.pixels, self.array)
        np.testing.assert_array_equal(data.z_um, [10, 10.3, 10.9])
        out = export_stack(data, self.root / "out")
        restored = load_stack(out / "stack.xml")
        np.testing.assert_array_equal(restored.pixels, data.pixels)
        np.testing.assert_array_equal(restored.z_um, data.z_um)
        np.testing.assert_array_equal(
            np.load(out / "images_zyx.npy", allow_pickle=False), data.pixels
        )
        np.testing.assert_array_equal(
            np.load(out / "z_um.npy", allow_pickle=False), data.z_um
        )
        self.assertEqual(data.scale_y_um, 0.25)
        with self.assertRaises(FileExistsError):
            export_stack(data, out)

    def test_descending_z_is_preserved(self):
        self.mutate(lambda r: [p.set("z", str(20 - i * 0.4)) for i, p in enumerate(r)])
        np.testing.assert_allclose(load_stack(self.path).z_um, [20, 19.6, 19.2])

    def test_missing_or_duplicate_layer_and_unknown_units_rejected(self):
        for fn in (
            lambda r: r.remove(r[-1]),
            lambda r: r[1].set("index", "0"),
            lambda r: r.set("unit", "pixel"),
            lambda r: r[1].set("z", "nan"),
            lambda r: r[1].set("z", "10"),
            lambda r: r[2].set("z", "10.1"),
        ):
            original = self.path.read_bytes()
            self.mutate(fn)
            with self.assertRaises((ValueError, KeyError)):
                load_stack(self.path)
            self.path.write_bytes(original)

    def test_missing_image_and_parent_escape_rejected(self):
        for name in ("missing.tif", "../0.tif", "C:\\data\\0.tif"):
            self.mutate(lambda r: r[0].set("file", name))
            with self.assertRaises(ValueError):
                load_stack(self.path)

    def test_wrong_shape_dtype_and_memory_limit_rejected(self):
        for image in (
            np.ones((2, 4), dtype="u2"),
            np.ones((3, 4), dtype="u1"),
            np.ones((3, 4), dtype="f4"),
        ):
            tifffile.imwrite(self.root / "1.tif", image)
            with self.assertRaises(ValueError):
                load_stack(self.path)
        tifffile.imwrite(self.root / "1.tif", self.array[1])
        with patch("zen_stack_data.MAX_BYTES", 10):
            with self.assertRaises(ValueError):
                load_stack(self.path)

    def test_save_failure_leaves_no_complete_output(self):
        data = load_stack(self.path)
        with patch("zen_stack_data.np.save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                export_stack(data, self.root / "failed")
        self.assertFalse((self.root / "failed").exists())
        self.assertFalse(list(self.root.glob(".stack-*")))

    def test_source_change_during_read_is_not_accepted(self):
        import os

        original = tifffile.TiffPage.asarray

        def changing(page, *args, **kwargs):
            pixels = original(page, *args, **kwargs)
            path = self.root / "0.tif"
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000000))
            return pixels

        with patch.object(tifffile.TiffPage, "asarray", changing):
            with self.assertRaisesRegex(ValueError, "源图像发生变化"):
                load_stack(self.path)

    def test_configuration_xml_and_entities_are_not_acquisition_metadata(self):
        for data in (
            b"<Experiment><StartZ>10</StartZ></Experiment>",
            b'<!DOCTYPE a [<!ENTITY b "oops">]><a>&b;</a>',
        ):
            self.path.write_bytes(data)
            with self.assertRaises(ValueError):
                load_stack(self.path)

    def ome(self, *, embedded=False):
        # Z is the fastest varying acquisition axis; select C=1,T=1 explicitly.
        pixels = np.arange(6 * 3 * 4, dtype="u2").reshape(6, 3, 4)
        tifffile.imwrite(
            self.root / "multi.tif", pixels, photometric="minisblack", metadata=None
        )
        r = ET.Element("OME", xmlns="http://www.openmicroscopy.org/Schemas/OME/2016-06")
        image = ET.SubElement(r, "Image")
        p = ET.SubElement(
            image,
            "Pixels",
            DimensionOrder="XYZCT",
            SizeX="4",
            SizeY="3",
            SizeZ="3",
            SizeC="2",
            SizeT="1",
            PhysicalSizeX="200",
            PhysicalSizeXUnit="nm",
            PhysicalSizeY=".25",
            PhysicalSizeYUnit="µm",
        )
        ET.SubElement(p, "Channel", SamplesPerPixel="1")
        td = ET.SubElement(p, "TiffData", IFD="0", PlaneCount="6")
        if not embedded:
            ET.SubElement(td, "UUID", FileName="multi.tif")
        for c in range(2):
            for z in range(3):
                ET.SubElement(
                    p,
                    "Plane",
                    TheZ=str(z),
                    TheC=str(c),
                    TheT="0",
                    PositionZ=str(0.0001 + z * 0.000001),
                    PositionZUnit="m",
                )
        if embedded:
            tifffile.imwrite(
                self.root / "embedded.tif",
                pixels,
                photometric="minisblack",
                metadata=None,
                description=ET.tostring(r, encoding="ascii").decode("ascii"),
            )
            return self.root / "embedded.tif"
        ET.ElementTree(r).write(self.path, encoding="utf-8")
        return self.path

    def test_ome_multichannel_mapping_unit_conversion(self):
        data = load_stack(self.ome(), channel=1)
        expected = np.arange(72, dtype="u2").reshape(6, 3, 4)[3:]
        np.testing.assert_array_equal(data.pixels, expected)
        np.testing.assert_allclose(data.z_um, [100, 101, 102])
        self.assertAlmostEqual(data.scale_x_um, 0.2)
        self.assertEqual(data.planes[0]["page"], 3)
        with self.assertRaises(ValueError):
            load_stack(self.path, channel=2)

    def test_embedded_ome_tiff_uses_same_z_reader(self):
        data = load_stack(self.ome(embedded=True), channel=1)
        np.testing.assert_allclose(data.z_um, [100, 101, 102])
        self.assertEqual(data.pixels.shape, (3, 3, 4))

    def test_ome_missing_z_is_not_filled_using_physical_size_z(self):
        self.ome()
        self.mutate(lambda r: r.find(".//{*}Plane").attrib.pop("PositionZ"))
        with self.assertRaisesRegex(ValueError, "PositionZ"):
            load_stack(self.path)

    def test_ome_duplicate_mapping_and_missing_page_rejected(self):
        self.ome()
        self.mutate(
            lambda r: r.find(".//{*}Pixels").append(
                ET.fromstring(
                    '<TiffData IFD="0" PlaneCount="1"><UUID FileName="multi.tif"/></TiffData>'
                )
            )
        )
        with self.assertRaises(ValueError):
            load_stack(self.path)
        self.ome()
        self.mutate(lambda r: r.find(".//{*}TiffData").set("IFD", "100"))
        with self.assertRaisesRegex(ValueError, "图像页缺失"):
            load_stack(self.path)

    def test_gaussian_peak_z_pixel_and_roi_blocks_with_stage_xy_offset(self):
        from zen_stack_data import fit_zstack_gaussian, save_gaussian_result

        width, height = 20, 20
        scale_x, scale_y = 0.5, 0.25
        stage_x, stage_y = 1000.0, 2000.0
        z_um = np.linspace(95.0, 105.0, 11)
        y_idx, x_idx = np.indices((height, width), dtype=np.float64)
        px_x = stage_x + (x_idx - (width - 1) * 0.5) * scale_x
        px_y = stage_y + (y_idx - (height - 1) * 0.5) * scale_y
        # Sloped focal plane: z_true(x, y) = 100.25 + 0.02*(x - stage_x) - 0.01*(y - stage_y)
        true_z = 100.25 + 0.02 * (px_x - stage_x) - 0.01 * (px_y - stage_y)
        sigma = 1.2
        stack = np.stack(
            [
                np.clip(
                    500.0 + 40000.0 * np.exp(-0.5 * ((z - true_z) / sigma) ** 2),
                    0,
                    65535,
                )
                .round()
                .astype(np.uint16)
                for z in z_um
            ]
        )

        # roi_area_px=1 -> per-pixel (20x20 = 400 ROIs)
        res_px = fit_zstack_gaussian(
            stack,
            z_um,
            scale_x_um=scale_x,
            scale_y_um=scale_y,
            roi_area_px=1,
            stage_xy_um=(stage_x, stage_y),
        )
        self.assertEqual(res_px["roi_side_px"], 1)
        self.assertEqual(res_px["roi_count"], 400)
        self.assertEqual(res_px["valid_roi_count"], 400)
        self.assertAlmostEqual(res_px["z_um"], 100.25, places=3)
        first_roi = res_px["rois"][0]
        self.assertAlmostEqual(first_roi["dx_px"], -9.5)
        self.assertAlmostEqual(first_roi["dy_px"], -9.5)
        self.assertAlmostEqual(first_roi["x_um"], stage_x - 9.5 * scale_x)
        self.assertAlmostEqual(first_roi["y_um"], stage_y - 9.5 * scale_y)
        self.assertAlmostEqual(
            first_roi["z_um"], float(true_z[0, 0]), places=2
        )

        # roi_area_px=100 -> 10x10 blocks (2x2 = 4 ROIs)
        res_block = fit_zstack_gaussian(
            stack,
            z_um,
            scale_x_um=scale_x,
            scale_y_um=scale_y,
            roi_area_px=100,
            stage_xy_um=(stage_x, stage_y),
        )
        self.assertEqual(res_block["roi_side_px"], 10)
        self.assertEqual(res_block["grid_shape"], [2, 2])
        self.assertEqual(res_block["roi_count"], 4)
        self.assertEqual(res_block["valid_roi_count"], 4)
        self.assertAlmostEqual(res_block["z_um"], 100.25, places=2)
        # Top-left 10x10 block has center (4.5, 4.5), image center (9.5, 9.5) -> dx_px = -5, dy_px = -5
        b0 = res_block["rois"][0]
        self.assertAlmostEqual(b0["dx_px"], -5.0)
        self.assertAlmostEqual(b0["dy_px"], -5.0)
        self.assertAlmostEqual(b0["x_um"], stage_x - 5.0 * scale_x)
        self.assertAlmostEqual(b0["y_um"], stage_y - 5.0 * scale_y)

        registered = fit_zstack_gaussian(
            stack,
            z_um,
            scale_x_um=scale_x,
            scale_y_um=scale_y,
            roi_area_px=100,
            stage_xy_um=(stage_x, stage_y),
            xy_registration={
                "xx": 0, "xy": -1, "yx": -1, "yy": 0,
                "offset_x_um": 3, "offset_y_um": -7,
            },
        )
        self.assertEqual(registered["xy_coordinate_system"], "stage_calibrated")
        self.assertAlmostEqual(registered["z_um"], res_block["z_um"])
        np.testing.assert_allclose(
            registered["valid_xyz_um"][0],
            [stage_x + 3 + 5 * scale_y, stage_y - 7 + 5 * scale_x, b0["z_um"]],
        )

        out_dir = self.root / "gaussian_saved"
        save_gaussian_result(out_dir, res_block, pixels=stack, z_um=z_um)
        self.assertTrue((out_dir / "roi_gaussian.csv").is_file())
        self.assertTrue((out_dir / "gaussian_fit.json").is_file())
        self.assertTrue((out_dir / "roi_xyz_um.npy").is_file())
        self.assertEqual(
            np.load(out_dir / "roi_xyz_um.npy", allow_pickle=False).shape, (4, 3)
        )

    def test_offline_fit_exports_rejection_counts_and_reasons_without_peak_policy(self):
        from zen_stack_data import fit_zstack_gaussian, save_gaussian_result

        stack = np.array(
            [[5, 100, 5], [25, 50, 5], [100, 25, 5], [25, 10, 5], [5, 5, 5]],
            dtype=np.uint16,
        )[:, None, :]
        result = fit_zstack_gaussian(
            stack, np.arange(5), scale_x_um=1, scale_y_um=1, roi_area_px=1,
        )
        self.assertEqual(result["roi_count"], 3)
        self.assertEqual(result["valid_roi_count"], 1)
        self.assertEqual(result["roi_rejection_counts"], {"invalid_fit": 2})

        folder = self.root / "offline_fit"
        save_gaussian_result(folder, result)
        summary = json.loads((folder / "gaussian_fit.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["roi_rejection_counts"], {"invalid_fit": 2})
        self.assertEqual(
            sum(summary["roi_rejection_counts"].values()),
            summary["roi_count"] - summary["valid_roi_count"],
        )
        with (folder / "roi_gaussian.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(
                [row["invalid_reason"] for row in csv.DictReader(stream)],
                ["", "invalid_fit", "invalid_fit"],
            )

    def test_optional_registration_offsets_accept_blanks(self):
        from zen_stack_data import normalize_xy_registration

        mapping = {"xx": 0, "xy": 1, "yx": -1, "yy": 0, "offset_x_um": "  ", "offset_y_um": None}
        normalized = normalize_xy_registration(mapping)
        self.assertEqual(normalized["offset_x_um"], 0.0)
        self.assertEqual(normalized["offset_y_um"], 0.0)
        with self.assertRaisesRegex(ValueError, "xx"):
            normalize_xy_registration({**mapping, "xx": ""})

    def test_unregistered_center_z_uses_local_plane_with_uneven_roi_coverage(self):
        from zen_stack_data import fit_zstack_gaussian

        z = np.arange(91.0, 110.0)
        y, x = np.indices((5, 5), dtype=float)
        true_z = 100 + 0.8 * (x - 2) + 0.2 * (y - 2)
        stack = (500 + 40000 * np.exp(-0.5 * ((z[:, None, None] - true_z) / 1.2) ** 2)).astype(np.uint16)
        stack[:, :, :2] = 500
        result = fit_zstack_gaussian(
            stack, z, scale_x_um=1, scale_y_um=1, roi_area_px=1, estimate_image_center=True,
        )
        self.assertEqual(result["xy_coordinate_system"], "image_relative")
        self.assertEqual(result["valid_roi_count"], 15)
        self.assertEqual(result["center_z_method"], "image_center_plane")
        self.assertAlmostEqual(result["z_um"], 100, delta=0.03)
        self.assertGreater(result["median_z_um"], 100.5)

        stack[:, :, 2] = 500
        result = fit_zstack_gaussian(
            stack, z, scale_x_um=1, scale_y_um=1, roi_area_px=1, estimate_image_center=True,
        )
        self.assertEqual(result["valid_roi_count"], 10)
        self.assertEqual(result["center_z_method"], "roi_median")
        self.assertEqual(result["z_um"], result["median_z_um"])
        self.assertGreater(result["z_um"], 101)

        stack[:, :, 3] = 500
        result = fit_zstack_gaussian(
            stack, z, scale_x_um=1, scale_y_um=1, roi_area_px=1, estimate_image_center=True,
        )
        self.assertEqual(result["z_um"], result["median_z_um"])

    def test_mip_projection_preserves_dtype_and_exports_lossless_tiff(self):
        from zen_stack_data import compute_mip, save_mip_tiff, export_stack, load_stack, write_stack_xml

        planes = np.array(
            [
                [[10, 500, 30], [20, 40, 60]],
                [[800, 100, 200], [50, 900, 10]],
                [[50, 60, 700], [300, 20, 400]],
            ],
            dtype=np.uint16,
        )
        mip = compute_mip(planes)
        self.assertEqual(mip.dtype, np.uint16)
        np.testing.assert_array_equal(
            mip, np.array([[800, 500, 700], [300, 900, 400]], dtype=np.uint16)
        )
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            root = Path(d)
            for i in range(3):
                tifffile.imwrite(root / f"z_{i:04d}.tif", planes[i])
            xml = root / "stack.xml"
            write_stack_xml(
                xml,
                [dict(file=f"z_{i:04d}.tif", z_um=100.0 + i) for i in range(3)],
                width=3,
                height=2,
                scale_x_um=0.25,
                scale_y_um=0.25,
                z_source="metadata",
            )
            stack = load_stack(xml)
            np.testing.assert_array_equal(stack.mip(), mip)
            standalone = root / "alone_mip.tif"
            info = save_mip_tiff(standalone, mip, scale_x_um=0.25, scale_y_um=0.25)
            self.assertEqual(info["min"], 300.0)
            self.assertEqual(info["max"], 900.0)
            np.testing.assert_array_equal(tifffile.imread(standalone), mip)
            exported = export_stack(stack, root / "out")
            self.assertTrue((exported / "mip.tif").is_file())
            np.testing.assert_array_equal(tifffile.imread(exported / "mip.tif"), mip)
            provenance = json.loads((exported / "source.json").read_text(encoding="utf-8"))
            self.assertEqual(provenance["mip_file"], "mip.tif")
            self.assertEqual(provenance["mip_stats"]["max"], 900.0)
            from zen_stack_data import render_height_view_png, save_height_mip_overlay
            hmap = np.array([[100.2, 100.5, np.nan], [100.8, 101.0, 101.2]])
            for mode in ("mip", "height", "overlay"):
                png = render_height_view_png(mip, hmap, mode=mode, scale_x_um=0.25, scale_y_um=0.25)
                self.assertTrue(png.startswith(b"\x89PNG"))
            overlay_file = root / "height_mip_overlay.png"
            save_height_mip_overlay(overlay_file, mip, hmap, scale_x_um=0.25, scale_y_um=0.25)
            self.assertTrue(overlay_file.is_file())
            self.assertTrue(overlay_file.read_bytes().startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()


