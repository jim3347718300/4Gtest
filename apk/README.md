# 4G 探针（辅助 APK）

> 许可：[GPL-3.0-only](../LICENSE) · 使用前请阅读根目录 [免责声明](../DISCLAIMER.md)：仅限合法授权场景，使用者自行承担合规与安全责任。

## 为什么需要它

Android 13（API 33）起，`CellIdentity.toString()` 会把 **PCI / CI / TAC / EARFCN** 统一打成
`[****]`，所以 `adb shell dumpsys telephony.registry` 在 vivo / 小米 / OPPO 等新机型上
只能拿到 RSRP/RSRQ/SINR，拿不到小区标识。

`TelephonyManager.getAllCellInfo()` 不受这条打码影响：只要 App **持有定位权限且手机定位开关打开**，
就能拿到真实的 `CellIdentityLte/CellIdentityNr`。同时，Android 13+ 的 `dumpsys location`
在多数 ROM 上会把经纬度打码（本机输出 `M:0,0,...`），只有应用内 `LocationManager` 才能拿到真值。

本 APK 做三件事：

1. 被 `am broadcast` 或 Activity 触发；
2. 调 `getAllCellInfo()`，把服务小区 + 邻区写成 JSON；
3. 读取最近一次定位（经纬度/海拔/精度）+ `GnssStatus` 卫星列表（星座/编号/CN0/仰角/方位），
   写进同一个 JSON 的 `gnss` 节点；
4. 写到 `/sdcard/Android/data/com.g4test.cellprobe/files/cells.json`；
5. 采集器用同一条 adb shell 命令 `cat` 回来（见 `collector/apk_probe.py`）。

1.3.0 起增加**持续定位前台服务**：用户在手机上点「开始持续定位」后，服务以
`foregroundServiceType="location"` 常驻，锁屏 / 切换应用仍持续收到 Location 与 GnssStatus；
PC 端只读取，不自动启停（详见下文「持续定位」）。

1.4.0 起增加**点位四周照片**（`PointPhotoActivity`）：PC 拉起相机页 + 指南针，
操作员把手机朝向东/南/西/北各拍一张，照片与 SHA-256 由 PC 拉回入库
（详见下文「四周照片」）。该功能在自动测试里是可选项，默认关闭。

控制页同时增加「服务小区」核心卡片：运营商 / PLMN、制式 / 频段 / 带宽、PCI / EARFCN、
RSRP / RSRQ / SINR / 信号格、TAC / ECI，每 2 秒从 `cells.json` 同源数据刷新一次。
手机端只保留这些现场最常看的信息，不重复 PC 面板的趋势图、事件列表和完整邻区表。

不需要 root，不需要 Xposed，不采集 IMSI/IMEI；定位与卫星数据只落在本机 JSON 和
`survey_data.db` 里，不联网、不外发。

## 编译

要求：JDK 17 + Android SDK Platform 34（Android Studio 自带即可）。命令行构建：

```powershell
cd apk

# 构建 debug 包（自签名，直接安装）
.\gradlew.bat assembleDebug
```

仓库里已带 wrapper（Gradle 8.12 + AGP 8.5.2，已实测通过）。若换机器且 wrapper 不可用，
可先用系统 gradle 重新生成一次：`gradle wrapper --gradle-version 8.12`。

产物：`apk/app/build/outputs/apk/debug/app-debug.apk`

仓库还附带一份当前构建产物副本 `apk/cellprobe-1.4.0.apk`，这样清理 Gradle 构建目录后，
GUI 自动安装仍能找到可用 APK；重新构建后 `find_local_apk()` 会优先使用最新的 `.apk`。

> 注意：旧版 1.0.0（version 1）只上报小区，不包含 `gnss` 节点；
> 1.2.0 有 `gnss` 节点但没有持续定位服务；需要锁屏/切应用仍保持新鲜定位时，
> 请安装 1.3.0+；需要使用「四周照片」时请安装 1.4.0+。
> cells.json 的 `version` 仍为 2（只新增可选字段 `gnss.source`），
> 照片走独立的 photos.json（version 1），数据库 v4 只新增 `t_point_photo` 并按需自动迁移。

