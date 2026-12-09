# 免 root ADB 采集器（segment 2）

把手机上的 4G 射频数据拉下来，解析、聚合后写进 `survey_data.db`，落库只走
`services/SampleResultService`（一个采样点一个事务），断点续测与失败回滚由 segment 1 保证。

> 许可：[GPL-3.0-only](../LICENSE) · 使用前请阅读根目录 [免责声明](../DISCLAIMER.md)：仅限合法授权场景，使用者自行承担合规与安全责任。

## 目录

```
collector/
  config.py           采集参数（adb 路径 / 间隔 / 次数 / 超时），支持环境变量覆盖
  errors.py           领域异常 + AdbResult
  adb_locator.py      定位 adb.exe（tools/platform-tools > PATH）
  adb_client.py       adb 进程封装：超时、重试、UTF-8、CREATE_NO_WINDOW
  device.py           设备发现 / 设备档案 / USB 切 WiFi（mDNS + wlan0）
  device_details.py   设备硬件/电池/系统信息（getprop + battery + meminfo + df + wm/display）
  vendor_profiles.py  厂商差异表（vivo/华为/小米/OPPO/通用）
  command_batch.py    一次 shell 跑多条命令（标记切分），probe 用
  probe.py            原始报文落盘（离线复核 / 标定正则）
  sampler.py          采样节奏 + 诚实速率（实际间隔 = max(设定, RTT*1.2)）
  events.py           事件状态机（弱覆盖/脱网/干扰/SINR 骤降/掉话/小区变更）
  merge.py            快照 -> 采样指标 -> 聚合入库模型
  stats.py            均值/极值/标准差 + MAD 剔除离群点
  parsers/            纯文本解析（dumpsys registry / getprop / 频点换算）
  collect_service.py  编排：设备 -> 采样 -> 聚合 -> 提交（CLI 与界面唯一入口）
  photo_capture.py    四周照片（可选）：拉起手机相机 + 指南针、轮询进度、adb pull、SHA-256
  cli.py              命令行
```

运行时目录：`logs/`（日志与原始报文）、`photos/`（四周照片，按工程/楼层/点位分目录）。

## 快速开始

```powershell
# 1. 首次：USB 连着手机，切成 WiFi（只需一次；重启手机后要重做）
python -m collector.cli devices        # 确认设备在线（未授权先去手机上点“允许”）
python -m collector.cli info           # 看设备档案与本机可采字段
python -m collector.cli pair           # adb tcpip 5555 + 读取 wlan0 + adb connect

# 2. 拔掉数据线，确认 WiFi 仍在线
python -m collector.cli connect
python -m collector.cli continuous --interval 1000     # 实时看电平，不入库

# 3. 采集一个点位（写入 survey_data.db）
python -m collector.cli collect --point 12 --count 10 --interval 500

# 4. 按工程批量（自动跳过已完成点位，失败点下次优先重试）
python -m collector.cli collect --project 1 --limit 20
```

常用参数：`--serial`（USB 序列号或 `IP:5555`）、`--db`（数据库路径）、`--append`
（保留该点历史数据，默认覆盖）、`--quiet`（不打印逐次进度）、`--verbose`（调试日志）。

## 真机实测结论（vivo V2309A / Android 17 / SDK 37 / MTK）

| 项 | 结果 | 说明 |
| --- | --- | --- |
| RSRP / RSRQ / SINR(rssnr) / RSSI / level | ✅ | 来自 `mSignalStrength` 的 `mLte` 段，兜底用 `mCellInfo` 主小区 |
| EARFCN | ✅ | `ServiceState.mChannelNumber`（仅 LTE 在服时采用，B40 实测 38950/39148） |
| 频段 / 带宽 | ✅ | `mBands` / `mCellBandwidths`（kHz，自动换算 MHz） |
| MCC / MNC / 运营商 | ✅ | `rRplmn`、`cellIdentity.mMcc/mMnc`；中文运营商名按 UTF-8 正确解码 |
| PCI / CI / eNB / TAC | ❌ | **Android 13+ 的 `CellIdentity.toString()` 把四个字段强制打成 `[****]`，非 root 无关** |
| 邻区 | ⚠️ | 数量随位置/驻留状态变化：实测 `mCellInfo` 可能是 1 主 + 7 邻，也可能只有 1 个主小区；打码邻区没有 PCI/EARFCN，无法入 `t_lte_neighbor_cell`（该表 `pci NOT NULL`）；手机端 APK 的 `getAllCellInfo()` 能拿到真实 PCI/EARFCN/电平，实时分析页每 5 秒读一次并优先展示 |
| PRB / MCS / BLER / TxPower / MIMO / MAC 速率 | ❌ | 需要 root 或 diag 口，普通 dumpsys 不暴露；`raw_json.missing` 会列出 |
| 通话状态 / 断开原因 | ✅ | `mCallState`、`mCallDisconnectCause`、`mImsCallDisconnectCause`，掉话判定用 |
| radio logcat | ❌ | 该机 radio 缓冲区几乎为空（仅 IMS 行）；事件靠逐次快照差分，不依赖日志流 |

