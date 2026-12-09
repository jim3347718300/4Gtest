package com.g4test.cellprobe;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.location.LocationManager;
import android.os.Build;
import android.telephony.CellIdentityLte;
import android.telephony.CellIdentityNr;
import android.telephony.CellInfo;
import android.telephony.CellInfoLte;
import android.telephony.CellInfoNr;
import android.telephony.CellSignalStrength;
import android.telephony.CellSignalStrengthLte;
import android.telephony.CellSignalStrengthNr;
import android.telephony.ServiceState;
import android.telephony.SignalStrength;
import android.telephony.SubscriptionInfo;
import android.telephony.SubscriptionManager;
import android.telephony.TelephonyManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStreamWriter;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

/**
 * getAllCellInfo() -> cells.json。
 *
 * <p>只依赖 Android Framework API（org.json 与 telephony），不引入任何第三方库，
 * 保证离线环境 / 没有 AndroidX 仓库时也能编过。
 *
 * <p>写文件走“临时文件 + rename”，避免 adb 恰好在写一半时 cat 到残缺 JSON
 * （采集端另有 rm -f 与新文件名兜底）。
 */
final class CellDumpWriter {

    static final String FILE_NAME = "cells.json";
    private static final int UNAVAILABLE = Integer.MAX_VALUE;
    private static final int UNAVAILABLE_NEG = Integer.MIN_VALUE;

    private CellDumpWriter() {
    }

    static File targetFile(Context context) {
        File dir = context.getExternalFilesDir(null);
        if (dir == null) {
            dir = context.getFilesDir();
        }
        //noinspection ResultOfMethodCallIgnored
        dir.mkdirs();
        return new File(dir, FILE_NAME);
    }

    /** 触发一次 dump；任何异常都写 ok=false，绝不让调用方（adb）等超时。 */
    static void write(Context context) {
        write(context, false);
    }

    /**
     * @param waitGnss true 时等待前台定位/GnssStatus（Activity 通道）；
     *                 false 时只读缓存定位，避免广播通道白等 2 秒。
     */
    static void write(Context context, boolean waitGnss) {
        JSONObject payload;
        try {
            payload = build(context, waitGnss);
        } catch (Throwable error) {
            payload = new JSONObject();
            try {
                payload.put("ok", false);
                payload.put("source", "apk");
                payload.put("version", 2);
                payload.put("ts", System.currentTimeMillis());
                payload.put("sdk", Build.VERSION.SDK_INT);
                payload.put("device", Build.MANUFACTURER + " " + Build.MODEL);
                payload.put("error", error.getClass().getSimpleName() + ": " + error.getMessage());
            } catch (Throwable ignored) {
                // JSONObject.put 只在 key 为 null 时抛出，这里不可能
            }
        }
        writeAtomically(targetFile(context), payload.toString());
    }

    static JSONObject build(Context context) throws Exception {
        return build(context, false);
    }

    static JSONObject build(Context context, boolean waitGnss) throws Exception {
        JSONObject root = new JSONObject();
        root.put("ok", true);
        root.put("source", "apk");
        root.put("version", 2);
        root.put("ts", System.currentTimeMillis());
        root.put("sdk", Build.VERSION.SDK_INT);
        root.put("device", Build.MANUFACTURER + " " + Build.MODEL);
        root.put("location_enabled", isLocationEnabled(context));

        boolean fine = context.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION)
                == PackageManager.PERMISSION_GRANTED;
        JSONObject permissions = new JSONObject();
        permissions.put("fine_location", fine);
        permissions.put("read_phone_state",
                context.checkSelfPermission(Manifest.permission.READ_PHONE_STATE)
                        == PackageManager.PERMISSION_GRANTED);
        root.put("permissions", permissions);

        // GNSS 是增强信息：单独 try/catch，失败不能影响小区数据采集。
        try {
            root.put("gnss", GnssCollector.collect(context, waitGnss));
        } catch (Throwable error) {
            JSONObject gnss = new JSONObject();
            try {
                gnss.put("ok", false);
                gnss.put("error", error.getClass().getSimpleName() + ": " + error.getMessage());
            } catch (Throwable ignored) {
                // 固定 key，不会抛
            }
            root.put("gnss", gnss);
        }