也可以直接用 Android Studio `Open` 本目录，然后 `Build > Build Bundle(s)/APK(s) > Build APK(s)`。

## 安装 / 授权

```powershell
# 方式一：让采集器自动找 apk/ 下最新的 apk 并安装（-g 自动授权 + pm grant 兜底）
python -m collector.cli apk --install

# 方式二：显式指定路径
python -m collector.cli apk --install apk\app\build\outputs\apk\debug\app-debug.apk

# 查看是否就绪（安装 / 定位权限 / 定位开关 / 服务状态）
python -m collector.cli apk

# 只读查看手机端持续定位是否运行、悬浮窗是否授权（不会启停服务）
python -m collector.cli apk --live-status

# 多设备同时连接时用 --serial 指定目标（USB / WiFi 序列号可能不同）
python -m collector.cli apk --dump --serial 10AE4Q0LL6006KX

# 单独跑一次 dump，确认能拿到 PCI/CI
python -m collector.cli apk --dump

# 卸载
python -m collector.cli apk --uninstall
```

`apk --install` 使用 `adb install -r -g`（安装即授权定位/电话权限），随后再逐条 `pm grant`，
兼容部分需要显式授权的 ROM。若 ROM 拒绝 `-g` 批量授权，会自动去掉 `-g` 重试一次再逐条授权。
若状态显示“手机定位服务已关闭”，请在系统设置里打开定位；vivo/OPPO 建议把本应用的定位权限
设为「始终允许」，避免后台调用被拦截。

若提示 `INSTALL_FAILED_ABORTED: User rejected permissions`，通常是手机端安装确认被拒绝、
屏幕锁屏，或开发者选项里的「USB 安装」未开启。请解锁并保持亮屏，看到安装弹窗时点
「允许/继续安装」；vivo/OPPO 还需开启「USB 安装」后重试。

## GUI 自动初始化

用 `启动GUI.bat` 打开软件后，设备页默认勾选「自动安装手机端 APK」：任何新手机插上并
授权 USB 调试后，软件会自动查找 `apk/` 下最新的 `.apk`，执行
`adb -s <序列号> install -r -g <apk>` 并补授权。每个序列号在同一会话只自动执行一次；
已安装且就绪的手机不会重复安装。安装状态显示在设备列表「手机端 APK」列，失败会走顶部
横幅提醒；需要重装或修复时，选中手机点「初始化手机（安装 APK）」即可。

## 持续定位（1.3.0，手机端手动开启）

#> 许可：[GPL-3.0-only](../LICENSE) · 使用前请阅读根目录 [免责声明](../DISCLAIMER.md)：仅限合法授权场景，使用者自行承担合规与安全责任。

## 为什么需要它

Android 10+ 的后台广播/后台进程拿不到新的定位：`getLastKnownLocation()` 可能是几分钟前的
缓存，`GnssStatus` 也不会回调。真正让系统持续供数的是**前台服务**（
`foregroundServiceType="location"`），不是悬浮窗。APK 1.3.0 因此增加：

- `ProbeService`：每秒请求 GPS、每 2 秒请求网络定位，注册 `GnssStatus.Callback`，
  结果写入进程内 `GnssState`；常驻低优先级通知，带「立即写入」「停止」按钮；
- `ProbeActivity`：桌面图标入口 / 控制页，显示坐标、精度、时效、逐颗卫星；
  开始/停止、立即写入、显示/隐藏悬浮窗、跳系统授权都在这里；
- `ProbeOverlay`（可选）：`TYPE_APPLICATION_OVERLAY` 悬浮窗，可拖动、可折叠，
  只负责显示和停止/写入；没有悬浮窗权限时不影响持续定位。

