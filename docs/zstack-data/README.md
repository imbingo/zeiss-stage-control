# Z-stack 图像与逐层 Z 数据接入

本文说明 Z-stack 原始数据的读写和交接，以及在线测角如何使用 XY 配准。离线入口完全不访问设备；原始数据导出不等同于角度或胶厚测量结果。

## 使用

在“硬件单步调试”点击“Z-stack 数据…”。选择 Image、通道、时间点索引（从0开始），再选择 XML 或 OME-TIFF。数据检查通过后显示层号、Z（µm）、TIFF页号与文件；“导出算法输入”选择父目录，程序创建唯一子目录。

支持三种明确格式：

- **OME-XML + TIFF**：`Pixels/Plane` 的 `TheZ/TheC/TheT/PositionZ/PositionZUnit` 提供逐层Z；`TiffData/UUID@FileName`、IFD及DimensionOrder确定图像页。不按文件名排序、不使用最大强度投影代替原始堆栈。
- **内嵌 OME-TIFF**：从文件内直接读取同样的OME元数据，不要求额外导出XML。
- **工作站 stack.xml**：本软件定义的 `ZenSurfaceStack version="1"`，不是蔡司官方通用XML格式。现有配方中的Z-stack步骤在采集、读回及图像验证通过后，额外写出该文件。使用逐帧 `frame_stage_position.z`，API单位m转换成µm；模拟明确写作`simulation`。原有TIFF/JSON保留。`stack.json`完成清单最后写入。

原生 CZI 元数据 XML、实验配置 XML、任意同事自定义 XML 尚不接受。遇到这些文件会明确报不支持，不猜字段、不把实验参数当采集结果。取得现场实际文件后可增加针对性适配。

## 校验与限制

- 必须有完整逐层 Z，支持非等距及递减扫描；要求严格单调、无重复。缺少PositionZ时拒绝使用起始Z、PhysicalSizeZ或步进推算补值。
- Z元数据表示文件或API报告的采集位置，并不等于独立编码器测量或已证明的几何高度精度。
- 显式选择一个Image、一个通道、一个时间点；拒绝RGB、颜色交错采样、缺页、重复图像页、尺寸或位深不一致。保留原始uint8/uint16灰度数据，不做归一化。
- OME长度单位按标准默认µm，显式单位支持m/mm/µm/μm/um/nm；工作站XML明确指定µm。缺失像素标定或未知单位报错。
- XML≤16MiB，禁止DTD/实体；TIFF必须位于XML所在目录及子目录，不接受父目录、绝对路径或网络URL引用。
- 图像数组及拼接工作内存限制512MiB（不含解析器/解码器开销），层数2–4096。文件来源计算SHA256。
- 加载失败或修改索引立即清空旧数据、禁止导出旧结果。后台任务执行时阻止重复启动与关闭；它是本地有限任务，不下发停止或其他硬件指令。
- 输出先写临时目录，全部成功才公开结果目录。保存失败清理临时目录，已有结果不覆盖。

## 算法交接

### 在线多面测高的峰值质检与规格

Z-stack 多面测高按每个 ROI 检查峰值突出度、信噪比及平顶，并要求有效 ROI 达到设定比例。突出度是峰值减去较高的边界或竞争峰，默认至少 2 灰度级且至少为峰高的 10%；信噪比用低信号尾部的相邻层差估计噪声，噪声下限为 1 灰度级，默认最小信噪比为 5。默认拒绝相邻层等高的峰并要求至少 50% ROI 有效。这些阈值可按样品和成像条件调整；ROI CSV 记录质检指标。质检只能筛掉不可靠的峰，不能证明峰对应目标物理表面。

多面测高可填写 `Z2−Z1` 和三面模式下 `Z3−Z2` 的规格上下限，均为 µm，任一端可留空，边界值视为符合规格。超规格不打断同一轮剩余点的采集和安全 Z 返回，完成后在结果和归档中单独标记；不是设备故障，也不作为自动停止后续配方步骤的门槛。

### 在线 Z-stack 测角的 XY 配准

配方「共聚焦扫描物料角度」的 Z-stack 模式默认以设备到位 XY 和各点代表 Z 拟合全局平面。图像内 ROI 的 XY 仍可导出，但只是相对于图像中心的偏移，不参与设备坐标拟合。

只有已测得与当前物镜、倍率及 ZEN 实验匹配的配准时，才启用「使用已标定的图像到设备 XY 配准」。配方字段 `zstack_xy_registration` 默认为 `null`；启用时须填写 `xx/xy/yx/yy`，并可选择填写 `offset_x_um/offset_y_um`（默认 0）。图像的 `dx` 向右、`dy` 向下，先用各轴像素标定换算为 µm。变换为：

- 设备 X = 到位 X + X 中心偏移 + xx × dx + xy × dy
- 设备 Y = 到位 Y + Y 中心偏移 + yx × dx + yy × dy

系数可表达旋转和镜像，不改变设备运动指令。角度结果记录 `fit_source`（`stage_points` 或 `registered_roi`）及实际配准；各堆栈记录 ROI 坐标系。旧配方未填写配准时自动使用设备点位，建议在生产复用前按新拟合方式复核既有量测规格。

### 离线导出

输出目录包含：

| 文件 | 内容 |
|---|---|
| `images_zyx.npy` | 原始灰度像素，形状`(Z,Y,X)`，保留uint8/uint16 |
| `z_um.npy` | 与第一维严格对应的float64逐层Z，单位µm |
| `z_0000.tif`等 | 拆分后的原始平面 |
| `stack.xml` | 可再次导入的工作站XML清单 |
| `source.json` | 源路径、选择索引、源图像页、XML及图像SHA256、Z来源；明确`height_map_computed=false` |

Python直接调用：

```python
from zen_stack_data import load_stack, export_stack
stack = load_stack('sample.xml', channel=0, timepoint=0, image_index=0)
images_zyx, z_um = stack.algorithm_input()
# 将这两个数组交给现有、已验证的高度图算法。
export_stack(stack, 'new_output_directory')
```

## 实际运行证据

使用蔡司OAD固定提交 `781ce14954946366524b96347e7767cefb11a2c8` 中的[真实样例目录](https://github.com/zeiss-microscopy/OAD/tree/781ce14954946366524b96347e7767cefb11a2c8/jupyter_notebooks/Read_CZI_and_OMETIFF_and_Napari/testdata)。

`CellDivision_T=10_Z=15_CH=2_DCV_small_OMETIFF_MetaData.xml`及对应OME-TIFF均成功读取：选通道1、时间0，15层、256×256、uint16；前3层Z为1113.21、1113.53、1113.85µm，末层1117.69µm，XY像素尺寸0.09057667415221031µm。外置与内嵌元数据结果一致；这份样例是图像格式验证，不是共聚焦测高精度证据。

实际Qt离线运行完成读取、导出及错误输入后旧数据清空；以下截图不是设计渲染：

![官方XML读取](screenshots/01-official-xml.png)
![算法输入导出](screenshots/02-export.png)
![错误选择不保留旧数据](screenshots/03-invalid-selection.png)

新增自动回归覆盖非等距/递减Z、单位、通道页映射、内嵌元数据、完整性、非法XML、文件引用、内存限制、原始位深、保存失败、导出回读、重复点击和界面状态。现有在线模拟Z-stack流程增加XML回读断言。

本轮未连接真实设备，未调用现场实验。现场XML具体格式、在线逐帧Z、实际实验/导出行为及高度图算法的最终接入仍需对应样例或代码验证。
