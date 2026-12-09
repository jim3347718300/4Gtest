package com.g4test.cellprobe;

import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.drawable.GradientDrawable;
import android.provider.Settings;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.WindowManager;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.util.Locale;

/**
 * 可拖动的定位悬浮窗（仅用于显示 + 停止/写入，不负责申请权限）。
 *
 * <p>没有悬浮窗权限时 {@link #show(Context)} 返回 false，由控制页引导用户去授权。
 * 悬浮窗本身不提供前台定位豁免——真正让定位持续工作的是
 * {@link ProbeService}；它只是方便在别的应用上看到坐标。
 */
final class ProbeOverlay {

    private static final String PREFS = "cellprobe";
    private static final String KEY_WANTED = "overlay_wanted";
    private static final int COLOR_BG = 0xE60F172A;
    private static final int COLOR_TEXT = 0xFFF8FAFC;
    private static final int COLOR_MUTED = 0xFF94A3B8;
    private static final int COLOR_OK = 0xFF22C55E;
    private static final int COLOR_WARN = 0xFFF59E0B;

    private static WindowManager windowManager;
    private static WindowManager.LayoutParams params;
    private static LinearLayout root;
    private static TextView titleView;
    private static TextView coordinateView;
    private static TextView detailView;
    private static LinearLayout actionRow;
    private static boolean expanded = true;

    private ProbeOverlay() {
    }

    static boolean wanted(Context context) {
        return context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .getBoolean(KEY_WANTED, false);
    }