### 手机端操作

1. 打开桌面「4G探针」；
2. 确认「定位权限 / 系统定位」为已授权/已开启（页面会直接显示）；
3. 点「开始持续定位」，系统会出现常驻通知；
4. 之后可以锁屏、切到浏览器/相机等；PC 端继续采样即可；
5. 结束时点页面「停止」或通知栏「停止」。服务为 `START_NOT_STICKY`，被系统杀掉不会
   自动复活，避免用户以为已停止却还在耗电。

> Android 12+ 禁止从后台启动前台服务。PC 端**不会**执行 `am startservice` /
> `appops set` 之类的命令，只通过 `dumpsys activity services` 和 `appops get`
> 读取状态；启停必须由用户在手机上完成。

### 权限与 ROM 设置

- `POST_NOTIFICATIONS`（Android 13+）：没有通知权限时前台服务仍能运行，但通知栏不显示
  常驻通知，建议在系统设置里允许；
- `SYSTEM_ALERT_WINDOW`：只有显示悬浮窗才需要，可在页面点「悬浮窗授权」；
- vivo / OPPO：建议在「电池 / 后台耗电管理」里允许本应用后台高耗电，并把定位权限设为
  「始终允许」；否则部分 ROM 会在锁屏后限制网络定位；
- 室内通常只有网络定位（`provider=network`，`accuracy` 20~100 m），没有卫星；
  到室外/窗边等待 10~60 秒才会出现 GPS 与 `satellites`。

### 只读验证

```powershell
# PC 只读状态：运行中 / 未开启 + 悬浮窗权限
python -m collector.cli apk --live-status

# 直接看前台服务（手机端开启后应出现 isForeground=true）
adb -s <序列号> shell dumpsys activity services com.g4test.cellprobe

# 服务在跑时，广播 dump 直接带 source=service / 新鲜 age_s，无需等 Activity
python -m collector.cli apk --dump
```

## JSON 格式（version 2）

```json
{
  "ok": true,
  "source": "apk",
  "version": 2,
  "ts": 1765113000123,
  "sdk": 34,
  "device": "vivo V2309A",
  "location_enabled": true,
  "gnss": {
    "ok": true,
    "source": "service",
    "provider": "gps",
    "lat": 30.123456,
    "lon": 120.123456,
    "alt": 12.3,
    "accuracy": 4.0,
    "accuracy_v": 8.0,
    "speed": 0.0,
    "bearing": 0.0,
    "time": "2026-12-08 14:44:11",
    "age_s": 2.1,
    "visible": 20,
    "used": 12,
    "max_cn0": 42,
    "mean_cn0": 32,
    "satellites": [
      {"constellation": "gps", "svid": 3, "cn0": 41, "elevation": 45.0,
       "azimuth": 123.0, "used": true},
      {"constellation": "beidou", "svid": 12, "cn0": 38, "elevation": 60.0,
       "azimuth": 210.0, "used": true}
    ]
  },
  "subs": [
    {
      "sub_id": 1,
      "slot": 0,
      "carrier": "中国移动",
      "operator": "46000",
      "data_rat": "LTE",
      "voice_rat": "LTE",
      "data_reg_state": 0,
      "voice_reg_state": 0,
      "channel_number": 39148,
      "bandwidths_khz": [20000],
      "signal": {"rsrp": -91, "rsrq": -7, "rssi": -55, "sinr": 24, "level": 4, "ta": 12},
      "cells": [
        {"rat": "LTE", "registered": true, "pci": 42, "ci": 139814401, "tac": 32160,
         "earfcn": 39148, "bands": [40], "bandwidth_khz": 20000,
         "mcc": "460", "mnc": "00", "rsrp": -91, "rsrq": -7, "rssi": -55,
         "sinr": 24, "level": 4, "ta": 12}
      ]
    }
  ]
}
```

