package com.g4test.cellprobe;

import android.content.Context;
import android.os.SystemClock;

import org.json.JSONArray;
import org.json.JSONObject;

/**
 * 控制页「服务小区」卡片的数据快照。
 *
 * <p>数据与 {@code cells.json} 完全同源（{@link CellDumpWriter#readServing(Context)}），
 * 只保留现场最常看的字段，不在手机端重复做趋势/事件/完整邻区表。
 * 对象创建后不再修改，通过 {@code AtomicReference} 跨线程发布。
 */
final class ServingCell {

    static final int UNSET = Integer.MIN_VALUE;
    private static final long STALE_MS = 6000L;

    long readAtElapsedMs;
    String carrier = "";
    String plmn = "";
    String rat = "";
    String band = "";
    String regStatus = "";
    String error = "";
    boolean hasServing;

    int pci = UNSET;
    int earfcn = UNSET;
    int tac = UNSET;
    int rsrp = UNSET;
    int rsrq = UNSET;
    int sinr = UNSET;
    int level = UNSET;
    int bandwidthKhz = UNSET;
    long eci = -1L;

    int neighborCount;
    int strongestPci = UNSET;
    int strongestRsrp = UNSET;

    private ServingCell() {
    }

    static ServingCell read(Context context) {
        try {
            return fromJson(CellDumpWriter.readServing(context));
        } catch (Throwable error) {
            return error("读取服务小区失败：" + error.getClass().getSimpleName());
        }
    }

    static ServingCell error(String message) {
        ServingCell cell = new ServingCell();
        cell.readAtElapsedMs = SystemClock.elapsedRealtime();
        cell.error = message == null ? "读取服务小区失败" : message;
        return cell;
    }

    static ServingCell fromJson(JSONObject json) {
        ServingCell cell = new ServingCell();
        cell.readAtElapsedMs = SystemClock.elapsedRealtime();
        if (json == null) {
            cell.error = "系统未返回服务小区数据";
            return cell;
        }

        cell.carrier = text(json, "carrier");
        cell.plmn = cleanPlmn(text(json, "operator"));
        cell.rat = text(json, "data_rat");
        cell.regStatus = regStatus(readInt(json, "data_reg_state"));
        if (cell.regStatus.isEmpty()) {
            cell.regStatus = regStatus(readInt(json, "voice_reg_state"));
        }
        String jsonError = text(json, "error");

        JSONArray cells = json.optJSONArray("cells");
        JSONObject serving = null;
        if (cells != null) {
            for (int index = 0; index < cells.length(); index++) {
                JSONObject item = cells.optJSONObject(index);
                if (item != null && item.optBoolean("registered", false)) {
                    serving = item;
                    break;
                }
            }
        }
        if (serving == null) {
            if (!jsonError.isEmpty()) {
                cell.error = jsonError;
            } else if (cells == null || cells.length() == 0) {
                cell.error = "暂无服务小区：请确认定位权限和系统定位已开启";
            } else {
                cell.error = "未找到已注册小区：可能没有驻网";
            }
            return cell;
        }

        cell.hasServing = true;
        String servingRat = text(serving, "rat");
        if (!servingRat.isEmpty()) {
            cell.rat = servingRat;
        }
        if ("UNKNOWN".equalsIgnoreCase(cell.rat)) {
            cell.rat = "";
        }
        // 以运营商下发的 PLMN 为准：部分 ROM 的 CellIdentity 给 46000，
        // 而 registry / 面板是 46015（实测 vivo + 广电），两者不能混着显示。
        if (cell.plmn.isEmpty()) {
            cell.plmn = plmnFrom(serving, "");
        }
        cell.pci = readInt(serving, "pci");
        cell.earfcn = readInt(serving, "earfcn");
        if (cell.earfcn == UNSET) {
            cell.earfcn = readInt(serving, "nrarfcn");
        }
        cell.tac = readInt(serving, "tac");
        cell.bandwidthKhz = readInt(serving, "bandwidth_khz");
        if (cell.bandwidthKhz == UNSET) {
            cell.bandwidthKhz = firstInt(json.optJSONArray("bandwidths_khz"));
        }
        cell.band = bandFrom(serving, cell.rat);
        cell.eci = readLong(serving, "ci");
        if (cell.eci < 0L) {
            cell.eci = readLong(serving, "nci");
        }

        JSONObject signal = json.optJSONObject("signal");
        cell.rsrp = firstInt(serving, signal, "rsrp");
        cell.rsrq = firstInt(serving, signal, "rsrq");
        cell.sinr = firstInt(serving, signal, "sinr");
        cell.level = firstInt(serving, signal, "level");

        if (cells != null) {
            cell.neighborCount = Math.max(0, cells.length() - 1);
            for (int index = 0; index < cells.length(); index++) {
                JSONObject item = cells.optJSONObject(index);
                if (item == null || item == serving) {
                    continue;
                }
                int neighborRsrp = readInt(item, "rsrp");
                if (neighborRsrp == UNSET) {
                    continue;
                }
                if (cell.strongestRsrp == UNSET || neighborRsrp > cell.strongestRsrp) {
                    cell.strongestRsrp = neighborRsrp;
                    cell.strongestPci = readInt(item, "pci");
                }
            }
        }
        cell.error = "";
        return cell;
    }

    long ageMs() {
        if (readAtElapsedMs <= 0L) {
            return -1L;
        }
        return Math.max(0L, SystemClock.elapsedRealtime() - readAtElapsedMs);
    }

    boolean isStale() {
        long age = ageMs();
        return age > STALE_MS;
    }

    private static String plmnFrom(JSONObject serving, String fallback) {
        String mcc = text(serving, "mcc");
        String mnc = text(serving, "mnc");
        if (!mcc.isEmpty() && !mnc.isEmpty()) {
            return mcc + mnc;
        }
        return fallback;
    }

    private static String cleanPlmn(String value) {
        if (value == null) {
            return "";
        }
        int comma = value.indexOf(',');
        return comma >= 0 ? value.substring(0, comma).trim() : value.trim();
    }

    private static String regStatus(int state) {
        switch (state) {
            case 0:
                return "已驻网";
            case 1:
                return "无服务";
            case 2:
                return "仅紧急呼叫";
            case 3:
                return "已关机";
            default:
                return "";
        }
    }

    private static String bandFrom(JSONObject serving, String rat) {
        JSONArray bands = serving.optJSONArray("bands");
        if (bands == null || bands.length() == 0) {
            return "";
        }
        int number = bands.optInt(0, 0);
        if (number <= 0) {
            return "";
        }
        return ("NR".equalsIgnoreCase(rat) ? "n" : "B") + number;
    }

    private static String text(JSONObject json, String key) {
        if (json == null || !json.has(key) || json.isNull(key)) {
            return "";
        }
        String value = json.optString(key, "");
        return value == null ? "" : value.trim();
    }

    private static int readInt(JSONObject json, String key) {
        if (json == null || !json.has(key) || json.isNull(key)) {
            return UNSET;
        }
        return json.optInt(key, UNSET);
    }

    private static long readLong(JSONObject json, String key) {
        if (json == null || !json.has(key) || json.isNull(key)) {
            return -1L;
        }
        return json.optLong(key, -1L);
    }

    private static int firstInt(JSONObject serving, JSONObject signal, String key) {
        int value = readInt(serving, key);
        return value == UNSET ? readInt(signal, key) : value;
    }

    private static int firstInt(JSONArray values) {
        if (values == null || values.length() == 0) {
            return UNSET;
        }
        int value = values.optInt(0, UNSET);
        return value > 0 ? value : UNSET;
    }
}
