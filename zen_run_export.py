"""Create derived handoff files without changing archived measurement evidence."""

import csv
import hashlib
import json
import math
import shutil
import tempfile
from pathlib import Path
from zen_records import canonical_sha256


def table(path, header, rows):
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(header)
        writer.writerows(rows)


def mm(row):
    if not all(math.isfinite(v) for v in row):
        raise ValueError("坐标包含无效数值")
    return [format(v / 1000, ".12g") for v in row]


def surface(report, folder):
    mapping = []
    for n, (key, scan) in enumerate(report.get("height_scans", {}).items(), 1):
        if not (scan.get("data_complete") and scan.get("return_complete")):
            raise ValueError("多面扫描或结束定位未完成")
        rows = sorted(scan["rows"], key=lambda r: r["point_no"])
        count = scan["surface_count"]
        if not rows or any(r["status"] != "complete" for r in rows):
            raise ValueError("测量点不完整")
        target = folder / f"Scan_{n:03d}"
        target.mkdir()
        mapping.append((target.name, key))
        cols = (
            ["point_no", "X_um", "Y_um"]
            + [f"Z{i+1}_um" for i in range(count)]
            + ["dZ21_um"]
            + (["dZ32_um"] if count == 3 else [])
        )
        table(target / "Heights_um.csv", cols, ([r[c] for c in cols] for r in rows))
        if scan.get("xy_verified") and all(
            r["X_um"] is not None and r["Y_um"] is not None for r in rows
        ):
            for i in range(count):
                table(
                    target / f"Z{i+1}_XYZ_mm.csv",
                    ["X_mm", "Y_mm", "Z_mm"],
                    (mm([r["X_um"], r["Y_um"], r[f"Z{i+1}_um"]]) for r in rows),
                )
        else:
            (target / "NO_XY.txt").write_text(
                "未核验 XY，仅提供高度汇总。", encoding="utf-8"
            )
    for n, key in enumerate(report.get("angle_results", {}), 1):
        rows = [r for r in report["measurements"] if r["path"] == key]
        if not rows:
            raise ValueError("缺少测角点位")
        name = f"Angle_{n:03d}_stage_XYZ_mm.csv"
        mapping.append((name, key))
        table(
            folder / name,
            ["X_mm", "Y_mm", "Z_mm"],
            (
                mm([r["x_um"], r["y_um"], r["z_um"]])
                for r in sorted(rows, key=lambda r: r["index"])
            ),
        )
    if not mapping:
        raise ValueError("没有已完成的高度或测角数据")
    table(folder / "Steps.csv", ["file_or_folder", "step_path"], mapping)


def soma(report, folder, root, record):
    manifest = json.loads((Path(record) / "manifest.json").read_text(encoding="utf-8"))
    if (
        canonical_sha256({"artifacts": manifest["artifacts"]})
        != report["manifest_sha256"]
    ):
        raise ValueError("归档清单与本次任务不匹配")
    hashes = {Path(a["rel_path"]): a["sha256"] for a in manifest["artifacts"]}
    pairs = {}
    for item in report["images"]:
        key = item["context"], item["pair_id"]
        pair = pairs.setdefault(key, {})
        if item["layer"] in pair:
            raise ValueError("图层重复，无法确定配对")
        pair[item["layer"]] = item
    mapping = []
    for (context, pair_id), pair in pairs.items():
        if set(pair) != {"upper", "lower"}:
            continue
        tag = f"P{len(mapping)+1:03d}"
        mapping.append(
            [tag, context, pair_id, pair["upper"]["path"], pair["lower"]["path"]]
        )
        for layer, item in pair.items():
            src = Path(item["path"]).resolve()
            dst = folder / f"{tag}_{layer.title()}.tif"
            digest = hashlib.sha256()
            with src.open("rb") as inp, dst.open("xb") as out:
                for block in iter(lambda: inp.read(1 << 20), b""):
                    digest.update(block)
                    out.write(block)
            if hashes.get(src.relative_to(root)) != digest.hexdigest():
                raise ValueError("图像与原始归档不一致")
    if not mapping:
        raise ValueError("没有完整的上下 Mark 图像对")
    table(
        folder / "Pairs.csv", ["pair", "context", "pair_id", "upper", "lower"], mapping
    )


def export_run(report, record, kind):
    if report["state"] != "complete" or kind not in ("Surface", "SOMA"):
        raise ValueError("仅支持已完成任务")
    root = Path(report["output_directory"]).resolve(strict=True)
    parent = root / "Export"
    parent.mkdir(exist_ok=True)
    prefix = ("SIM_" if report["simulated"] else "") + kind
    stage = Path(tempfile.mkdtemp(dir=parent, prefix=".pending-"))
    try:
        if kind == "Surface":
            surface(report, stage)
        else:
            soma(report, stage, root, record)
        (stage / "source.json").write_text(
            json.dumps(
                dict(
                    run=root.name,
                    simulated=report["simulated"],
                    recipe=report["recipe_identity"],
                    manifest=report["manifest_sha256"],
                ),
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        dest = parent / prefix
        i = 1
        while dest.exists():
            i += 1
            dest = parent / f"{prefix}_{i}"
        stage.rename(dest)
        return dest
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
