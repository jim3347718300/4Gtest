package com.g4test.cellprobe;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.location.LocationManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;

/**
 * 手机端控制页（桌面图标入口）：开始/停止持续定位、查看坐标与卫星、立即写入、
 * 开关悬浮窗、跳转系统授权。
 *
 * <p>PC 端不会调用这里的任何启停逻辑：Android 12+ 禁止后台启动前台服务，
 * 必须由用户在手机上明确操作。
 */
public final class ProbeActivity extends Activity {

    private static final int REQUEST_PERMISSIONS = 100;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable refresher = new Runnable() {
        @Override
        public void run() {
            refreshUi();
            handler.postDelayed(this, 1000L);
        }
    };
    private final AtomicReference<ServingCell> servingCell = new AtomicReference<>();
    private final AtomicBoolean cellRefreshInFlight = new AtomicBoolean(false);
    private final Runnable cellRefresher = new Runnable() {
        @Override
        public void run() {
            refreshServingCell();
            handler.postDelayed(this, 2000L);
        }
    };
    private ExecutorService cellExecutor;

    private TextView stateView;
    private TextView coordinateView;
    private TextView fixView;
    private TextView satellitesView;
    private Button startButton;
    private Button stopButton;
    private Button overlayButton;

    private TextView cellFreshnessView;
    private TextView cellCarrierView;
    private TextView cellStatusView;
    private TextView cellNeighborView;
    private TextView cellPciView;
    private TextView cellEarfcnView;
    private TextView cellRsrpView;
    private TextView cellRsrqView;
    private TextView cellSinrView;
    private TextView cellLevelView;
    private TextView cellTacView;
    private TextView cellEciView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        // 现场测试时页面常亮，避免刚打开就黑屏；服务本身不依赖页面存活
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        cellExecutor = Executors.newSingleThreadExecutor(runnable -> {
            Thread thread = new Thread(runnable, "cellprobe-cell-ui");
            thread.setDaemon(true);
            return thread;
        });
        setContentView(buildUi());
        requestNeededPermissions();
    }

    @Override
    protected void onResume() {
        super.onResume();
        handler.removeCallbacks(refresher);
        handler.post(refresher);
        handler.removeCallbacks(cellRefresher);
        handler.post(cellRefresher);
    }

    @Override
    protected void onPause() {
        handler.removeCallbacks(refresher);
        handler.removeCallbacks(cellRefresher);
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacks(refresher);
        handler.removeCallbacks(cellRefresher);
        if (cellExecutor != null) {
            cellExecutor.shutdownNow();
            cellExecutor = null;
        }
        super.onDestroy();
    }

    @Override
    public void onRequestPermissionsResult(
            int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQUEST_PERMISSIONS) {
            refreshUi();
            refreshServingCell();
        }
    }

    // ------------------------------------------------------------------
    // 界面
    // ------------------------------------------------------------------
    private View buildUi() {
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(Color.parseColor("#F8FAFC"));
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(20), dp(24), dp(20), dp(28));
        scroll.addView(root);

        TextView title = text("4G探针 · 持续定位", 22, 0xFF0F172A, true);
        root.addView(title);
        TextView subtitle = text(
                "开启后可锁屏/切到其他应用，PC 端只读取数据，不会自动启停。",
                13,
                0xFF64748B,
                false);
        subtitle.setPadding(0, dp(6), 0, dp(14));
        root.addView(subtitle);

        stateView = text("", 14, 0xFF334155, false);
        stateView.setLineSpacing(dp(3), 1f);
        root.addView(stateView);

        coordinateView = text("—", 26, 0xFF0F172A, true);
        coordinateView.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
        coordinateView.setPadding(0, dp(16), 0, dp(2));
        root.addView(coordinateView);

        fixView = text("等待第一次定位回调…", 13, 0xFF475569, false);
        fixView.setPadding(0, 0, 0, dp(16));
        root.addView(fixView);

        root.addView(buildServingCellCard());

        LinearLayout primary = row();
        startButton = button("开始持续定位", true);
        stopButton = button("停止", false);
        primary.addView(startButton, weight(1f, 0, 8));
        primary.addView(stopButton, weight(0f, 0, 0));
        root.addView(primary);

        LinearLayout secondary = row();
        Button dumpButton = button("立即写入 cells.json", false);
        overlayButton = button("显示悬浮窗", false);
        secondary.addView(dumpButton, weight(1f, 0, 8));
        secondary.addView(overlayButton, weight(1f, 0, 0));
        root.addView(secondary);

        LinearLayout settings = row();
        Button locationSettings = button("系统定位设置", false);
        Button overlaySettings = button("悬浮窗授权", false);
        settings.addView(locationSettings, weight(1f, 0, 8));
        settings.addView(overlaySettings, weight(1f, 0, 0));
        root.addView(settings);

        TextView satelliteTitle = text("卫星（GnssStatus）", 14, 0xFF0F172A, true);
        satelliteTitle.setPadding(0, dp(18), 0, dp(4));
        root.addView(satelliteTitle);
        satellitesView = text("尚未收到卫星状态", 12, 0xFF334155, false);
        satellitesView.setTypeface(Typeface.MONOSPACE);
        satellitesView.setLineSpacing(dp(2), 1f);
        satellitesView.setTextIsSelectable(true);
        root.addView(satellitesView);

        TextView hint = text(
                "提示：室内通常收不到卫星，只有网络定位（精度 20~100 m）。"
                        + " GPS 首次定位常需 10~60 秒，请到室外或窗边；"
                        + "停止请点这里或通知栏「停止」。",
                12,
                0xFF64748B,
                false);
        hint.setPadding(0, dp(18), 0, 0);
        root.addView(hint);

        startButton.setOnClickListener(view -> startProbeService());
        stopButton.setOnClickListener(view -> stopProbeService());
        dumpButton.setOnClickListener(view -> dumpNow());
        overlayButton.setOnClickListener(view -> toggleOverlay());
        locationSettings.setOnClickListener(view -> {
            try {
                startActivity(new Intent(Settings.ACTION_LOCATION_SOURCE_SETTINGS));
            } catch (Throwable error) {
                toast("无法打开系统定位设置：" + error.getMessage());
            }
        });
        overlaySettings.setOnClickListener(view -> {
            try {
                startActivity(new Intent(
                        Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                        Uri.parse("package:" + getPackageName())));
            } catch (Throwable error) {
                toast("无法打开悬浮窗设置：" + error.getMessage());
            }
        });
        return scroll;
    }

    private View buildServingCellCard() {
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setPadding(dp(16), dp(14), dp(16), dp(14));
        GradientDrawable background = new GradientDrawable();
        background.setColor(Color.WHITE);
        background.setCornerRadius(dp(14));
        background.setStroke(dp(1), 0xFFE2E8F0);
        card.setBackground(background);
        LinearLayout.LayoutParams cardParams = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        cardParams.topMargin = dp(2);
        card.setLayoutParams(cardParams);

        LinearLayout header = new LinearLayout(this);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);
        header.setLayoutParams(new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));
        TextView title = text("服务小区", 15, 0xFF0F172A, true);
        header.addView(title, weight(1f, 0, 0));
        cellFreshnessView = text("读取中…", 11, 0xFF94A3B8, false);
        cellFreshnessView.setGravity(Gravity.END);
        header.addView(cellFreshnessView);
        card.addView(header);

        cellCarrierView = text("正在读取服务小区…", 20, 0xFF0F172A, true);
        cellCarrierView.setPadding(0, dp(9), 0, dp(2));
        card.addView(cellCarrierView);

        cellStatusView = text("—", 12, 0xFF475569, false);
        card.addView(cellStatusView);

        LinearLayout grid = new LinearLayout(this);
        grid.setOrientation(LinearLayout.VERTICAL);
        grid.setPadding(0, dp(6), 0, 0);
        grid.setLayoutParams(new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));
        card.addView(grid);

        LinearLayout firstRow = metricRow();
        cellPciView = metric(firstRow, "PCI", 12);
        cellEarfcnView = metric(firstRow, "EARFCN", 0);
        grid.addView(firstRow);

        LinearLayout secondRow = metricRow();
        cellRsrpView = metric(secondRow, "RSRP", 12);
        cellRsrqView = metric(secondRow, "RSRQ", 0);
        grid.addView(secondRow);

        LinearLayout thirdRow = metricRow();
        cellSinrView = metric(thirdRow, "SINR", 12);
        cellLevelView = metric(thirdRow, "信号", 0);
        grid.addView(thirdRow);

        LinearLayout fourthRow = metricRow();
        cellTacView = metric(fourthRow, "TAC", 12);
        cellEciView = metric(fourthRow, "ECI / NCI", 0);
        grid.addView(fourthRow);

        cellNeighborView = text("服务小区数据来自系统 CellInfo · 每 2 秒刷新", 11, 0xFF94A3B8, false);
        cellNeighborView.setPadding(0, dp(10), 0, 0);
        card.addView(cellNeighborView);
        return card;
    }

    private LinearLayout metricRow() {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setPadding(0, dp(7), 0, 0);
        row.setLayoutParams(new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));
        return row;
    }

    private TextView metric(LinearLayout row, String label, int endMargin) {
        LinearLayout cell = new LinearLayout(this);
        cell.setOrientation(LinearLayout.VERTICAL);
        TextView labelView = text(label, 10, 0xFF64748B, false);
        TextView valueView = text("—", 15, 0xFF0F172A, true);
        valueView.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
        valueView.setPadding(0, dp(1), 0, 0);
        cell.addView(labelView);
        cell.addView(valueView);
        row.addView(cell, weight(1f, 0, endMargin));
        return valueView;
    }

    // ------------------------------------------------------------------
    // 状态刷新
    // ------------------------------------------------------------------
    private void refreshUi() {
        boolean running = GnssState.isServiceRunning();
        boolean overlayShown = ProbeOverlay.isShown();
        boolean overlayAllowed = Settings.canDrawOverlays(this);
        boolean locationEnabled = locationEnabled();

        startButton.setEnabled(!running);
        stopButton.setEnabled(running);
        overlayButton.setText(overlayShown ? "隐藏悬浮窗" : "显示悬浮窗");

        stateView.setText(String.join(
                "\n",
                "持续定位：" + (running ? "运行中（前台服务）" : "未开启"),
                "定位权限：" + (hasPermission(Manifest.permission.ACCESS_FINE_LOCATION)
                        ? "已授权" : "未授权（请在系统设置中允许）"),
                "系统定位：" + (locationEnabled ? "已开启" : "已关闭"),
                "悬浮窗：" + (overlayAllowed ? "已授权" : "未授权")
                        + (overlayShown ? " · 已显示" : "")));

        GnssState.Snapshot snapshot = GnssState.snapshot();
        if (snapshot == null || snapshot.location == null) {
            coordinateView.setText("—");
            coordinateView.setTextColor(0xFF94A3B8);
            fixView.setText(running
                    ? "等待定位回调…（室内请到窗边/室外，或打开系统定位开关）"
                    : "点「开始持续定位」后才持续刷新；也可先「立即写入」做一次采样");
        } else {
            coordinateView.setText(String.format(
                    Locale.US,
                    "%.6f, %.6f",
                    snapshot.location.getLatitude(),
                    snapshot.location.getLongitude()));
            coordinateView.setTextColor(
                    snapshot.locationAgeMs >= 0 && snapshot.locationAgeMs <= 5000L
                            ? 0xFF15803D
                            : 0xFFB45309);
            long seconds = snapshot.locationAgeMs < 0 ? -1L : snapshot.locationAgeMs / 1000L;
            String age = seconds < 0 ? "刚刚" : Math.max(0L, seconds) + " 秒前";
            String accuracy = snapshot.location.hasAccuracy()
                    ? String.format(Locale.US, "±%.0f m", snapshot.location.getAccuracy())
                    : "精度未知";
            String cn0 = snapshot.satellites.meanCn0 > 0
                    ? String.format(Locale.US, " · 平均 CN0 %.0f dBHz", snapshot.satellites.meanCn0)
                    : "";
            fixView.setText(String.format(
                    Locale.US,
                    "%s · %s · 卫星 %d/%d · %s%s",
                    accuracy,
                    snapshot.location.getProvider() == null
                            ? "定位"
                            : snapshot.location.getProvider(),
                    snapshot.satellites.used,
                    snapshot.satellites.visible,
                    age,
                    cn0));
        }
        renderSatellites(snapshot);
        renderServingCell();
    }

    private void refreshServingCell() {
        if (!hasPermission(Manifest.permission.ACCESS_FINE_LOCATION)
                || !hasPermission(Manifest.permission.ACCESS_COARSE_LOCATION)) {
            servingCell.set(ServingCell.error("请先授予定位权限"));
            renderServingCell();
            return;
        }
        if (!locationEnabled()) {
            servingCell.set(ServingCell.error("系统定位已关闭：打开后才能读取服务小区"));
            renderServingCell();
            return;
        }
        if (!cellRefreshInFlight.compareAndSet(false, true)) {
            return;
        }
        ExecutorService executor = cellExecutor;
        if (executor == null || executor.isShutdown()) {
            cellRefreshInFlight.set(false);
            return;
        }
        Context app = getApplicationContext();
        executor.execute(() -> {
            ServingCell next;
            try {
                next = ServingCell.read(app);
            } catch (Throwable error) {
                next = ServingCell.error(
                        "读取服务小区失败：" + error.getClass().getSimpleName());
            }
            cellRefreshInFlight.set(false);
            servingCell.set(next);
            handler.post(this::renderServingCell);
        });
    }

    private void renderServingCell() {
        if (cellCarrierView == null) {
            return;
        }
        ServingCell cell = servingCell.get();
        if (cell == null) {
            cellFreshnessView.setText("读取中…");
            cellFreshnessView.setTextColor(0xFF94A3B8);
            cellCarrierView.setText("正在读取服务小区…");
            cellCarrierView.setTextColor(0xFF0F172A);
            cellStatusView.setText("首次读取约需 1 秒");
            cellStatusView.setTextColor(0xFF475569);
            clearCellMetrics();
            cellNeighborView.setText("服务小区数据来自系统 CellInfo · 每 2 秒刷新");
            return;
        }
        if (!cell.hasServing) {
            cellFreshnessView.setText("—");
            cellFreshnessView.setTextColor(0xFF94A3B8);
            cellCarrierView.setText("未读取到服务小区");
            cellCarrierView.setTextColor(0xFFB45309);
            cellStatusView.setText(cell.error);
            cellStatusView.setTextColor(0xFFB45309);
            clearCellMetrics();
            cellNeighborView.setText("需要定位权限和系统定位开关；不影响上面的 GPS 定位。");
            return;
        }

        boolean stale = cell.isStale();
        long age = cell.ageMs();
        String ageText = age < 0L
                ? "—"
                : age < 1500L ? "刚刚" : Math.max(1L, age / 1000L) + " 秒前";
        cellFreshnessView.setText(stale ? "数据过期" : ageText);
        cellFreshnessView.setTextColor(stale ? 0xFFB45309 : 0xFF15803D);

        String carrier = cell.carrier;
        if (carrier.isEmpty()) {
            carrier = cell.plmn.isEmpty() ? "未知运营商" : "PLMN " + cell.plmn;
        } else if (!cell.plmn.isEmpty()) {
            carrier += " · " + cell.plmn;
        }
        cellCarrierView.setText(carrier);
        cellCarrierView.setTextColor(0xFF0F172A);
        cellStatusView.setText(cellStatusText(cell));
        cellStatusView.setTextColor(0xFF475569);

        cellPciView.setText(intText(cell.pci));
        cellEarfcnView.setText(intText(cell.earfcn));
        cellRsrpView.setText(dbmText(cell.rsrp, "dBm"));
        cellRsrqView.setText(dbmText(cell.rsrq, "dB"));
        cellSinrView.setText(dbmText(cell.sinr, "dB"));
        cellLevelView.setText(cell.level == ServingCell.UNSET
                ? "—"
                : cell.level + "/4");
        cellTacView.setText(intText(cell.tac));
        cellEciView.setText(cell.eci < 0L ? "—" : String.valueOf(cell.eci));

        signalColor(cellRsrpView, cell.rsrp, -85, -100);
        signalColor(cellRsrqView, cell.rsrq, -10, -15);
        signalColor(cellSinrView, cell.sinr, 20, 10);
        signalColor(cellLevelView, cell.level, 4, 2);
        cellEarfcnView.setTextColor(0xFF0F172A);
        cellPciView.setTextColor(0xFF0F172A);
        cellTacView.setTextColor(0xFF0F172A);
        cellEciView.setTextColor(0xFF0F172A);

        StringBuilder neighbor = new StringBuilder();
        if (cell.neighborCount > 0) {
            neighbor.append("邻区 ").append(cell.neighborCount).append(" 个");
            if (cell.strongestPci != ServingCell.UNSET
                    && cell.strongestRsrp != ServingCell.UNSET) {
                neighbor.append(" · 最强 PCI ").append(cell.strongestPci)
                        .append(" (").append(cell.strongestRsrp).append(" dBm)");
            }
        } else {
            // 多数非 root 机型 getCellInfo() 只返回主小区，不是真的没有邻区
            neighbor.append("邻区表：系统仅返回服务小区（非 root 限制）");
        }
        if (stale) {
            neighbor.append(" · 超过 6 秒未刷新");
        }
        cellNeighborView.setText(neighbor.toString());
        cellNeighborView.setTextColor(stale ? 0xFFB45309 : 0xFF94A3B8);
    }

    private String cellStatusText(ServingCell cell) {
        List<String> parts = new ArrayList<>();
        if (!cell.rat.isEmpty()) {
            parts.add(cell.rat);
        }
        if (!cell.band.isEmpty()) {
            parts.add(cell.band);
        }
        if (cell.bandwidthKhz > 0) {
            parts.add(cell.bandwidthKhz / 1000 + " MHz");
        }
        if (!cell.regStatus.isEmpty()) {
            parts.add(cell.regStatus);
        }
        return parts.isEmpty() ? "—" : String.join(" · ", parts);
    }

    private void clearCellMetrics() {
        for (TextView view : new TextView[]{
                cellPciView, cellEarfcnView, cellRsrpView, cellRsrqView,
                cellSinrView, cellLevelView, cellTacView, cellEciView}) {
            if (view != null) {
                view.setText("—");
                view.setTextColor(0xFF94A3B8);
            }
        }
    }

    private void signalColor(TextView view, int value, int good, int fair) {
        if (value == ServingCell.UNSET) {
            view.setTextColor(0xFF94A3B8);
        } else if (value >= good) {
            view.setTextColor(0xFF15803D);
        } else if (value >= fair) {
            view.setTextColor(0xFFB45309);
        } else {
            view.setTextColor(0xFFDC2626);
        }
    }

    private String intText(int value) {
        return value == ServingCell.UNSET ? "—" : String.valueOf(value);
    }

    private String dbmText(int value, String unit) {
        return value == ServingCell.UNSET
                ? "—"
                : String.format(Locale.US, "%d %s", value, unit);
    }

    private void renderSatellites(GnssState.Snapshot snapshot) {
        if (snapshot == null || snapshot.satellites.items.isEmpty()) {
            satellitesView.setText(
                    "尚未收到卫星状态。\n"
                            + "室内通常为 0 颗；到室外后等待 10~60 秒，"
                            + "服务会自动刷新，不需要 PC 触发。");
            return;
        }
        StringBuilder builder = new StringBuilder();
        builder.append(String.format(Locale.US, "%-3s %4s %5s %6s %6s %4s\n",
                "星座", "SVID", "CN0", "仰角", "方位", "参与"));
        for (GnssSatellite satellite : snapshot.satellites.items) {
            builder.append(String.format(
                    Locale.US,
                    "%-3s %4d %5.0f %5.0f° %5.0f° %4s\n",
                    constellationShort(satellite.constellation),
                    satellite.svid,
                    satellite.cn0,
                    satellite.elevation,
                    satellite.azimuth,
                    satellite.usedInFix ? "✓" : ""));
        }
        satellitesView.setText(builder.toString().trim());
    }


    private void startProbeService() {
        if (!hasPermission(Manifest.permission.ACCESS_FINE_LOCATION)) {
            toast("请先授予定位权限");
            requestNeededPermissions();
            return;
        }
        try {
            startForegroundService(new Intent(this, ProbeService.class)
                    .setAction(ProbeService.ACTION_START));
            toast("已开始持续定位；可以锁屏或切到其他应用");
        } catch (Throwable error) {
            toast("启动持续定位失败：" + error.getMessage());
        }
        refreshUi();
    }

    private void stopProbeService() {
        ProbeOverlay.setWanted(this, false);
        try {
            stopService(new Intent(this, ProbeService.class));
        } catch (Throwable error) {
            toast("停止失败：" + error.getMessage());
        }
        refreshUi();
    }

    private void dumpNow() {
        toast("正在写入 cells.json…");
        Thread worker = new Thread(() -> {
            try {
                CellDumpWriter.write(getApplicationContext(), false);
                runOnUiThread(() -> toast("已写入 cells.json"));
            } catch (Throwable error) {
                runOnUiThread(() -> toast("写入失败：" + error.getMessage()));
            }
        }, "cellprobe-manual-dump");
        worker.start();
    }

    private void toggleOverlay() {
        if (ProbeOverlay.isShown()) {
            ProbeOverlay.setWanted(this, false);
            ProbeOverlay.hide();
            refreshUi();
            return;
        }
        if (!Settings.canDrawOverlays(this)) {
            toast("请先允许「显示在其他应用上层」");
            try {
                startActivity(new Intent(
                        Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                        Uri.parse("package:" + getPackageName())));
            } catch (Throwable ignored) {
                // 用户可手动去系统设置
            }
            return;
        }
        if (!GnssState.isServiceRunning()) {
            toast("请先开始持续定位，再显示悬浮窗");
            return;
        }
        if (ProbeOverlay.show(this)) {
            toast("悬浮窗已显示：可拖动，点「×」只隐藏不停止服务");
        } else {
            toast("悬浮窗显示失败（权限或系统限制）");
        }
        refreshUi();
    }


    // ------------------------------------------------------------------
    // 权限 / 工具
    // ------------------------------------------------------------------
    private void requestNeededPermissions() {
        List<String> missing = new ArrayList<>();
        if (!hasPermission(Manifest.permission.ACCESS_FINE_LOCATION)
                || !hasPermission(Manifest.permission.ACCESS_COARSE_LOCATION)) {
            missing.add(Manifest.permission.ACCESS_FINE_LOCATION);
            missing.add(Manifest.permission.ACCESS_COARSE_LOCATION);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
                && !hasPermission("android.permission.POST_NOTIFICATIONS")) {
            // 没有通知权限时服务仍可运行，只是通知栏看不到常驻通知
            missing.add("android.permission.POST_NOTIFICATIONS");
        }
        if (!missing.isEmpty()) {
            requestPermissions(missing.toArray(new String[0]), REQUEST_PERMISSIONS);
        }
    }

    private boolean hasPermission(String permission) {
        return checkSelfPermission(permission) == PackageManager.PERMISSION_GRANTED;
    }

    private boolean locationEnabled() {
        try {
            LocationManager manager =
                    (LocationManager) getSystemService(LOCATION_SERVICE);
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

    private static String constellationShort(int type) {
        switch (type) {
            case android.location.GnssStatus.CONSTELLATION_GPS:
                return "GPS";
            case android.location.GnssStatus.CONSTELLATION_BEIDOU:
                return "BDS";
            case android.location.GnssStatus.CONSTELLATION_GLONASS:
                return "GLO";
            case android.location.GnssStatus.CONSTELLATION_GALILEO:
                return "GAL";
            case android.location.GnssStatus.CONSTELLATION_QZSS:
                return "QZS";
            case android.location.GnssStatus.CONSTELLATION_SBAS:
                return "SBA";
            case android.location.GnssStatus.CONSTELLATION_IRNSS:
                return "IRN";
            default:
                return "?";
        }
    }

    private TextView text(String value, int sp, int color, boolean bold) {
        TextView view = new TextView(this);
        view.setText(value);
        view.setTextSize(sp);
        view.setTextColor(color);
        if (bold) {
            view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        }
        return view;
    }

    private Button button(String label, boolean primary) {
        Button button = new Button(this);
        button.setText(label);
        button.setAllCaps(false);
        button.setTextSize(14);
        if (primary) {
            button.setTextColor(Color.WHITE);
            button.setBackgroundColor(0xFF2563EB);
        }
        return button;
    }

    private LinearLayout row() {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        params.topMargin = dp(8);
        row.setLayoutParams(params);
        return row;
    }

    private LinearLayout.LayoutParams weight(float weight, int height, int endMargin) {
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                weight > 0f ? 0 : LinearLayout.LayoutParams.WRAP_CONTENT,
                height == 0 ? LinearLayout.LayoutParams.WRAP_CONTENT : height,
                weight);
        params.setMargins(0, 0, dp(endMargin), 0);
        return params;
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private void toast(String message) {
        Toast.makeText(this, message, Toast.LENGTH_SHORT).show();
    }
}

