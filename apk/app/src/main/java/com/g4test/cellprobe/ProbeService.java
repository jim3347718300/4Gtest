package com.g4test.cellprobe;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.location.GnssStatus;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.Log;

import java.util.Locale;

/**
 * 持续定位前台服务：让应用进入前台定位豁免，锁屏/切到别的应用时仍能收到
 * Location 与 GnssStatus 回调。
 *
 * <p>Android 12+ 禁止从后台启动前台服务，因此只能由用户打开
 * {@link ProbeActivity} 后点「开始持续定位」；PC 端只读取状态，不负责启停。
 * 服务每 2 秒刷新一次常驻通知/悬浮窗，并把最新结果写进 {@link GnssState}。
 */
public final class ProbeService extends Service {

    static final String ACTION_START = "com.g4test.cellprobe.action.START";
    static final String ACTION_STOP = "com.g4test.cellprobe.action.STOP";
    static final String ACTION_DUMP = "com.g4test.cellprobe.action.DUMP";

    private static final String TAG = "ProbeService";
    private static final String CHANNEL_ID = "cellprobe_location";
    private static final int NOTIFICATION_ID = 4101;
    private static final long NOTIFICATION_INTERVAL_MS = 2000L;

    private final Handler handler = new Handler(Looper.getMainLooper());

    private LocationManager locationManager;
    private LocationListener locationListener;
    private GnssStatus.Callback gnssCallback;
    private boolean listening;
    private boolean gnssRegistered;

    private final Runnable ticker = new Runnable() {
        @Override
        public void run() {
            refreshNotification(false);
            handler.postDelayed(this, NOTIFICATION_INTERVAL_MS);
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        createChannel();
        locationManager = (LocationManager) getSystemService(LOCATION_SERVICE);
        buildListeners();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? null : intent.getAction();
        if (ACTION_STOP.equals(action)) {
            // 用户明确停止：连悬浮窗偏好一起关掉，避免下次启动又自己冒出来
            ProbeOverlay.setWanted(this, false);
            stopSelf();
            return START_NOT_STICKY;
        }

        try {
            startForegroundCompat();
        } catch (Throwable error) {
            // Android 14+ 在缺少定位权限/前台服务限制时会抛 SecurityException；
            // 不要在异常里留下一个已 startService 但没进前台的半死服务。
            Log.w(TAG, "startForeground failed", error);
            GnssState.setServiceRunning(false);
            stopSelf();
            return START_NOT_STICKY;
        }
        if (!hasLocationPermission()) {
            Log.w(TAG, "location permission missing; stop service");
            GnssState.setServiceRunning(false);
            stopSelf();
            return START_NOT_STICKY;
        }
        GnssState.setServiceRunning(true);
        if (!listening) {
            startLocationUpdates();
        }
        if (ACTION_DUMP.equals(action)) {
            dumpNow();
        }
        if (ProbeOverlay.wanted(this)) {
            ProbeOverlay.show(this);
        }
        refreshNotification(true);
        handler.removeCallbacks(ticker);
        handler.postDelayed(ticker, NOTIFICATION_INTERVAL_MS);
        // 被系统杀掉后不自动重启：否则用户以为已经停止，前台服务却回来了
        return START_NOT_STICKY;
    }

    @Override
    public void onDestroy() {
        handler.removeCallbacks(ticker);
        if (listening && locationManager != null && locationListener != null) {
            try {
                locationManager.removeUpdates(locationListener);
            } catch (Throwable ignored) {
                // 权限回收 / provider 已销毁：忽略
            }
        }
        if (gnssRegistered && locationManager != null && gnssCallback != null) {
            try {
                locationManager.unregisterGnssStatusCallback(gnssCallback);
            } catch (Throwable ignored) {
                // 忽略
            }
        }
        listening = false;
        gnssRegistered = false;
        ProbeOverlay.setWanted(this, false);
        ProbeOverlay.hide();
        GnssState.clear();
        Log.i(TAG, "service stopped");
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    // ------------------------------------------------------------------
    // 前台通知
    // ------------------------------------------------------------------
    private void startForegroundCompat() {
        Notification notification = buildNotification();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION);
        } else {
            startForeground(NOTIFICATION_ID, notification);
        }
    }

