package com.g4test.cellprobe;

import android.location.GnssStatus;
import android.location.Location;
import android.os.SystemClock;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * 前台持续定位服务与 dump / 控制页 / 悬浮窗共享的定位快照。
 *
 * <p>服务在 1 Hz 定位回调里写入，{@link GnssCollector} 在广播通道里直接读这里，
 * 不再依赖“后台广播只能拿缓存值”的 {@code getLastKnownLocation()}。
 * 所有方法都加锁；快照内部的对象在创建后不再修改，可以安全跨线程读取。
 */
final class GnssState {

    private static final int MAX_SATELLITES = 64;
    private static final Object LOCK = new Object();

    private static Location location;
    private static long locationAtElapsedMs;
    private static SatelliteSet satellites = SatelliteSet.EMPTY;
    private static long satellitesAtElapsedMs;
    private static boolean serviceRunning;

    private GnssState() {
    }

    static void setLocation(Location value) {
        if (value == null) {
            return;
        }
        Location copy = new Location(value);
        synchronized (LOCK) {
            location = copy;
            locationAtElapsedMs = SystemClock.elapsedRealtime();
        }
    }

    static void updateSatellites(GnssStatus status) {
        if (status == null) {
            return;
        }
        SatelliteSet set = readSatellites(status);
        synchronized (LOCK) {
            satellites = set;
            satellitesAtElapsedMs = SystemClock.elapsedRealtime();
        }
    }

    /** 把只在回调里有效的 GnssStatus 拷贝成普通对象。 */
    static SatelliteSet readSatellites(GnssStatus status) {
        if (status == null) {
            return SatelliteSet.EMPTY;
        }
        List<GnssSatellite> items = new ArrayList<>();
        int total;
        try {
            total = Math.min(status.getSatelliteCount(), MAX_SATELLITES);
        } catch (Throwable ignored) {
            return SatelliteSet.EMPTY;
        }
        int used = 0;
        int cn0Count = 0;
        double max = 0;
        double sum = 0;
        for (int index = 0; index < total; index++) {
            GnssSatellite satellite = new GnssSatellite();
            try {
                satellite.constellation = status.getConstellationType(index);
                satellite.svid = status.getSvid(index);
                satellite.cn0 = status.getCn0DbHz(index);
                satellite.elevation = status.getElevationDegrees(index);
                satellite.azimuth = status.getAzimuthDegrees(index);
                satellite.usedInFix = status.usedInFix(index);
            } catch (Throwable ignored) {
                // 个别 ROM 在列表变化时会抛异常，跳过一个不影响整体
                continue;
            }
            items.add(satellite);
            if (satellite.usedInFix) {
                used++;
            }
            if (satellite.cn0 > 0) {
                sum += satellite.cn0;
                cn0Count++;
                if (satellite.cn0 > max) {
                    max = satellite.cn0;
                }
            }
        }
        return new SatelliteSet(
                items,
                items.size(),
                used,
                max,
                cn0Count > 0 ? sum / cn0Count : 0);
    }

    static Snapshot snapshot() {
        synchronized (LOCK) {
            long now = SystemClock.elapsedRealtime();
            Location copy = location == null ? null : new Location(location);
            long ageMs = -1L;
            if (copy != null) {
                ageMs = now - locationAtElapsedMs;
                try {
                    long reported = (SystemClock.elapsedRealtimeNanos()
                            - copy.getElapsedRealtimeNanos()) / 1_000_000L;
                    if (reported >= 0) {
                        ageMs = reported;
                    }
                } catch (Throwable ignored) {
                    // 个别 ROM 的 Location 没有 elapsedRealtime，退回本机接收时间
                }
            }
            long satelliteAgeMs = satellitesAtElapsedMs <= 0
                    ? -1L
                    : now - satellitesAtElapsedMs;
            return new Snapshot(copy, satellites, ageMs, satelliteAgeMs);
        }
    }

    static void setServiceRunning(boolean running) {
        synchronized (LOCK) {
            serviceRunning = running;
        }
    }

    static boolean isServiceRunning() {
        synchronized (LOCK) {
            return serviceRunning;
        }
    }

    /** 服务停止时清空，避免 dump 永远读到上一次会话的旧坐标。 */
    static void clear() {
        synchronized (LOCK) {
            location = null;
            locationAtElapsedMs = 0L;
            satellites = SatelliteSet.EMPTY;
            satellitesAtElapsedMs = 0L;
            serviceRunning = false;
        }
    }

    /** 一次卫星列表的不可变快照。 */
    static final class SatelliteSet {
        static final SatelliteSet EMPTY =
                new SatelliteSet(Collections.emptyList(), 0, 0, 0, 0);

        final List<GnssSatellite> items;
        final int visible;
        final int used;
        final double maxCn0;
        final double meanCn0;

        SatelliteSet(
                List<GnssSatellite> items,
                int visible,
                int used,
                double maxCn0,
                double meanCn0) {
            this.items = Collections.unmodifiableList(new ArrayList<>(items));
            this.visible = visible;
            this.used = used;
            this.maxCn0 = maxCn0;
            this.meanCn0 = meanCn0;
        }
    }

    /** 服务写入、dump / 界面读取的定位 + 卫星快照。 */
    static final class Snapshot {
        final Location location;
        final SatelliteSet satellites;
        final long locationAgeMs;
        final long satellitesAgeMs;

        Snapshot(Location location, SatelliteSet satellites, long locationAgeMs, long satellitesAgeMs) {
            this.location = location;
            this.satellites = satellites == null ? SatelliteSet.EMPTY : satellites;
            this.locationAgeMs = locationAgeMs;
            this.satellitesAgeMs = satellitesAgeMs;
        }

        boolean hasData() {
            return location != null || !satellites.items.isEmpty();
        }
    }
}

/** GnssStatus 回调里的单颗卫星（创建后只读）。 */
final class GnssSatellite {
    int constellation;
    int svid;
    float cn0;
    float elevation;
    float azimuth;
    boolean usedInFix;
}