**无线连接**：`adb tcpip 5555` 后 adbd 同时监听 USB 与 TCP；mDNS 会广播
`adb-<serial>-xxxx _adb._tcp. <ip>:5555`，所以拔线后 `connect` 能自动找到设备。
该机 wlan0 使用随机化 MAC，**不能**靠 ARP 的 MAC 反查 IP（之前 10.141.243.144 的 ARP
记录是另一台设备），只认 mDNS 与设备自报的 wlan0 地址。

**采样节奏**：实测 `adb shell dumpsys telephony.registry` 往返 ~140ms（USB）/ ~150-320ms（WiFi），
500ms 间隔可以稳住；若 adb 变慢，程序会把实际间隔放宽并在结果里给出提示，不伪造"500ms 采样"。


## 设备信息（硬件 / 电池 / 系统）

`collector/device_details.py` 给「设备连接 → 设备信息」Tab 供数，全部是只读 shell：

| 命令 | 取到的字段 |
| --- | --- |
| `getprop` | 品牌 / 型号 / 硬件 / 支持的 ABI / ID / DISPLAY / BOARD / 产品-设备 / 基带 / 序列 / SDK / RELEASE / 版本名 / BOOTLOADER / JAVA VM / OS 版本 / 安全补丁 |
| `dumpsys battery` | 状态 / 类型 / 健康 / 电源 / 百分比 / 电压 / 温度（Android 12+ 只有 `USB powered: true` 也能识别） |
| `cat /proc/meminfo` | 内存 已用/全部（`MemAvailable` 缺失时退回 `MemFree`） |
| `df -k /data` | 存储 已用/全部（优先 `/data`，没有就取第一行数据分区） |
| `wm size` / `wm density` / `uname -m` / `uname -r` | 分辨率 / 像素密度 / 屏幕尺寸（`hypot(w,h)/density`）/ 架构 / 内核 |
| `dumpsys display` | 屏幕最高刷新率（`mRefreshRate` / `renderFrameRate` / `NN fps`） |
| `charge_full_design` | 电池设计容量（µAh ≥ 20000 自动除 1000，夹在 500~20000 mAh） |

* 解析函数都是纯函数（`parse_battery` / `parse_meminfo` / `parse_df` / `parse_wm_size` /
  `parse_refresh_hz` / `parse_system_shell` / `parse_capacity_mah`），可直接用报文夹具单测；
* 返回 `DeviceDetails.sections`（硬件 / 电池 / 系统三组中文键），拿不到的字段直接省略，
  界面显示「—」，不会因为某一条命令失败丢掉其它字段；
* `getprop` 失败会抛 `CollectorError`（设备已掉线），其余命令失败只让对应字段为空。

## 数据口径

1. **采样**：每个采样点默认 10 次快照（`--count`），间隔默认 1000ms（`--interval`）。
   一次采样 = 一次 `dumpsys telephony.registry`，从 `last known state` 里取主卡（优先 LTE 在服）。
2. **聚合**：数值字段取均值（MAD 剔除离群点），标识字段取众数；
   若点位期间 PCI/频点发生变化，会按 `(pci, earfcn)` 拆成多行服务小区。
   `sample_count` = 有效样本数；拿不到电平的样本不计入，**绝不写 0 冒充测量值**。
3. **原始报文**：`t_lte_serving_cell.raw_json` 保存每次采样的精简序列、设备档案、厂商能力矩阵、
   实际采样间隔与 `missing` 列表，复核时不用重连手机。
4. **事件**：`events.py` 的差分状态机，5 秒冷却去重。当前不改动 `db/models.EVENT_TYPE`，
   新语义（脱网 / 小区变更）落到 `event_type='other'`，真正类型写在 `event_detail.kind`：

   | kind | event_type | 触发条件 |
   | --- | --- | --- |
   | `weak_coverage` | `weak_coverage` | RSRP ≤ -105dBm（回升到 -100dBm 重新武装） |
   | `sinr_drop` | `interference` | 3 个样本内 SINR 下降 ≥ 6dB |
   | `interference` | `interference` | RSRP ≥ -95dBm 且 SINR ≤ 0dB |
   | `out_of_service` | `other` | 由在服变为脱网 |
   | `handover_fail` | `handover_fail` | 通话中脱网 |
   | `call_drop` | `call_drop` | 通话结束且断开原因非正常（或脱网） |
   | `cell_change` | `other` | PCI 变化（仅未打码机型可触发） |

   以后 `EVENT_TYPE` 增加 `out_of_service` / `sinr_drop` / `cell_reselection` 等编码时，
   只改 `collector/events.py` 的 `EVENT_TYPE_FOR_KIND` 一行，历史数据不受影响。

## 失败与续测