    private void createChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) {
            return;
        }
        NotificationManager manager =
                (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (manager == null) {
            return;
        }
        NotificationChannel channel = new NotificationChannel(
                CHANNEL_ID,
                "持续定位",
                NotificationManager.IMPORTANCE_LOW);
        channel.setDescription("锁屏时保持 GPS / 网络定位与卫星状态更新");
        channel.setShowBadge(false);
        manager.createNotificationChannel(channel);
    }

    private Notification buildNotification() {
        GnssState.Snapshot snapshot = GnssState.snapshot();
        Intent openIntent = new Intent(this, ProbeActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent contentIntent = PendingIntent.getActivity(
                this,
                0,
                openIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        PendingIntent stopIntent = PendingIntent.getService(
                this,
                1,
                new Intent(this, ProbeService.class).setAction(ACTION_STOP),
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        PendingIntent dumpIntent = PendingIntent.getService(
                this,
                2,
                new Intent(this, ProbeService.class).setAction(ACTION_DUMP),
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        Notification.Builder builder = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);
        String text = statusText(snapshot);
        builder.setSmallIcon(android.R.drawable.ic_menu_mylocation)
                .setContentTitle("4G探针 · 持续定位")
                .setContentText(text)
                .setStyle(new Notification.BigTextStyle().bigText(text))
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setShowWhen(false)
                .setContentIntent(contentIntent)
                .addAction(android.R.drawable.ic_menu_save, "立即写入", dumpIntent)
                .addAction(
                        android.R.drawable.ic_menu_close_clear_cancel,
                        "停止",
                        stopIntent);
        return builder.build();
    }

    private String statusText(GnssState.Snapshot snapshot) {
        if (snapshot == null || !snapshot.hasData()) {
            return hasLocationPermission() ? "等待定位中…（室内请到窗边/室外）" : "缺少定位权限";
        }
        if (snapshot.location == null) {
            return String.format(
                    Locale.US,
                    "可见卫星 %d · 正在等待定位",
                    snapshot.satellites.visible);
        }
        long seconds = snapshot.locationAgeMs < 0 ? -1L : snapshot.locationAgeMs / 1000L;
        String age = seconds < 0 ? "刚刚" : Math.max(0L, seconds) + " 秒前";
        String accuracy = snapshot.location.hasAccuracy()
                ? String.format(Locale.US, "±%.0f m", snapshot.location.getAccuracy())
                : "精度未知";
        String provider = snapshot.location.getProvider() == null
                ? "定位"
                : snapshot.location.getProvider();
        return String.format(
                Locale.US,
                "%s · %s · 卫星 %d/%d · %s",
                accuracy,
                provider,
                snapshot.satellites.used,
                snapshot.satellites.visible,
                age);
    }

    private void refreshNotification(boolean force) {
        NotificationManager manager =
                (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (manager == null) {
            return;
        }
        try {
            manager.notify(NOTIFICATION_ID, buildNotification());
            ProbeOverlay.update(GnssState.snapshot());
        } catch (Throwable error) {
            if (force) {
                Log.w(TAG, "notify failed", error);
            }
        }
    }

    // ------------------------------------------------------------------
    // 定位 / 卫星
    // ------------------------------------------------------------------
    private void buildListeners() {
        locationListener = new LocationListener() {
            @Override
            public void onLocationChanged(Location location) {
                if (location != null) {
                    GnssState.setLocation(location);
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
        gnssCallback = new GnssStatus.Callback() {
            @Override
            public void onSatelliteStatusChanged(GnssStatus status) {
                GnssState.updateSatellites(status);
            }

            @Override
            public void onStarted() {
                Log.i(TAG, "gnss started");
            }

            @Override
            public void onStopped() {
                Log.i(TAG, "gnss stopped");
            }
        };
    }

    private void startLocationUpdates() {
        if (locationManager == null) {
            Log.w(TAG, "no LocationManager");
            return;
        }
        if (!hasLocationPermission()) {
            Log.w(TAG, "location permission missing");
            return;
        }
        // 先塞一个缓存值，页面/悬浮窗打开时不用空等第一次回调
        Location cached = lastKnown(locationManager);
        if (cached != null) {
            GnssState.setLocation(cached);
        }
        try {
            locationManager.requestLocationUpdates(
                    LocationManager.GPS_PROVIDER,
                    1000L,
                    0f,
                    locationListener,
                    Looper.getMainLooper());
            listening = true;
        } catch (Throwable error) {
            Log.w(TAG, "request GPS failed", error);
        }
        try {
            // 室内通常没有 GPS 星；网络定位提供新鲜但精度较低的位置，accuracy 会如实上报
            locationManager.requestLocationUpdates(
                    LocationManager.NETWORK_PROVIDER,
                    2000L,
                    0f,
                    locationListener,
                    Looper.getMainLooper());
            listening = true;
        } catch (Throwable error) {
            Log.w(TAG, "request NETWORK failed", error);
        }
        try {
            locationManager.registerGnssStatusCallback(gnssCallback, handler);
            gnssRegistered = true;
        } catch (Throwable error) {
            Log.w(TAG, "registerGnssStatusCallback failed", error);
        }
    }

    private Location lastKnown(LocationManager manager) {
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
                // provider 不存在 / 权限被回收：换下一个
            }
        }
        return best;
    }

    private boolean hasLocationPermission() {
        return checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION)
                == PackageManager.PERMISSION_GRANTED;
    }

    private void dumpNow() {
        Thread worker = new Thread(() -> {
            try {
                CellDumpWriter.write(getApplicationContext(), false);
            } catch (Throwable error) {
                Log.w(TAG, "dump failed", error);
            }
        }, "cellprobe-service-dump");
        worker.start();
    }
}