        TelephonyManager base = (TelephonyManager) context.getSystemService(Context.TELEPHONY_SERVICE);
        if (base == null) {
            root.put("ok", false);
            root.put("error", "设备没有 TelephonyManager（不是手机 / 无电话功能）");
            return root;
        }

        JSONArray subs = new JSONArray();
        List<SubscriptionInfo> infos = activeSubscriptions(context);
        if (infos.isEmpty()) {
            JSONObject sub = dumpSub(base, null);
            subs.put(sub);
            if (!sub.optBoolean("has_cell", false)) {
                root.put("ok", false);
                root.put("error", fine
                        ? "getAllCellInfo 返回空：请打开手机定位开关（并允许后台定位）"
                        : "缺少定位权限：请执行 adb shell pm grant com.g4test.cellprobe "
                        + "android.permission.ACCESS_FINE_LOCATION");
            }
        } else {
            boolean anyCell = false;
            for (SubscriptionInfo info : infos) {
                TelephonyManager tm = base.createForSubscriptionId(info.getSubscriptionId());
                JSONObject sub = dumpSub(tm, info);
                subs.put(sub);
                anyCell |= sub.optBoolean("has_cell", false);
            }
            if (!anyCell) {
                root.put("ok", false);
                root.put("error", "getAllCellInfo 返回空：请打开手机定位开关并授予定位权限");
            }
        }
        root.put("subs", subs);
        return root;
    }

    /**
     * 只读服务小区核心字段（控制页使用）：不采集 GNSS、不写文件。
     *
     * <p>返回结构与 {@code cells.json} 的 {@code subs[]} 相同；双卡时优先返回
     * 第一张已经驻网（{@code has_cell=true}）的卡，避免页面显示空卡。
     */
    static JSONObject readServing(Context context) {
        try {
            TelephonyManager base = (TelephonyManager) context.getSystemService(Context.TELEPHONY_SERVICE);
            if (base == null) {
                return errorPayload("设备没有 TelephonyManager（不是手机 / 无电话功能）");
            }
            List<SubscriptionInfo> infos = activeSubscriptions(context);
            if (infos.isEmpty()) {
                return dumpSub(base, null);
            }
            JSONObject fallback = null;
            for (SubscriptionInfo info : infos) {
                TelephonyManager tm;
                try {
                    tm = base.createForSubscriptionId(info.getSubscriptionId());
                } catch (Throwable ignored) {
                    tm = base;
                }
                JSONObject sub = dumpSub(tm, info);
                if (fallback == null) {
                    fallback = sub;
                }
                if (sub.optBoolean("has_cell", false)) {
                    return sub;
                }
            }
            return fallback != null ? fallback : errorPayload("未找到可用的 SIM 卡");
        } catch (Throwable error) {
            return errorPayload(error.getClass().getSimpleName() + ": " + error.getMessage());
        }
    }

    private static JSONObject errorPayload(String message) {
        JSONObject payload = new JSONObject();
        try {
            payload.put("ok", false);
            payload.put("error", message);
        } catch (Throwable ignored) {
            // key 固定非空，不会抛
        }
        return payload;
    }

    private static List<SubscriptionInfo> activeSubscriptions(Context context) {
        List<SubscriptionInfo> result = new ArrayList<>();
        try {
            SubscriptionManager manager =
                    (SubscriptionManager) context.getSystemService(Context.TELEPHONY_SUBSCRIPTION_SERVICE);
            if (manager == null) {
                return result;
            }
            List<SubscriptionInfo> infos = manager.getActiveSubscriptionInfoList();
            if (infos != null) {
                result.addAll(infos);
            }
        } catch (Throwable ignored) {
            // 无 READ_PHONE_STATE 时部分 ROM 直接抛 SecurityException：退化为默认卡
        }
        return result;
    }

    private static JSONObject dumpSub(TelephonyManager tm, SubscriptionInfo info) {
        JSONObject sub = new JSONObject();
        try {
            int subId = info != null ? info.getSubscriptionId() : SubscriptionManager.getDefaultSubscriptionId();
            if (subId >= 0 && ok(subId)) {
                sub.put("sub_id", subId);
            }
            if (info != null) {
                if (ok(info.getSimSlotIndex())) {
                    sub.put("slot", info.getSimSlotIndex());
                }
                CharSequence carrier = info.getCarrierName();
                if (carrier != null && carrier.length() > 0) {
                    sub.put("carrier", carrier.toString());
                }
            }
            String operator = safeNetworkOperator(tm);
            if (operator != null) {
                sub.put("operator", operator);
            }
            // 这两条在无 READ_PHONE_STATE 时会抛 SecurityException，单独兜住，
            // 不能因为读不到制式就整张卡作废（小区列表仍可能可用）。
            sub.put("data_rat", safeNetworkType(tm, true));
            sub.put("voice_rat", safeNetworkType(tm, false));

            ServiceState state = null;
            try {
                state = tm.getServiceState();
            } catch (Throwable ignored) {
                // 无 READ_PHONE_STATE 时服务状态不可读，留空
            }
            if (state != null) {
                if (ok(state.getState())) {
                    sub.put("voice_reg_state", state.getState());
                }
                Integer dataReg = callInt(state, "getDataRegState");
                if (dataReg != null && ok(dataReg)) {
                    sub.put("data_reg_state", dataReg);
                }
            }

            JSONArray cells = new JSONArray();
            JSONObject serving = null;
            List<CellInfo> all = null;
            try {
                all = tm.getAllCellInfo();
            } catch (Throwable ignored) {
                // 权限 / 定位关闭时各 ROM 行为不一，统一按“无小区”处理
            }
            if (all != null) {
                for (CellInfo cell : all) {
                    JSONObject item = dumpCell(cell);
                    if (item == null) {
                        continue;
                    }
                    cells.put(item);
                    if (serving == null && item.optBoolean("registered", false)) {
                        serving = item;
                    }
                }
            }
            sub.put("cells", cells);
            sub.put("has_cell", cells.length() > 0);
            JSONArray bandwidths = new JSONArray();
            java.util.Set<Integer> seen = new java.util.HashSet<>();
            for (int index = 0; index < cells.length(); index++) {
                JSONObject item = cells.optJSONObject(index);
                if (item == null || !item.has("bandwidth_khz")) {
                    continue;
                }
                int kHz = item.optInt("bandwidth_khz", 0);
                if (kHz > 0 && seen.add(kHz)) {
                    bandwidths.put(kHz);
                }
            }
            // 部分 ROM（如 vivo）CellIdentityLte.getBandwidth() 返回不可用，
            // 但 ServiceState 里带宽是准的（面板也是读这个口径），这里补上。
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P && state != null) {
                try {
                    int[] stateWidths = state.getCellBandwidths();
                    if (stateWidths != null) {
                        for (int kHz : stateWidths) {
                            if (kHz > 0 && seen.add(kHz)) {
                                bandwidths.put(kHz);
                            }
                        }
                    }
                } catch (Throwable ignored) {
                    // 老 ROM / 无权限：忽略，保留 CellInfo 的带宽
                }
            }
            if (bandwidths.length() > 0) {
                sub.put("bandwidths_khz", bandwidths);
            }
            if (serving != null) {
                mergeLiveSignal(tm, serving);
                JSONObject signal = new JSONObject();
                for (String key : new String[]{"rsrp", "rsrq", "rssi", "sinr", "level", "ta"}) {
                    if (serving.has(key)) {
                        signal.put(key, serving.get(key));
                    }
                }
                sub.put("signal", signal);
                int channel = serving.optInt("earfcn", -1);
                if (channel <= 0) {
                    channel = serving.optInt("nrarfcn", -1);
                }
                if (channel > 0) {
                    sub.put("channel_number", channel);
                }
            }
        } catch (Throwable error) {
            try {
                sub.put("error", error.getClass().getSimpleName() + ": " + error.getMessage());
            } catch (Throwable ignored) {
                // 忽略
            }
        }
        return sub;
    }

    /**
     * 用 {@link TelephonyManager#getSignalStrength()} 校准服务小区信号。
     *
     * <p>同一台机器上 CellInfo 与 telephony.registry 的口径可能不一致（vivo 实测
     * CellInfo 的 SINR 恒为 0、RSRP 也偏几个 dB），而 PC 面板读的是 registry。
     * 这里用公开 API 取 registry 同源数据覆盖，保证手机端和面板看到的数字一致。
     * 只覆盖有效值，任何异常都保留 CellInfo 原值。
     */
    private static void mergeLiveSignal(TelephonyManager tm, JSONObject serving) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.P) {
            return;
        }
        String rat = serving.optString("rat", "");
        try {
            SignalStrength strength = tm.getSignalStrength();
            if (strength == null) {
                return;
            }
            for (CellSignalStrength item : strength.getCellSignalStrengths()) {
                if ("LTE".equals(rat) && item instanceof CellSignalStrengthLte) {
                    CellSignalStrengthLte lte = (CellSignalStrengthLte) item;
                    putDbm(serving, "rsrp", lte.getRsrp(), -160, -20);
                    putDbm(serving, "rsrq", lte.getRsrq(), -30, 10);
                    putDbm(serving, "rssi", lte.getRssi(), -120, -20);
                    putDbm(serving, "sinr", lte.getRssnr(), -30, 40);
                    putInt(serving, "level", lte.getLevel());
                    putInt(serving, "ta", lte.getTimingAdvance());
                    return;
                }
                if ("NR".equals(rat)
                        && Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                        && item instanceof CellSignalStrengthNr) {
                    CellSignalStrengthNr nr = (CellSignalStrengthNr) item;
                    putDbm(serving, "rsrp", nr.getSsRsrp(), -160, -20);
                    putDbm(serving, "rsrq", nr.getSsRsrq(), -30, 10);
                    putDbm(serving, "sinr", nr.getSsSinr(), -30, 40);
                    putInt(serving, "level", nr.getLevel());
                    return;
                }
            }
        } catch (Throwable ignored) {
            // 无 READ_PHONE_STATE 的 ROM 会抛 SecurityException：保留 CellInfo 原值
        }
    }

    private static JSONObject dumpCell(CellInfo info) {
        JSONObject cell = new JSONObject();
        try {
            cell.put("registered", info.isRegistered());
            if (info instanceof CellInfoLte) {
                return dumpLte((CellInfoLte) info, cell);
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && info instanceof CellInfoNr) {
                return dumpNr((CellInfoNr) info, cell);
            }
        } catch (Throwable ignored) {
            // 单个小区解析失败不影响其它小区
        }
        return null;
    }

    private static JSONObject dumpLte(CellInfoLte info, JSONObject cell) throws Exception {
        cell.put("rat", "LTE");
        CellIdentityLte identity = info.getCellIdentity();
        if (identity != null) {
            putInt(cell, "pci", identity.getPci());
            putInt(cell, "ci", identity.getCi());
            putInt(cell, "tac", identity.getTac());
            putInt(cell, "earfcn", identity.getEarfcn());
            putBands(cell, identity);
            Integer bandwidth = callInt(identity, "getBandwidth");
            if (bandwidth != null && bandwidth > 0 && bandwidth != UNAVAILABLE) {
                cell.put("bandwidth_khz", bandwidth);
            }
            putPlmn(cell, identity);
        }
        CellSignalStrengthLte signal = info.getCellSignalStrength();
        if (signal != null) {
            putDbm(cell, "rsrp", signal.getRsrp(), -160, -20);
            putDbm(cell, "rsrq", signal.getRsrq(), -30, 10);
            putDbm(cell, "rssi", signal.getRssi(), -120, -20);
            putDbm(cell, "sinr", signal.getRssnr(), -30, 40);
            putInt(cell, "level", signal.getLevel());
            putInt(cell, "ta", signal.getTimingAdvance());
        }
        return cell;
    }

    private static JSONObject dumpNr(CellInfoNr info, JSONObject cell) throws Exception {
        cell.put("rat", "NR");
        CellIdentityNr identity = (CellIdentityNr) info.getCellIdentity();
        if (identity != null) {
            putInt(cell, "pci", identity.getPci());
            long nci = identity.getNci();
            if (nci > 0) {
                cell.put("nci", nci);
            }
            putInt(cell, "tac", identity.getTac());
            putInt(cell, "nrarfcn", identity.getNrarfcn());
            putBands(cell, identity);
            putPlmn(cell, identity);
        }
        CellSignalStrengthNr signal;
        try {
            signal = (CellSignalStrengthNr) info.getCellSignalStrength();
        } catch (Throwable ignored) {
            // 个别 ROM 返回基类，忽略信号但保留标识
            signal = null;
        }
        if (signal != null) {
            putDbm(cell, "rsrp", signal.getSsRsrp(), -160, -20);
            putDbm(cell, "rsrq", signal.getSsRsrq(), -30, 10);
            putDbm(cell, "sinr", signal.getSsSinr(), -30, 40);
            putInt(cell, "level", signal.getLevel());
        }
        return cell;
    }

    /**
     * PLMN 走反射：{@code getMccString()} 在 CellIdentity 基类上没有声明（只在 LTE/NR 子类里），
     * 而 minSdk 26 又要兼容旧方法，用反射最省事且不会 NoSuchMethodError。
     */
    private static void putPlmn(JSONObject cell, Object identity) {
        try {
            String mcc = callString(identity, "getMccString");
            String mnc = callString(identity, "getMncString");
            if (mcc != null && mnc != null) {
                cell.put("mcc", mcc);
                cell.put("mnc", mnc);
                return;
            }
            Integer mccCode = callInt(identity, "getMcc");
            Integer mncCode = callInt(identity, "getMnc");
            if (mccCode != null && ok(mccCode) && mccCode > 0) {
                cell.put("mcc", String.valueOf(mccCode));
            }
            if (mncCode != null && ok(mncCode) && mncCode >= 0) {
                cell.put("mnc", String.format(java.util.Locale.US, "%02d", mncCode));
            }
        } catch (Throwable ignored) {
            // PLMN 缺失不影响信号与标识
        }
    }

    /** getBands() 同样是子类方法（API 30+），用反射兼容低版本与未实现的 ROM。 */
    private static void putBands(JSONObject cell, Object identity) {
        int[] bands = callIntArray(identity, "getBands");
        if (bands == null || bands.length == 0) {
            return;
        }
        try {
            JSONArray array = new JSONArray();
            for (int band : bands) {
                if (band > 0 && band < 1000) {
                    array.put(band);
                }
            }
            if (array.length() > 0) {
                cell.put("bands", array);
            }
        } catch (Throwable ignored) {
            // 忽略
        }
    }

    private static void putInt(JSONObject target, String key, int value) {
        if (!ok(value)) {
            return;
        }
        try {
            target.put(key, value);
        } catch (Throwable ignored) {
            // key 固定非空，不会抛
        }
    }

    private static void putDbm(JSONObject target, String key, int value, int low, int high) {
        if (!ok(value) || value < low || value > high) {
            return;
        }
        try {
            target.put(key, value);
        } catch (Throwable ignored) {
            // 同上
        }
    }

    private static boolean ok(int value) {
        return value != UNAVAILABLE && value != UNAVAILABLE_NEG;
    }

    private static Integer callInt(Object target, String method) {
        try {
            Method callable = target.getClass().getMethod(method);
            Object value = callable.invoke(target);
            return value instanceof Integer ? (Integer) value : null;
        } catch (Throwable ignored) {
            return null;
        }
    }

    private static String callString(Object target, String method) {
        try {
            Method callable = target.getClass().getMethod(method);
            Object value = callable.invoke(target);
            return value instanceof String ? (String) value : null;
        } catch (Throwable ignored) {
            return null;
        }
    }

    private static int[] callIntArray(Object target, String method) {
        try {
            Method callable = target.getClass().getMethod(method);
            Object value = callable.invoke(target);
            return value instanceof int[] ? (int[]) value : null;
        } catch (Throwable ignored) {
            return null;
        }
    }

    /** TelephonyManager.getNetworkTypeName 是隐藏 API，这里自己映射（只需区分常用制式）。 */
    private static String networkTypeName(int type) {
        switch (type) {
            case TelephonyManager.NETWORK_TYPE_GPRS:
                return "GPRS";
            case TelephonyManager.NETWORK_TYPE_EDGE:
                return "EDGE";
            case TelephonyManager.NETWORK_TYPE_UMTS:
                return "UMTS";
            case TelephonyManager.NETWORK_TYPE_CDMA:
                return "CDMA";
            case TelephonyManager.NETWORK_TYPE_EVDO_0:
                return "EVDO_0";
            case TelephonyManager.NETWORK_TYPE_EVDO_A:
                return "EVDO_A";
            case TelephonyManager.NETWORK_TYPE_1xRTT:
                return "1XRTT";
            case TelephonyManager.NETWORK_TYPE_HSDPA:
                return "HSDPA";
            case TelephonyManager.NETWORK_TYPE_HSUPA:
                return "HSUPA";
            case TelephonyManager.NETWORK_TYPE_HSPA:
                return "HSPA";
            case TelephonyManager.NETWORK_TYPE_EVDO_B:
                return "EVDO_B";
            case TelephonyManager.NETWORK_TYPE_EHRPD:
                return "EHRPD";
            case TelephonyManager.NETWORK_TYPE_HSPAP:
                return "HSPAP";
            case TelephonyManager.NETWORK_TYPE_GSM:
                return "GSM";
            case TelephonyManager.NETWORK_TYPE_TD_SCDMA:
                return "TD_SCDMA";
            case TelephonyManager.NETWORK_TYPE_IWLAN:
                return "IWLAN";
            case TelephonyManager.NETWORK_TYPE_LTE:
                return "LTE";
            case TelephonyManager.NETWORK_TYPE_NR:
                return "NR";
            default:
                return "UNKNOWN";
        }
    }

    private static String safeNetworkType(TelephonyManager tm, boolean data) {
        try {
            return networkTypeName(data ? tm.getDataNetworkType() : tm.getVoiceNetworkType());
        } catch (Throwable ignored) {
            return "UNKNOWN";
        }
    }

    private static String safeNetworkOperator(TelephonyManager tm) {
        try {
            String operator = tm.getNetworkOperator();
            return operator == null || operator.isEmpty() ? null : operator;
        } catch (Throwable ignored) {
            return null;
        }
    }

    private static boolean isLocationEnabled(Context context) {
        try {
            LocationManager manager =
                    (LocationManager) context.getSystemService(Context.LOCATION_SERVICE);
            if (manager == null) {
                return false;
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                return manager.isLocationEnabled();
            }
            return manager.isProviderEnabled(LocationManager.GPS_PROVIDER)
                    || manager.isProviderEnabled(LocationManager.NETWORK_PROVIDER);
        } catch (Throwable ignored) {
            return false;
        }
    }

    private static void writeAtomically(File target, String text) {
        File temp = new File(target.getParentFile(), target.getName() + ".tmp");
        try (FileOutputStream stream = new FileOutputStream(temp);
             OutputStreamWriter writer = new OutputStreamWriter(stream, StandardCharsets.UTF_8)) {
            writer.write(text);
            writer.flush();
            stream.getFD().sync();
        } catch (Throwable ignored) {
            // 落盘失败时下面再尝试一次直写
        }
        if (temp.renameTo(target)) {
            return;
        }
        try (FileOutputStream stream = new FileOutputStream(target);
             OutputStreamWriter writer = new OutputStreamWriter(stream, StandardCharsets.UTF_8)) {
            writer.write(text);
            writer.flush();
        } catch (Throwable ignored) {
            // adb 侧 cat 不到文件会得到空输出，采集器按“APK 不可用”降级
        }
        //noinspection ResultOfMethodCallIgnored
        temp.delete();
    }
}