* 采样连续失败 3 次 → 抛 `CollectorError`，事务外把点位标记 `failed`，下次 `resume_point` 优先重试；
* 提交阶段任何异常 → `SampleResultService` 整体回滚并标记 `failed`（segment 1 已保证）；
* `adb` 超时 / offline → 自动 `adb reconnect offline` 重试一次；`unauthorized` / 多设备会给中文提示。

## 辅助 APK 与持续定位

* `collector/apk_probe.py` 负责安装 / 触发 / 读回 `com.g4test.cellprobe` 的 JSON；
* APK 1.3.0 起可在手机端手动开启持续定位前台服务，`gnss.source=service` 表示锁屏也新鲜的
  服务数据；`activity` 表示服务未开时的一次性请求，`last_known` 表示广播只拿到缓存位置；
* `apk_probe.ApkStatus` 只读记录 `live_running`（`dumpsys activity services`）与
  `overlay_allowed`（`appops get SYSTEM_ALERT_WINDOW`）；PC 不提供启停，也不改 appops；
* CLI：`python -m collector.cli apk --live-status` 可查看运行状态；`apk --dump` 在服务运行时
  会直接返回 `source=service`，无需等 Activity 的 2 秒窗口。
* `ApkStatus.supports_gnss`（`versionCode >= 2` / APK 1.2.0+）区分「权限就绪」与「能采坐标」：
  1.0.0 在设备页显示「版本过低」，采集后 `warnings` 会写明「未记录 GPS 坐标」并提示升级，
  不能再把「已就绪」当成「有经纬度」；采样点配置页与测试执行页的点位列表都带「GPS坐标」列，
  取自 `v_point_gnss`（每点最新定位）；结果 CSV 的「纬度/经度/定位卫星数/定位时间」列可直接出报告。

## 点位四周照片（可选，APK 1.4.0+）

自动测试勾选「采集四周照片」时，每个点位开始前先拍 4 张现场照片（东/南/西/北），再采射频：

* `collector/photo_capture.py` 负责 `rm -f photos.json` → `am start .PointPhotoActivity` →
  每秒 `cat photos.json` 拿进度 → 四张齐了逐张 `adb pull`；
* 朝向由手机端指南针判断（东 45°–135°、南 135°–225°、西 225°–315°、北 315°–45°），
  朝向稳定 0.6 秒自动拍，也可手动拍；`in_range=0` 表示拍摄时朝向跑出象限；
* PC 对拉回文件重新计算 SHA-256（不信任手机端上报值），照片存
  `photos/<工程>/<楼层>/p<点位>_<名称>/`，路径与哈希写 `t_point_photo`
  （schema v4，每点最多 4 行，重拍覆盖旧照片）；
* 失败（未装 1.4.0+ / 无相机权限 / 操作员取消 / 超时）只记一条「四周照片未完成」，
  不阻断射频 / Ping / 速率 / 拨测；结果页「四周照片」页签可查看方向、朝向、哈希并双击打开原图。

## 日志

* 控制台 + `logs/collector.log`（由 `collector/log_setup.py` 统一初始化）：
  2 MB × 3 份自动滚动、固定 UTF-8，现场连跑不会把磁盘写满；
* `FG_LOG_DIR=D:\logs` 可改日志目录；`FG_NO_FILE_LOG=1` 只输出到控制台
  （`tests/__init__.py` 默认打开，避免用例日志写进现场日志）；
* GUI 用同一套逻辑写 `logs/gui.log`，启动包装脚本的 stderr 重定向只是兜底。

## 测试

```powershell
python -m compileall -q collector
python -m unittest discover -s tests -t .
```

采集器测试全部用假 adb 进程（`tests/collector_fixtures.FakeRunner`）与真机报文夹具：

* `tests/fixtures/registry_vivo_v2309a.txt`：真机原始报文裁剪版（打码机型，2 张卡）；
* `tests/fixtures/registry_lte_open.txt`：构造的未打码报文（B3 / PCI 42 / 邻区 PCI 43）；
* `tests/fixtures/getprop_vivo_v2309a.txt`：设备档案属性。

覆盖点：频点换算、PLMN、哑值/打码过滤、双卡选主卡、邻区聚合与切换候选、事件状态机与冷却、
MAD 统计、adb 超时重试、设备冲突选择、USB 切 WiFi、CLI 离线解析、端到端提交与失败回滚。

## 后续（segment 3 之前要决策的点）

* **PCI/CI 缺口**：已由辅助 APK（`getAllCellInfo()`，adb 安装、免 root）解决；
  见 `collector/apk_probe.py` 与 `apk/README.md`。若现场不允许装 APK，仍会降级为纯
  registry 口径（PCI/CI 留空，绝不写 0）。
* **性能与语音**：`PerformanceTest`（ping/上传/下载）与 `VoiceCallTest`（拨测/MOS）留到 segment 3，
  采集器已把通话状态与断开原因解析好，接上即可。
* **界面**：`CollectService.collect_point(..., on_progress=回调)` 已按 UI 友好的粒度回调
  （每次采样一行 `CollectProgress`），GUI 直接绑定即可。
