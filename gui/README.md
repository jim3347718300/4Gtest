# GUI 层（PyQt5）

界面与数据严格分离：**页面只调用 `services/`，`services/` 只调 `db/dao/`，页面里没有一条 SQL。**

> 许可：[GPL-3.0-only](../LICENSE) · 使用前请阅读根目录 [免责声明](../DISCLAIMER.md)：仅限合法授权场景，使用者自行承担合规与安全责任。

## 启动

```powershell
# 首次运行（绿色部署，adb 放在 tools/platform-tools/adb.exe）
python -m pip install -r requirements.txt
python -m gui
```

也可直接运行 `python gui\app.py`。数据库固定为软件目录下的 `survey_data.db`，
备份默认写到软件目录的 `backups\`。日志同时写控制台与 `logs/gui.log`
（2 MB × 3 份滚动、UTF-8），`FG_LOG_DIR` 可改目录，`FG_NO_FILE_LOG=1` 只输出控制台。

## 五个一级模块（页内 Tab）

| 一级模块 | 页内 Tab | 文件 | 覆盖需求 |
| --- | --- | --- | --- |
| 工程与点位 | 工程管理 / 采样点配置 | `gui/project_page.py` / `gui/point_page.py` | 工程新建/搜索/打开/继续/归档/删除/数据库维护/**工程包导入导出**；楼层与点位模板、批量初始化、点位增删改、**地图布点**（导入平面图、图上摆点/拖动、**GPS 基点勾选与室内配准**）、点位表「地图」「GPS坐标」列 |
| 设备与采集 | 设备连接 / 测试执行 / 实时分析 | `gui/device_page.py` / `gui/execution_page.py` / `gui/monitor_page.py` | ADB 设备、自动安装手机端 APK、USB↔WiFi、断连横幅；单点/批量/断点续测/语音拨测、执行前自检、只读平面图（列表/地图双向联动）、执行日志、结果导出入口、四周照片；22 项实时指标、趋势/邻区/事件/卫星定位（执行期间自动暂停，结束后按原状态恢复） |
| 轨迹与地图 | 测试轨迹 / 离线地理图 / 扫图采样 / 室内热力图 | `gui/trace_page.py` / `gui/geo_map_page.py` / `gui/map_scan_page.py` / `gui/indoor_map_page.py` | 会话与逐样本轨迹、回放；离线地理源（WGS84/GCJ-02/BD-09/图片）；**扫图采样**（GPS + 实时射频指标，只写 `t_heatmap_scan`，不生成点位/轨迹/事件）；室内 GPS 基点配准后的相对热力图（总体/频段/小区/基站，可融合扫图样本）、固定色阶、图层批量 PNG + 多页 PDF |
| 结果与导出 | 结果与导出（单页） | `gui/results_page.py` | 工程汇总、点位结果、服务小区/邻区/卫星定位/卫星明细/四周照片/性能/语音/事件明细；顶部只保留「导出中心…」与「打开导出目录」，CSV/详细 PDF 统一在导出中心勾选批量导出（详细 PDF 含总体概况、点位总览、逐点详情、统计图表与室内热力图附页；四周照片页签可双击打开原图） |
| 工参与资料 | 基站工参 | `gui/site_cell_page.py` | 工参库新增/修改/删除（PCI+CI 唯一）、按站点/小区/PCI/CI 搜索、工参邻区整组替换；校验集中在 `services/site_cell_service.py` |

主窗口 `gui/main_window.py` 顶部常驻 `DeviceStatusBar`：设备型号 + 连接方式 +
**工程编号 / 站点 / 楼层 / 当前点位** + 运营商/制式/频段+PCI + **最新卫星位置** +
实时 RSRP/RSRQ/SINR + 采样时间，切模块不消失。位置优先来自实时分析页的
`LiveSnapshot.gnss`（`MonitorPage.snapshot_ready` → 主窗口 → 顶部状态栏）；
未实时采样时显示当前点位最近入库的坐标；没有有效定位或坐标为 `0,0` 时显示 `—`，
不会把 0,0 当成有效位置。
主窗口同时负责工程跨页联动、顶部非模态提示、系统托盘和快捷键。

## 代码结构

```
gui/
  app.py            # 启动入口：配置 -> 建库 -> 服务 -> 主窗口
  context.py        # AppContext：一次构建全部 service（页面共享）
  main_window.py    # 顶部状态栏 + 非模态横幅 + 5 模块导航（页内 Tab） + 托盘/快捷键
  project_page.py   # 工程管理页 + 工程表单/清理/工程包导入预览对话框
  point_page.py     # 采样点配置页 + 地图布点 Tab + 单点新增对话框
  map_image.py      # 平面图位图化：图片走 Qt、PDF 走 pypdfium2，统一输出 PNG 字节
  map_canvas.py     # 地图画布：QGraphicsView + 可拖动的点位标记（归一化坐标）
  device_page.py    # 设备连接页
  execution_page.py # 测试执行页 + 只读平面图（列表/地图双向联动）+ 执行前自检/试拨/人工质量
  monitor_page.py   # 实时分析页（执行期间暂停/恢复）
  trace_page.py     # 测试轨迹页：会话 + 逐样本列表/回放
  site_cell_page.py # 基站工参 + 工参邻区维护页
  geo_map_page.py   # 离线地理源 + 轨迹上图页（室外地图保持原样）
  map_scan_page.py  # 室内扫图采样页：GPS 门控 + 实时指标，只写热力图样本
  indoor_map_page.py # 室内相对热力图页（可包含/排除扫图采样）
  indoor_export_dialog.py # 室内图层批量 PNG + 多页 PDF
  indoor_heatmap_renderer.py # QImage/QPainter 热力图叠加、图例、导出合成
  results_page.py   # 结果与导出页（入口只保留导出中心/打开目录）
  export_center.py  # 导出中心：EXPORT_SPECS + 取数/渲染热力图 + 勾选批量导出 + ZIP
  export_paths.py   # 选文件/选目录/打开目录（页面共用）
  quality_dialog.py # 语音质量大按钮弹窗（数字键/倒计时/任务栏提醒）
  preflight_dialog.py # 自检清单弹窗
  report_document.py # 详细 PDF 报告：概况/点位总览/逐点详情/图表/热力图附页
  report_charts.py  # 报告图表：QPainter 折线/柱状/直方图/环形图 -> QImage
  exporters.py      # CSV 列定义 + write_pdf_report（Qt 打印、资源注册、产物校验）
  settings.py       # gui.ini：窗口、上次工程/页面、执行参数、导出目录
  widgets.py        # Card / MetricChip / DeviceStatusBar / 提示封装
  workers.py        # QRunnable 后台任务（adb、备份不阻塞 UI）
  theme.py          # 统一 QSS 与信号等级配色