失败时写 `{"ok": false, "error": "定位权限未授予", ...}`，采集器会把它当成
“APK 不可用”并自动降级为纯 dumpsys 口径（PCI/CI 按空值入库，绝不写 0）。

`gnss` 节点单独失败不会影响小区数据（例如室内没有定位时 `gnss.ok=false`，
采集器只记录「未采集」，不写 0,0）；旧版 APK 没有 `gnss` 节点，解析为 `None`。

`gnss.source` 表示定位来自哪条通道：

| 值 | 含义 |
| --- | --- |
| `service` | 手机端持续定位服务在供数（锁屏也新鲜，PC 首选） |
| `activity` | 服务未开时，`CellDumpActivity` 前台一次性请求（最多等 2 秒） |
| `last_known` | 服务未开时的广播通道，只能拿系统缓存位置，靠 `age_s` 判断新鲜度 |
| `apk` | 1.2.0 旧包未写 source，解析默认值 |

NR 小区使用 `nci` / `nrarfcn` / `bands`，`rat` 为 `"NR"`；LTE 邻区只需要
`pci` + `earfcn` + `rsrp`。

实测注意（vivo V2309A / Android 16 / SDK 37）：

- 该机 `mCellInfo` 里 `mBandwidth=2147483647`、`rssnr=0`、`ta=1282`，与 dumpsys
  的 RSRP/RSRQ/SINR 口径不一致。APK 现在会用 `TelephonyManager.getSignalStrength()`
  与 `ServiceState.getCellBandwidths()` 覆盖服务小区的 RSRP/RSRQ/RSSI/SINR/TA 和带宽，
  所以 `cells.json`（以及手机端卡片）与 PC 面板读到的是同一组数字；
- 只有上述公开 API 也拿不到时，才回退到 `CellInfo` 原值，不会写 0 或
  `2147483647` 这类不可用值；
- 打码只影响 `toString()`，`getAllCellInfo()` 仍能拿到真实 `pci=58 / ci=71675138 /
  tac=17365 / earfcn=39148 / band=B40`；
- 非 root 机型 `getAllCellInfo()` 往往只返回服务小区，手机端邻区行会显示
  「系统仅返回服务小区（非 root 限制）」，这不是解析失败；PC 面板仍按 dumpsys
  口径展示邻区。

## 触发的 adb 命令

```text
rm -f /sdcard/Android/data/com.g4test.cellprobe/files/cells.json
am broadcast -n com.g4test.cellprobe/.DumpReceiver -a com.g4test.cellprobe.DUMP
# 若广播路径没写出文件（部分 ROM 后台限制），回退到 Activity：
am start -W -n com.g4test.cellprobe/.CellDumpActivity
cat /sdcard/Android/data/com.g4test.cellprobe/files/cells.json 2>/dev/null || true
```

广播默认是同步等待的（`am broadcast` 会等 receiver 返回），因此一次 adb 往返即可拿到当次结果；
`rm -f` 保证不会读到旧数据。末尾 `|| true` 是给“APK 未安装”这种情况用的：`cat` 失败不再被
误报成 adb 出错，采集器会拿到空输出并降级为纯 dumpsys 口径。

需要**新鲜定位**时（点位采集结束时、实时页每 20 秒），采集器改用前台通道：

```text
rm -f /sdcard/Android/data/com.g4test.cellprobe/files/cells.json
am start -W -n com.g4test.cellprobe/.CellDumpActivity
cat /sdcard/Android/data/com.g4test.cellprobe/files/cells.json 2>/dev/null || true
```

如果手机端持续定位服务正在运行，广播 dump 会直接读到服务 1 Hz 写入的
`GnssState`（`source=service`，`age_s` 通常 < 2 秒），不必再启动 Activity；
PC 实时页识别到 `source=service` 后也会暂停每 20 秒的前台刷新。

Activity 使用 `Theme.NoDisplay`，不闪屏；因为广播在 Android 10+ 属于后台上下文，
定位只能拿到缓存值（`age_s` 可能几十秒），主动请求也会被系统限流。