    static void setWanted(Context context, boolean wanted) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .edit()
                .putBoolean(KEY_WANTED, wanted)
                .apply();
    }

    static boolean isShown() {
        return root != null;
    }

    /** 已授权且加窗成功返回 true；调用方负责提示失败原因。 */
    static boolean show(Context context) {
        if (root != null) {
            return true;
        }
        if (context == null || !Settings.canDrawOverlays(context)) {
            return false;
        }
        Context app = context.getApplicationContext();
        WindowManager manager = (WindowManager) app.getSystemService(Context.WINDOW_SERVICE);
        if (manager == null) {
            return false;
        }
        LinearLayout container = new LinearLayout(app);
        container.setOrientation(LinearLayout.VERTICAL);
        container.setPadding(dp(app, 12), dp(app, 8), dp(app, 12), dp(app, 8));
        GradientDrawable background = new GradientDrawable();
        background.setColor(COLOR_BG);
        background.setCornerRadius(dp(app, 12));
        background.setStroke(dp(app, 1), 0x33475569);
        container.setBackground(background);

        LinearLayout header = new LinearLayout(app);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);
        titleView = text(app, "GPS —", 14, COLOR_TEXT, true);
        titleView.setLayoutParams(new LinearLayout.LayoutParams(
                0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
        TextView collapse = text(app, "▾", 18, COLOR_MUTED, false);
        collapse.setPadding(dp(app, 8), 0, dp(app, 8), 0);
        TextView close = text(app, "×", 22, COLOR_MUTED, false);
        close.setPadding(dp(app, 8), 0, 0, 0);
        header.addView(titleView);
        header.addView(collapse);
        header.addView(close);
        container.addView(header);

        coordinateView = text(app, "正在获取定位…", 16, COLOR_TEXT, true);
        coordinateView.setPadding(0, dp(app, 4), 0, 0);
        container.addView(coordinateView);

        detailView = text(app, "请到窗边或室外", 12, COLOR_MUTED, false);
        detailView.setPadding(0, dp(app, 2), 0, dp(app, 6));
        container.addView(detailView);

        actionRow = new LinearLayout(app);
        actionRow.setOrientation(LinearLayout.HORIZONTAL);
        TextView dump = action(app, "立即写入");
        TextView stop = action(app, "停止定位");
        actionRow.addView(dump);
        actionRow.addView(stop);
        container.addView(actionRow);

        WindowManager.LayoutParams layout = new WindowManager.LayoutParams(
                WindowManager.LayoutParams.WRAP_CONTENT,
                WindowManager.LayoutParams.WRAP_CONTENT,
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                        | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                PixelFormat.TRANSLUCENT);
        layout.gravity = Gravity.TOP | Gravity.START;
        layout.x = dp(app, 12);
        layout.y = dp(app, 120);

        container.setOnTouchListener(new DragListener(manager, layout, container));
        collapse.setOnClickListener(view -> {
            expanded = !expanded;
            applyExpanded();
        });
        close.setOnClickListener(view -> {
            setWanted(app, false);
            hide();
        });
        dump.setOnClickListener(view -> {
            Context appContext = view.getContext().getApplicationContext();
            new Thread(() -> {
                try {
                    CellDumpWriter.write(appContext, false);
                } catch (Throwable ignored) {
                    // 写盘失败时下次广播/手动写入会重试
                }
            }, "cellprobe-overlay-dump").start();
        });
        stop.setOnClickListener(view -> {
            setWanted(app, false);
            app.stopService(new Intent(app, ProbeService.class));
        });

        try {
            manager.addView(container, layout);
        } catch (Throwable ignored) {
            root = null;
            return false;
        }
        windowManager = manager;
        params = layout;
        root = container;
        setWanted(app, true);
        applyExpanded();
        update(GnssState.snapshot());
        return true;
    }

    /** 只移除视图；是否记住“下次还显示”由调用方决定。 */
    static void hide() {
        if (root == null) {
            return;
        }
        try {
            if (windowManager != null) {
                windowManager.removeView(root);
            }
        } catch (Throwable ignored) {
            // 窗口可能已被系统移除
        }
        root = null;
        windowManager = null;
        params = null;
        titleView = null;
        coordinateView = null;
        detailView = null;
        actionRow = null;
    }

    static void update(GnssState.Snapshot snapshot) {
        if (root == null || coordinateView == null) {
            return;
        }
        int visible = snapshot == null ? 0 : snapshot.satellites.visible;
        int used = snapshot == null ? 0 : snapshot.satellites.used;
        titleView.setText(visible > 0
                ? String.format(Locale.US, "GPS %d/%d", used, visible)
                : "GPS —");
        if (snapshot == null || snapshot.location == null) {
            coordinateView.setText("正在获取定位…");
            coordinateView.setTextColor(COLOR_WARN);
            detailView.setText("室内请到窗边/室外；小区数据不受影响");
            return;
        }
        coordinateView.setText(String.format(
                Locale.US,
                "%.6f, %.6f",
                snapshot.location.getLatitude(),
                snapshot.location.getLongitude()));
        boolean fresh = snapshot.locationAgeMs >= 0 && snapshot.locationAgeMs <= 5000L;
        coordinateView.setTextColor(fresh ? COLOR_OK : COLOR_WARN);
        long seconds = snapshot.locationAgeMs < 0 ? -1L : snapshot.locationAgeMs / 1000L;
        String age = seconds < 0 ? "刚刚" : Math.max(0L, seconds) + " 秒前";
        String accuracy = snapshot.location.hasAccuracy()
                ? String.format(Locale.US, "±%.0f m", snapshot.location.getAccuracy())
                : "精度未知";
        String cn0 = snapshot.satellites.meanCn0 > 0
                ? String.format(Locale.US, " · 平均 CN0 %.0f dBHz", snapshot.satellites.meanCn0)
                : "";
        detailView.setText(String.format(
                Locale.US,
                "%s · %s · %s%s",
                accuracy,
                snapshot.location.getProvider() == null ? "定位" : snapshot.location.getProvider(),
                age,
                cn0));
    }

    private static void applyExpanded() {
        if (detailView == null || actionRow == null) {
            return;
        }
        detailView.setVisibility(expanded ? View.VISIBLE : View.GONE);
        actionRow.setVisibility(expanded ? View.VISIBLE : View.GONE);
    }

    private static TextView text(Context context, String value, int sp, int color, boolean bold) {
        TextView view = new TextView(context);
        view.setText(value);
        view.setTextSize(sp);
        view.setTextColor(color);
        if (bold) {
            view.setTypeface(view.getTypeface(), android.graphics.Typeface.BOLD);
        }
        return view;
    }

    private static TextView action(Context context, String label) {
        TextView view = text(context, label, 12, COLOR_TEXT, true);
        view.setGravity(Gravity.CENTER);
        view.setPadding(dp(context, 10), dp(context, 6), dp(context, 10), dp(context, 6));
        GradientDrawable background = new GradientDrawable();
        background.setColor(0xFF1E293B);
        background.setCornerRadius(dp(context, 6));
        background.setStroke(dp(context, 1), 0x66475569);
        view.setBackground(background);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        params.setMargins(0, 0, dp(context, 8), 0);
        view.setLayoutParams(params);
        return view;
    }

    private static int dp(Context context, int value) {
        return Math.round(value * context.getResources().getDisplayMetrics().density);
    }

    private static final class DragListener implements View.OnTouchListener {
        private final WindowManager manager;
        private final WindowManager.LayoutParams layout;
        private final View target;
        private int startX;
        private int startY;
        private float downX;
        private float downY;
        private boolean moved;

        DragListener(WindowManager manager, WindowManager.LayoutParams layout, View target) {
            this.manager = manager;
            this.layout = layout;
            this.target = target;
        }

        @Override
        public boolean onTouch(View view, MotionEvent event) {
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    startX = layout.x;
                    startY = layout.y;
                    downX = event.getRawX();
                    downY = event.getRawY();
                    moved = false;
                    return true;
                case MotionEvent.ACTION_MOVE:
                    float dx = event.getRawX() - downX;
                    float dy = event.getRawY() - downY;
                    if (Math.abs(dx) > 8 || Math.abs(dy) > 8) {
                        moved = true;
                    }
                    if (moved) {
                        layout.x = startX + Math.round(dx);
                        layout.y = startY + Math.round(dy);
                        try {
                            manager.updateViewLayout(target, layout);
                        } catch (Throwable ignored) {
                            // 窗口已移除
                        }
                    }
                    return true;
                case MotionEvent.ACTION_UP:
                    if (!moved) {
                        expanded = !expanded;
                        applyExpanded();
                    }
                    return true;
                default:
                    return false;
            }
        }
    }
}