```

`gui.ini` 默认放在软件目录，可用环境变量 `FG_GUI_SETTINGS` 指向其它文件；
GUI 冒烟测试使用临时文件，避免污染现场设置。

业务规则集中在：

* `services/point_template_service.py`：`Floor` / `FloorPlan`（底层顶层必测、隔层抽测）、
  `TemplateSet`（9+3 模板）、`PointTemplateService.initialize()`（`INSERT OR IGNORE` 幂等）。
* `services/map_service.py`：`MapService`（平面图导入/更换/删除、标记摆放与进度、
  配准字段读写），`probe_image()` 只解析文件头就能拿到位图尺寸；换图/锚点移动/删除
  会自动让旧配准失效。
* `services/indoor_geometry.py`：局部 ENU + 4 参数相似变换（缩放/旋转/平移），
  纯 Python 高斯消元，不依赖 numpy/scipy。
* `services/indoor_calibration_service.py`：GPS 基点采集（轨迹中位数，回退点位最新定位）、
  异常点剔除、质量分级、`t_map_layer.transform`/`t_map_anchor` 快照与失效规则。
* `services/heatmap_scan_service.py`：GPS 扫图采样（`has_fix`、非 0 坐标、定位年龄、
  可选精度阈值门控），只写 `t_heatmap_scan`；不创建点位/轨迹/事件，坐标仍用平面图配准矩阵。
* `services/indoor_heatmap_service.py`：按总体/频段/小区/基站筛选轨迹与扫图样本、
  按点位聚合或对扫图样本做空间分箱中位数、IDW 网格与固定色阶范围；只读，不改采集结果。
  扫图只增加热力图节点，不计入 `point_count`。
* `services/device_service.py`：`DeviceProfile` / `SignalSnapshot`，复用
  `collector.parsers.registry`，信号口径与采集器一致；`enable_wireless()` 走
  `adb tcpip -> wlan0 -> adb connect`；`initialize_apk()` 负责“查状态 ->
  未安装则 `adb install -r -g` -> 补授权 -> 复查”，设备页对每个在线新序列号
  只自动执行一次，已就绪时不会重复安装。
* `services/maintenance_service.py`：在线备份、带安全副本的还原、按状态/保留天数清理、
  `VACUUM` 整理。
* `services/project_archive_service.py`：`.4gproj` 工程包导出 / 预览 / 导入；
  导出使用只读快照并只保留目标工程，导入永远创建新工程并重映射主键、外键、
  轨迹 JSON 中的已知 ID 与附件路径；schema v6 旧包可导入，v7 新增的扫图表按空表处理。
* `services/preflight_service.py`：执行前只读自检（adb / 设备 / 号码 / 通话状态 / 点位范围），
  返回阻塞项与提醒项，由 `gui/preflight_dialog.py` 展示。
* 数据层新增：`SamplePointDAO.insert_many_ignore()`、`ProjectDAO.delete_by_status()/cascade_counts()`、
  `DatabaseManager.restore()/vacuum()`。

## 交互约定

* adb 扫描每 3 秒一次（可关闭），单台设备失败只在该行显示原因，不影响其它设备；
* 新手机授权 USB 调试后自动安装 `apk/` 下最新的手机端 APK 并授权（可在设备页关闭）；
  设备列表的「手机端 APK」列显示安装/就绪/需开定位/失败，失败后不会每 3 秒重试，
  点「初始化手机（安装 APK）」可手动重装修复；
* 设备断连、扫描失败、射频异常统一走顶部非模态横幅 + 托盘通知，不抢焦点、不阻塞测试；
* 批量初始化可重复点击：已存在的 `(project_id, floor, point_name)` 自动跳过并提示数量；
* USB 直连无法由软件物理断开，界面会明确提示拔线；WiFi 断开走 `adb disconnect`；
* 工程选择在工程页、采样点、执行、实时分析、结果页之间自动同步；打开工程进采样点页，继续测试进执行页；
* 语音质量弹窗支持数字键 `1~5`、10 秒倒计时、任务栏闪烁；未接通/掉话自动记录，不再连续弹窗；
* 快捷键：`Ctrl+1~5` 切换一级模块、`F5` 刷新当前页、`Ctrl+Enter` 测当前点、
  `Ctrl+Shift+Enter` 批量、`F9` 暂停/继续；页内功能用 Tab 切换；
* 顶部位置来自实时分析页的卫星定位：没有有效定位时显示 `—`，不显示 0,0；
  顶部第二行显示工程编号 / 站点 / 楼层 / 当前点位；
* 窗口位置、上次工程/页面、执行参数、扫描间隔、导出目录保存在 `gui.ini`；
* 「执行参数 → Ping 目标」是可编辑下拉：直接输入任意 IP / 域名照旧生效，下拉里预置了国内
  常用免费目标（阿里 / 腾讯 / 百度 / 114 / CNNIC 公共 DNS，外加移动 / 电信 / 联通 DNS 节点，
  见 `collector/network_probe.py` 的 `PING_HOST_PRESETS`）；下拉项带中文说明，但选中后输入框
  和 `gui.ini` 里只留 IP，不会把说明拼进 ping 命令；
* 所有导出只走 `QueryService`，CSV 使用 UTF-8 BOM，PDF 由 `QtPrintSupport` 生成，不新增第三方依赖；
  「导出中心」把点位汇总、PDF、服务小区、邻区、事件、定位、卫星、性能、拨测集中勾选，
  默认导出到 `工程编号_测试结果_时间戳/` 批次目录，可选同时打包 ZIP；
* PDF 测试报告按「总体概况 → 点位总览 → 逐点位详情 → 统计图表 → 室内热力图」分章，
  热力图由导出时按楼层底图与图层实时渲染并作为附页追加；报告层只产出 HTML + `QImage`
  资源，不直接访问数据库，测试可脱离 GUI 检查章节、空值口径与资源键；

## 设备信息与实时监测口径

* 运营商显示统一走 `db.models.operator_display_name()`：46015 / 46020 显示「中国广电」（显示码
  `cbnet`，**不写入** `t_project.operator` 的 CHECK 枚举）；未知 PLMN 显示 `其他（46015）`，
  不再只剩一个「其他」；手机上报的 alpha 名称优先用于显示；
* 「设备连接 → 设备信息」共四个 Tab：**实时信号**（`dumpsys telephony.registry` 主卡）、
  **硬件信息**（`getprop` + 内存 / 存储 / 屏幕分辨率 / 像素密度 / 最高帧率）、
  **电池信息**（`dumpsys battery` + `charge_full_design`）、**系统信息**（SDK / 版本 / 内核 / Java VM / 安全补丁）；
* 设备信息全部是只读 shell（`getprop`、`dumpsys battery`、`cat /proc/meminfo`、`df -k /data`、
  `wm size` / `wm density` / `uname`、`dumpsys display`），同一序列号只读一次并缓存，
  换设备或点「重新读取」才刷新；某条命令读不到只让对应字段显示「—」，不影响其它字段；
* 实时监测的 22 个指标都来自同一次 `MonitorService.sample()`，不会再额外跑 adb；
  卡片里的 `ECI（eNB-小区号）`、`频段 / 双工`、`小区类型` 等文本由 `LiveSnapshot`
  的属性统一生成，界面不重复拼装；
* 打码机型（Android 13+ 的 `CellIdentity.toString()` 把 PCI/CI/TAC/EARFCN 打成 `[****]`）
  每 5 秒读一次手机端 APK（`getAllCellInfo()`），用真实 PCI/CI/TAC/邻区覆盖打码字段；
  registry 仍然每次采样，APK 未安装 / 定位关闭时只影响标识与邻区，界面在邻区卡片里
  写明「辅助 APK 未就绪：原因」，不会把整次采样判失败；
* APK 失败后 10 秒重试一次（原来是 30 秒），解锁手机后能更快恢复真值；
* 锁屏 / Doze 时 `getAllCellInfo()` 会返回空，这时 `MonitorService` 沿用**上一帧成功的**
  PCI/CI/TAC/EARFCN/邻区（最多 5 分钟，`APK_HOLD_S`），`identity_source` 变成
  `apk_cached`，界面用橙字标注「辅助 APK 未就绪（原因），显示 hh:mm:ss 的值」，
  不会在「PCI 42」和「—」之间来回跳；超过 5 分钟就回到真实（打码）状态；
  未打码机型 registry 自己有 PCI，不会被缓存值覆盖；
* 邻区表格每帧都按 `LiveSnapshot.neighbors` 重建；PCI 为空的邻区（只剩电平，
  会被误当成真实邻区）直接过滤，只在邻区信息行注明「另有 N 个被系统打码（无 PCI，已隐藏）」；
* 手机当前只上报服务小区时，表格给出「暂无可用邻区：……本次刷新 xx:xx:xx」占位行，
  并标注数据源（`辅助 APK` / `辅助 APK（缓存）` / `registry`），避免把“手机没上报”误判成界面没刷新；
* 实时趋势曲线用 `LiveSnapshot.value_of(name)` 取数值（文本字段 / 布尔量返回 `None`），
  取不到时曲线自然断开；曲线只保留最近 120 个采样点，切换工程 / 楼层 / 点位会清空重来。
* 「卫星定位」卡片的数据来自 APK 的 `gnss` 节点：`LiveSnapshot.gnss_*` 提供经纬度、海拔、
  水平精度、可见/定位卫星数、平均与最强 CN0、定位时效；室内或未开定位时显示「未采集」
  并写明原因，绝不把 0,0 当成有效坐标；卫星明细逐颗列出星座/编号/CN0/仰角/方位/是否参与定位。
* 采样点配置页「已配置点位」表与测试执行页「点位列表」的「GPS坐标」列，直接显示每个点位
  测试时入库的物理坐标
  （`v_point_gnss` 最新一条，tooltip 带采样时间/卫星数/水平精度）；没测过、室内未定位或
  APK 版本过低时显示 `—`，不会出现 `0,0`。设备页 APK 列对 1.0.0 显示「版本过低」并提示升级。
* 执行参数里的「采集四周照片（东/南/西/北）」默认不勾选；勾选后每个点位开始前手机上会弹出
  相机页，按指南针提示朝向东/南/西/北自动各拍一张，PC 拉回后重新计算 SHA-256 并写入
  `t_point_photo`（schema v4）。照片在 `photos/` 目录，结果页新增「四周照片」页签可查看
  方向/朝向/哈希并双击打开；拍照失败只记提示，不阻断后续射频/性能/拨测步骤。
* 采集点位时最近一次定位与卫星列表随采样点入库（`t_gnss_sample` / `t_gnss_satellite`，
  schema v3），结果页「卫星定位 / 卫星明细」页签与「导出定位 CSV / 导出卫星 CSV」可直接复核；
  复测时如果这次没拿到定位，会清掉该点旧坐标，避免室内点位继续显示上一次室外经纬度；
  超过 5 分钟的缓存坐标（`MAX_GNSS_AGE_S`）会被直接丢弃，防止把上一个点位的坐标记到新点位上。
* 手机端 APK 1.3.0 提供「持续定位」前台服务，但**只能由用户在手机「4G探针」页开启/停止**：
  PC 端不提供开关、不执行 `am startservice` / `appops set`，只通过只读的
  `dumpsys activity services` 和 `appops get` 查看状态（CLI：`apk --live-status`）；
* 持续定位运行时，广播 dump 的 `gnss.source=service`，PC 实时页直接采用并暂停每 20 秒的
  Activity 前台刷新；状态行与「卫星定位」卡片显示「定位通道 手机持续定位」。
  服务未开时仍按原逻辑：首次 / 每 20 秒 `source=activity`，其余 `source=last_known`。

## 地图布点（采样点配置 → 第二个 Tab）

现场用法：

1. 在「楼层 / 点位」里批量初始化点位（地图布点用的是同一批 `t_sample_point`）；
2. 切到「地图布点」，选楼层，点「导入平面图」；
3. 打开「标点模式」，在图上点一下 = 按点位表顺序摆放一个未布点；拖动标记可微调位置；
4. 第一个 Tab 的点位表新增「地图」列，直接显示 已布点 / 未布点。

支持格式与限制：

| 类型 | 处理方式 | 说明 |
| --- | --- | --- |
| PNG / JPG / BMP / TIFF | Qt `QImageReader`（EXIF 自动转正） | 长边压到 4096 像素后以 PNG 入库；单图 ≤ 20 MB |
| PDF | pypdfium2 渲染指定页 → PNG | 内存中完成，不落临时文件；多页 PDF 会先问页码 |
| DXF / DWG | 明确拒绝 | 提示「请在 CAD 中另存为 PDF 或 PNG」（第一版不做 CAD 解析） |

* 位图存 `t_map_layer.image_data`（BLOB）；列表查询只取元数据列，不会把 BLOB 读进内存；
* 标记存 `t_point_marker`，坐标是归一化 0~1，换图/缩放/改分辨率都不影响已布点；
* 换图走 `MapService.replace_floor_map()`：`map_id` 不变，已有标记保留；
* 删除平面图会连带删除该图上的标记（采样点本身不受影响）；
* 地理配准（经纬度/工程坐标）只预留表结构与接口，`set_georeference()` /
  `normalized_to_geo()` / `normalized_to_world()` / `upsert_anchor()` 目前抛 `NotImplementedError`。

## 执行页平面图（只读）

「测试执行」页默认三列：**点位列表 | 平面图 | 执行日志**（`gui.ini` 里只有三项宽度才会复用，
旧版本的 2 列宽度会被忽略并回到默认值）。执行页只做查看，布点/移点仍在「地图布点」页：

* 楼层下拉只列**已有平面图**的楼层；顶部「楼层」切换时地图自动跟到同楼层（该层有图时）；
* 标记颜色 = 测试状态（完成/测试中/失败/跳过/待测），与点位表状态列一致；
* **图上点标记** = 选中对应列表行并显示详情；点位在别的楼层时先把顶部楼层切过去；
* **选中列表行** = 图上对应标记高亮；**双击列表行** = 地图定位（居中）到该点位，
  未布点只提示「该点位还没有布点」；
* 批量执行时 `TestProgress.point_id` 对应的标记持续高亮，方便在图上跟着看进度；
* 底图按 `map_id` 缓存 `QImage`（最多 4 张），切楼层不会反复读 BLOB；地图读不到
  （无图 / 数据损坏）只在卡片底部提示，不影响执行流程；
* 交互：滚轮缩放、中键拖动、双击空白适应窗口；画布复用 `gui/map_canvas.py`，
  执行页用 `set_edit_mode(False)` 关闭拖动，选中标记可用 `MapCanvas.selected_marker_id` 查询。

数据库升级：schema 从 v1 升到 v2（`db/migrations.py`，只新增 `t_map_layer` /
`t_point_marker` / `t_map_anchor` 与视图 `v_map_marker_detail`，不改业务表）。
老库第一次用新版本启动时，会先在线备份成 `survey_data.db.before-v2-YYYYmmdd-HHMMSS`
再升级；升级失败整步回滚，备份可直接用「工程管理 → 数据库还原」恢复。

## 工程包导入 / 导出（.4gproj）

「工程管理」页操作行新增 **导出工程包 / 导入工程包**，用于整工程迁移或交付：

1. 选中工程 → **导出工程包** → 选择保存位置，生成单个 `*.4gproj` 文件；
2. **导入工程包** → 选择 `.4gproj` → 预览来源工程 / 点位 / 会话 / 轨迹 / 附件数量 →
   可修改导入后的工程编号 → 后台导入。

工程包是带版本号的 ZIP：

```
manifest.json                format_version / schema_version=5 / counts / 每个文件的 SHA-256
data/project.db              只含目标工程的 SQLite 子库（保留原主键）
files/photos/<照片ID>/...    四周照片
files/maps/<地图ID>/...      storage_kind=file 的平面图外链文件
files/geo/<地理源ID>/...     离线地理源文件
```

行为约定：

* 导出通过 `DatabaseManager.backup()` 的只读快照完成，不修改当前数据库，不影响正在采集；
  工程包内只保留目标工程，其它工程及其从属数据被隔离；
* 导入**永远创建新工程**，不覆盖已有工程；`project_no` 冲突时自动建议
  `原编号-导入1/2/...`，预览对话框里可改，事务内会再次检查唯一性；
* 全部主键 / 外键重新映射（工程、点位、会话、事件、地图/标记/配准点、GNSS/卫星、
  照片、工参/邻区、地理源），轨迹 `events_json` / `raw_json` 中的已知 ID 同步改写；
  JSON 解析失败只警告并保留原文；
* 导入后瞬时状态归一化：工程 `testing -> paused`、会话 `running -> paused`、
  点位 `testing -> pending`，避免新工程显示为仍在采集；
* 附件路径改写到新工程：`photos/<新工程编号>/<楼层>/p<新点位>_<名称>/`、
  `map_assets/<新工程编号>/`、`geo_assets/<新工程编号>/`；缺失附件只警告，
  数据库路径仍指向新工程的预期位置，不阻断导入；
* 导入前校验 ZIP 路径（拒绝 Zip Slip / 绝对路径 / 符号链接）、manifest 格式与
  schema 版本、数据库 SHA-256 / `integrity_check` / `foreign_key_check`、
  单工程约束和每个附件哈希；导入失败回滚数据库事务并删除本次已复制文件；
* `manifest.json` 不写本机绝对路径；`*.4gproj`、`photos/`、`map_assets/`、
  `geo_assets/` 已加入 `.gitignore`。

## 测试

```powershell
python -m unittest tests.test_point_template tests.test_point_initialize -v
python -m unittest tests.test_maintenance tests.test_device_service tests.test_device_connection -v
python -m unittest tests.test_device_details tests.test_monitor_service -v
python -m unittest tests.test_gui_settings tests.test_preflight_service tests.test_quality_dialog -v
python -m unittest tests.test_map_migration tests.test_map_service tests.test_map_image tests.test_map_canvas -v
python -m unittest tests.test_exporters tests.test_project_archive -v
python -m unittest tests.test_gui_smoke -v      # 无显示器时自动使用 offscreen
python -m unittest discover -s tests -t . -q   # 全量回归
```