室内通常没有 GPS 卫星：JSON 里只有 `network` 定位（`accuracy` 几十米）、`satellites` 为空，
界面显示「未采集 / 暂无卫星明细」并写明原因；到室外可见天空后会带上逐颗卫星的
星座/编号/CN0/仰角/方位。`(0,0)` 这类哑值解析时会丢弃，不会入库。

## 四周照片（1.4.0）

自动测试勾选「采集四周照片」后，PC 不用系统相机，而是拉起本 APK 的 `PointPhotoActivity`
（相机预览 + 指南针），按象限各拍一张并记录拍摄时的磁北朝向：

| 顺序 | 方向 | 朝向范围 |
| --- | --- | --- |
| 1 | 东 | 45° ~ 135° |
| 2 | 南 | 135° ~ 225° |
| 3 | 西 | 225° ~ 315° |
| 4 | 北 | 315° ~ 45°（跨正北） |

* 操作员把手机转向目标方向，进入象限并稳定 0.6 秒后自动拍照；没有方向传感器或朝向不理想时
  可点「手动拍照」，`heading` 记录实际读数（无传感器为 null），`in_range` 标记是否落在象限内；
* 每拍一张都会更新 `files/photos.json`（PC 每秒轮询拿进度），四张齐了写 `ok=true`；
* 照片存 `files/photos/<point_id>/<seq>_<direction>.jpg`，JSON 内附 `sha256/bytes/width/height/time`；
* PC 端 `adb pull` 后会**重新计算 SHA-256** 入库（`t_point_photo`），手机端哈希只用于比对；
* 点「取消」或按返回键写 `ok=false, error=操作员取消拍照`，PC 记一条「照片未完成」后继续射频采集。

PC 端触发命令（`photos.json` 会先被删除，避免读到上一轮）：

```text
rm -f /sdcard/Android/data/com.g4test.cellprobe/files/photos.json
am start -W -n com.g4test.cellprobe/.PointPhotoActivity --ei point_id 12 --es point_name "1F-大厅"
cat /sdcard/Android/data/com.g4test.cellprobe/files/photos.json   # 每秒轮询
```

成功时 JSON 结构（手机侧写，PC 侧只读）：

```json
{
  "ok": true, "version": 1, "point_id": 12, "point_name": "1F-大厅",
  "compass_available": true, "total": 4, "done": 4,
  "started": "2026-12-09 10:00:00", "updated": "2026-12-09 10:01:20",
  "finished": "2026-12-09 10:01:20",
  "photos": [
    {"seq": 1, "direction": "east", "label": "东", "heading": 88.4, "in_range": true,
     "file": "/sdcard/Android/data/com.g4test.cellprobe/files/photos/12/1_east.jpg",
     "relative": "photos/12/1_east.jpg", "bytes": 912345,
     "sha256": "…", "time": "2026-12-09 10:00:38", "auto": true,
     "width": 1600, "height": 1200}
  ]
}
```

> 注意：相机页必须在前台且手机已解锁；ROM 若禁止后台启动 Activity，`am start` 会失败，
> PC 端提示「无法启动手机端拍照界面」。1.3.0 及更早版本没有该 Activity，勾选拍照前需先升级。

## 安全说明

- `DumpReceiver` 为 `exported="true"`（shell 才能显式广播），任意应用也能触发一次 dump，
  但只会覆盖本应用私有外部目录下的 `cells.json`，不涉及隐私数据外发。
- `ProbeActivity` 为 `exported="true"`（桌面入口），启动服务只在用户点按「开始持续定位」
  时发生；`ProbeService` 本身 `exported="false"`，其他应用无法直接启动，也没有
  自动启动的 Intent extra。
- 不申请 `ACCESS_BACKGROUND_LOCATION`，不读 IMSI/IMEI/SN，不请求网络权限。
