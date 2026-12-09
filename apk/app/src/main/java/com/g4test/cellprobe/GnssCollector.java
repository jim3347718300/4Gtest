package com.g4test.cellprobe;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.location.GnssStatus;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicReference;

/**
 * 读取最近一次定位 + GnssStatus 卫星列表，写成 cells.json 的 {@code gnss} 节点。
 *
 * <p>为什么放在 APK 里：Android 13+ 的 {@code dumpsys location} 在多数 ROM 上会把
 * 经纬度打码（本机输出 {@code M:0,0,...}），只有应用内
 * {@code LocationManager.getLastKnownLocation()} 才能拿到真值；
 * 卫星的载噪比/仰角/方位角只有 {@link GnssStatus} 才有。
 *
 * <p>任何异常都不会影响小区数据：调用方把本类的输出放在独立 try/catch 里，
 * 失败时只写 {@code {"ok": false, "error": "..."}}。
 */
final class GnssCollector {

    private static final long STATUS_WAIT_MS = 2000L;
    private static final String TAG = "GnssCollector";

    private GnssCollector() {
    }

    static JSONObject collect(Context context) {
        return collect(context, false);
    }

    /**
     * @param waitForUpdates true 时主动请求 GPS/网络定位并等待 GnssStatus（前台通道）；
     *                       false 时只读 lastKnownLocation，绝不阻塞采样（广播通道）。
     */
    static JSONObject collect(Context context, boolean waitForUpdates) {
        JSONObject root = new JSONObject();
        try {
            boolean fine = context.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION)
                    == PackageManager.PERMISSION_GRANTED;
            if (!fine) {
                root.put("ok", false);
                root.put("error", "缺少 ACCESS_FINE_LOCATION 权限");
                return root;
            }
            LocationManager manager =
                    (LocationManager) context.getSystemService(Context.LOCATION_SERVICE);
            if (manager == null) {
                root.put("ok", false);
                root.put("error", "设备没有 LocationManager");
                return root;
            }

            GnssState.Snapshot live = GnssState.snapshot();
            if (live.hasData()) {
                // 前台服务在跑：直接读它 1 Hz 写入的快照，广播通道也能拿到新鲜坐标/卫星
                return encode(live.location, live.satellites, "service");
            }

            Location location;
            GnssState.SatelliteSet satellites = GnssState.SatelliteSet.EMPTY;
            String source;
            if (waitForUpdates) {
                SatelliteSnapshot snapshot = new SatelliteSnapshot();
                Location fresh = readSatellites(manager, snapshot);
                location = freshest(fresh, lastKnown(manager));
                satellites = snapshot.set;
                source = "activity";
            } else {
                // 后台广播且服务未开启：只能读缓存值，靠 age_s 说明新鲜度
                location = lastKnown(manager);
                source = "last_known";
            }
            return encode(location, satellites, source);
        } catch (Throwable error) {
            try {
                root.put("ok", false);
                root.put("error", error.getClass().getSimpleName() + ": " + error.getMessage());
            } catch (Throwable ignored) {
                // JSONObject.put 不会在固定 key 上失败
            }
            return root;
        }
    }

    /** dump 的统一序列化：服务快照 / 前台一次 / 缓存值共用，避免三份字段口径。 */
    private static JSONObject encode(
            Location location,
            GnssState.SatelliteSet satellites,
            String source) throws Exception {
        JSONObject root = new JSONObject();
        if (location == null && (satellites == null || satellites.items.isEmpty())) {
            root.put("ok", false);
            root.put("error", "没有可用定位（请打开定位开关并到室外）");
            return root;
        }
        root.put("ok", true);
        if (source != null && !source.isEmpty()) {
            root.put("source", source);
        }
        if (location != null) {
            putLocation(root, location);
        }
        // GnssStatus 没有回调时，用 vivo 等 ROM 在 Location.extras 里附带的
        // satellites / maxCn0 / meanCn0 兜底；两者都没有就留空，不写 0。
        Bundle extras = location == null ? null : location.getExtras();
        int visible = satellites == null ? 0 : satellites.visible;
        int used = satellites == null ? 0 : satellites.used;
        double maxCn0 = satellites == null ? 0 : satellites.maxCn0;
        double meanCn0 = satellites == null ? 0 : satellites.meanCn0;
        if (visible <= 0 && extras != null) {
            visible = extras.getInt("satellites", 0);
        }
        if (maxCn0 <= 0 && extras != null) {
            maxCn0 = extras.getInt("maxCn0", 0);
        }
        if (meanCn0 <= 0 && extras != null) {
            meanCn0 = extras.getInt("meanCn0", 0);
        }
        if (visible > 0) {
            root.put("visible", visible);
        }
        if (used > 0) {
            root.put("used", used);
        }
        if (maxCn0 > 0) {
            root.put("max_cn0", round(maxCn0));
        }
        if (meanCn0 > 0) {
            root.put("mean_cn0", round(meanCn0));
        }
        if (satellites != null && !satellites.items.isEmpty()) {
            JSONArray array = new JSONArray();
            for (GnssSatellite satellite : satellites.items) {
                JSONObject item = new JSONObject();
                item.put("constellation", constellationName(satellite.constellation));
                if (satellite.svid > 0) {
                    item.put("svid", satellite.svid);
                }
                if (satellite.cn0 > 0) {
                    item.put("cn0", round(satellite.cn0));
                }
                if (satellite.elevation > -90 && satellite.elevation <= 90) {
                    item.put("elevation", round(satellite.elevation));
                }
                if (satellite.azimuth >= 0 && satellite.azimuth <= 360) {
                    item.put("azimuth", round(satellite.azimuth));
                }
                item.put("used", satellite.usedInFix);
                array.put(item);
            }
            root.put("satellites", array);
        }
        return root;
    }
    // ------------------------------------------------------------------
    private static Location lastKnown(LocationManager manager) {
        Location best = null;
        for (String provider : new String[]{
                LocationManager.GPS_PROVIDER,
                LocationManager.NETWORK_PROVIDER,
                "fused"}) {
            try {
                Location candidate = manager.getLastKnownLocation(provider);
                if (candidate == null) {
                    continue;
                }
                if (best == null || candidate.getTime() > best.getTime()) {
                    best = candidate;
                }
            } catch (Throwable ignored) {
                // 权限被回收 / provider 不存在：换下一个
            }
        }
        return best;
    }

    private static void putLocation(JSONObject root, Location location) throws Exception {
        root.put("provider",
                location.getProvider() == null ? "unknown" : location.getProvider());
        root.put("lat", round(location.getLatitude()));
        root.put("lon", round(location.getLongitude()));
        if (location.hasAltitude()) {
            root.put("alt", round(location.getAltitude()));
        }
        if (location.hasAccuracy()) {
            root.put("accuracy", round(location.getAccuracy()));
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                && location.hasVerticalAccuracy()) {
            root.put("accuracy_v", round(location.getVerticalAccuracyMeters()));
        }
        if (location.hasSpeed()) {
            root.put("speed", round(location.getSpeed()));
        }
        if (location.hasBearing()) {
            root.put("bearing", round(location.getBearing()));
        }
        String time = formatTime(location.getTime());
        if (time != null) {
            root.put("time", time);
        }
        try {
            long ageNs = SystemClock.elapsedRealtimeNanos() - location.getElapsedRealtimeNanos();
            if (ageNs >= 0) {
                root.put("age_s", round(ageNs / 1_000_000_000.0));
            }
        } catch (Throwable ignored) {
            // 个别 ROM 的 Location 没有 elapsedRealtime，忽略
        }
    }
    /**
     * 主动请求一次 GPS 更新：多数 ROM 只有存在活跃定位请求时才会回调 GnssStatus。
     * 返回等待窗口内收到的最新定位（没有则 null），卫星数据写入 snapshot。
     */
    private static Location readSatellites(LocationManager manager, SatelliteSnapshot snapshot) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.N) {
            return null;
        }
        final AtomicReference<Location> freshest = new AtomicReference<>();
        final GnssStatus.Callback callback = new GnssStatus.Callback() {
            @Override
            public void onSatelliteStatusChanged(GnssStatus status) {
                snapshot.set = GnssState.readSatellites(status);
                Log.i(TAG, "satellite status: " + status.getSatelliteCount());
            }
        };
        final LocationListener listener = new LocationListener() {
            @Override
            public void onLocationChanged(Location location) {
                if (location != null) {
                    freshest.set(location);
                }
            }

            @Override
            public void onStatusChanged(String provider, int status, Bundle extras) {
                // 旧 API 回调，无需处理
            }

            @Override
            public void onProviderEnabled(String provider) {
                // 忽略
            }

            @Override
            public void onProviderDisabled(String provider) {
                // 忽略
            }
        };
        Handler handler = new Handler(Looper.getMainLooper());
        boolean registered = false;
        boolean listening = false;
        try {
            manager.registerGnssStatusCallback(callback, handler);
            registered = true;
        } catch (Throwable ignored) {
            // 没拿到 GnssStatus 时仍尝试定位
            Log.w(TAG, "registerGnssStatusCallback failed", ignored);
        }
        try {
            manager.requestLocationUpdates(
                    LocationManager.GPS_PROVIDER, 0L, 0f, listener, Looper.getMainLooper());
            listening = true;
        } catch (Throwable ignored) {
            // 后台限制 / provider 不存在：继续用 lastKnownLocation 兜底
            Log.w(TAG, "requestLocationUpdates(GPS) failed", ignored);
        }
        try {
            // 室内通常没有 GPS 星，网络定位能给出新鲜但精度较低的位置（accuracy 里体现）
            manager.requestLocationUpdates(
                    LocationManager.NETWORK_PROVIDER, 0L, 0f, listener, Looper.getMainLooper());
            listening = true;
        } catch (Throwable ignored) {
            Log.w(TAG, "requestLocationUpdates(NETWORK) failed", ignored);
        }
        long deadline = SystemClock.elapsedRealtime() + STATUS_WAIT_MS;
        while (SystemClock.elapsedRealtime() < deadline) {
            if (!snapshot.set.items.isEmpty() && freshest.get() != null) {
                break;
            }
            try {
                Thread.sleep(100L);
            } catch (InterruptedException error) {
                Thread.currentThread().interrupt();
                break;
            }
        }
        if (listening) {
            try {
                manager.removeUpdates(listener);
            } catch (Throwable ignored) {
                // 忽略
            }
        }
        if (registered) {
            try {
                manager.unregisterGnssStatusCallback(callback);
            } catch (Throwable ignored) {
                // 忽略
            }
        }
        return freshest.get();
    }

    private static Location freshest(Location first, Location second) {
        if (first == null) {
            return second;
        }
        if (second == null) {
            return first;
        }
        return first.getTime() >= second.getTime() ? first : second;
    }

    /** GnssStatus 只在回调里有效，这里只保存拷贝后的不可变卫星列表。 */
    private static final class SatelliteSnapshot {
        volatile GnssState.SatelliteSet set = GnssState.SatelliteSet.EMPTY;
    }

    private static String constellationName(int type) {
        switch (type) {
            case GnssStatus.CONSTELLATION_GPS:
                return "gps";
            case GnssStatus.CONSTELLATION_SBAS:
                return "sbas";
            case GnssStatus.CONSTELLATION_GLONASS:
                return "glonass";
            case GnssStatus.CONSTELLATION_QZSS:
                return "qzss";
            case GnssStatus.CONSTELLATION_BEIDOU:
                return "beidou";
            case GnssStatus.CONSTELLATION_GALILEO:
                return "galileo";
            case GnssStatus.CONSTELLATION_IRNSS:
                return "irnss";
            default:
                return "unknown";
        }
    }

    private static double round(double value) {
        return Math.round(value * 1_000_000.0) / 1_000_000.0;
    }

    private static String formatTime(long millis) {
        try {
            return new SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(new Date(millis));
        } catch (Throwable ignored) {
            return null;
        }
    }
}


