package com.g4test.cellprobe;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.Typeface;
import android.hardware.Camera;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.Gravity;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.security.MessageDigest;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Locale;

/**
 * 点位四周照片采集：相机预览 + 指南针，按「东 → 南 → 西 → 北」四个象限各拍一张。
 *
 * <p>象限范围（0° 为磁北，顺时针）：
 * 东 45°~135°、南 135°~225°、西 225°~315°、北 315°~45°（跨 0°）。
 *
 * <p>PC 端用 {@code am start -W -n com.g4test.cellprobe/.PointPhotoActivity
 * --ei point_id N --es point_name 名称} 拉起本页；操作员按提示转动手机，
 * 朝向进入目标象限并稳定 0.6 秒后自动拍照，也可以点「手动拍照」强制拍。
 * 每拍完一张就把进度写入 {@code files/photos.json}，PC 端轮询取进度；
 * 四张齐了写 {@code ok=true} 并由 PC 端 adb pull + 重新计算 SHA-256 入库。
 *
 * <p>所有失败（没相机权限 / 相机打不开 / 操作员取消）都会写
 * {@code ok=false, error=中文原因, finished=时间}，绝不静默退出。
 *
 * <p>English contract: {@code photos.json} is the only IPC surface with the PC.
 * Keep the keys stable ({@code ok/version/done/total/photos/...}); the PC
 * polls it, pulls files, then re-computes SHA-256 before database insert.
 */
public final class PointPhotoActivity extends Activity implements SurfaceHolder.Callback {

    private static final String TAG = "PointPhoto";
    private static final int REQUEST_CAMERA = 201;

    static final String EXTRA_POINT_ID = "point_id";
    static final String EXTRA_POINT_NAME = "point_name";
    private static final String RESULT_NAME = "photos.json";

    // Order is the capture order. Ranges use 0° = magnetic north, clockwise;
    // north wraps across 0°. Must match collector/photo_capture.py.
    private static final String[] DIRECTIONS = {"east", "south", "west", "north"};
    private static final String[] LABELS = {"东", "南", "西", "北"};
    private static final int[][] RANGES = {{45, 135}, {135, 225}, {225, 315}, {315, 45}};
    private static final long STABLE_MS = 600L;
    private static final long TICK_MS = 150L;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private final List<PhotoRecord> records = new ArrayList<>();
    private final SensorEventListener sensorListener = new SensorEventListener() {
        @Override
        public void onSensorChanged(SensorEvent event) {
            if (event.sensor.getType() == Sensor.TYPE_ROTATION_VECTOR) {
                float[] rotation = new float[9];
                SensorManager.getRotationMatrixFromVector(rotation, event.values);
                float[] orientation = new float[3];
                SensorManager.getOrientation(rotation, orientation);
                float degrees = (float) ((Math.toDegrees(orientation[0]) + 360.0) % 360.0);
                updateAzimuth(degrees);
            } else if (event.sensor.getType() == Sensor.TYPE_ORIENTATION) {
                updateAzimuth((event.values[0] + 360f) % 360f);
            }
        }

        @Override
        public void onAccuracyChanged(Sensor sensor, int accuracy) {
            // 精度变化不影响象限判断，忽略
        }
    };
    private final Runnable ticker = new Runnable() {
        @Override
        public void run() {
            evaluateAutoCapture();
            handler.postDelayed(this, TICK_MS);
        }
    };

    private int pointId = 0;
    private String pointName = "";
    private String startedText = "";
    private File appDir;
    private File photoDir;
    private File resultFile;

    private LinearLayout root;
    private SurfaceView preview;
    private TextView headingView;
    private TextView directionView;
    private TextView targetView;
    private TextView progressView;
    private Button manualButton;
    private Button cancelButton;

    private Camera camera;
    private int cameraIndex;
    private boolean surfaceReady;
    private boolean active;
    private boolean finished;
    private boolean capturing;
    private boolean compassAvailable;
    private float azimuth = -1f;
    private long inRangeSince;
    private int target;
    // ------------------------------------------------------------------
    // 生命周期
    // ------------------------------------------------------------------
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        pointId = getIntent().getIntExtra(EXTRA_POINT_ID, 0);
        String extraName = getIntent().getStringExtra(EXTRA_POINT_NAME);
        pointName = extraName == null ? "" : extraName.trim();
        startedText = nowText();
        appDir = getExternalFilesDir(null);
        if (appDir == null) {
            appDir = getFilesDir();
        }
        photoDir = new File(appDir, "photos" + File.separator + pointId);
        resultFile = new File(appDir, RESULT_NAME);
        cleanPhotoDir();
        setContentView(buildUi());
        writeResult(false, "");
        if (!hasCameraPermission()) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, REQUEST_CAMERA);
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        active = true;
        openCameraIfReady();
        registerSensors();
        handler.removeCallbacks(ticker);
        handler.post(ticker);
        updateUi();
    }

    @Override
    protected void onPause() {
        active = false;
        handler.removeCallbacks(ticker);
        releaseCamera();
        unregisterSensors();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacks(ticker);
        releaseCamera();
        unregisterSensors();
        if (!finished) {
            // 被系统回收也要留下可读的失败原因，避免 PC 端一直等到超时
            writeResult(false, "拍照界面已被关闭（未完成四向拍摄）");
        }
        super.onDestroy();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode != REQUEST_CAMERA) {
            return;
        }
        boolean granted = grantResults.length > 0
                && grantResults[0] == PackageManager.PERMISSION_GRANTED;
        if (granted) {
            openCameraIfReady();
        } else {
            finishWith(false, "缺少相机权限（android.permission.CAMERA），请在手机上允许后重试");
        }
    }

    @Override
    public void onBackPressed() {
        finishWith(false, "操作员取消拍照");
    }

    private boolean hasCameraPermission() {
        return checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED;
    }

    private void cleanPhotoDir() {
        try {
            if (photoDir.exists()) {
                File[] children = photoDir.listFiles();
                if (children != null) {
                    for (File child : children) {
                        //noinspection ResultOfMethodCallIgnored
                        child.delete();
                    }
                }
            }
            //noinspection ResultOfMethodCallIgnored
            photoDir.mkdirs();
        } catch (Throwable error) {
            Log.w(TAG, "clean photo dir failed", error);
        }
    }

    // ------------------------------------------------------------------
    // 界面
    // ------------------------------------------------------------------
    private View buildUi() {
        root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.WHITE);
        root.setPadding(dp(16), dp(18), dp(16), dp(14));

        TextView title = new TextView(this);
        title.setText("点位四周照片采集");
        title.setTextSize(20);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        title.setTextColor(Color.rgb(17, 24, 39));
        root.addView(title);

        TextView subtitle = new TextView(this);
        subtitle.setText("点位 #" + pointId + (pointName.isEmpty() ? "" : "  " + pointName)
                + "\n按提示转动手机：对准目标方向后自动拍照（也可点「手动拍照」）");
        subtitle.setTextSize(13);
        subtitle.setTextColor(Color.rgb(75, 85, 99));
        subtitle.setPadding(0, dp(4), 0, dp(8));
        root.addView(subtitle);

        LinearLayout compassRow = new LinearLayout(this);
        compassRow.setOrientation(LinearLayout.HORIZONTAL);
        compassRow.setGravity(Gravity.CENTER_VERTICAL);

        headingView = new TextView(this);
        headingView.setText("--°");
        headingView.setTextSize(34);
        headingView.setTypeface(Typeface.DEFAULT_BOLD);
        headingView.setTextColor(Color.rgb(15, 118, 110));
        compassRow.addView(headingView);

        directionView = new TextView(this);
        directionView.setText("  朝向未知");
        directionView.setTextSize(17);
        directionView.setTextColor(Color.rgb(55, 65, 81));
        compassRow.addView(directionView);
        root.addView(compassRow);

        targetView = new TextView(this);
        targetView.setTextSize(16);
        targetView.setTypeface(Typeface.DEFAULT_BOLD);
        targetView.setTextColor(Color.rgb(180, 83, 9));
        targetView.setPadding(0, dp(6), 0, 0);
        root.addView(targetView);

        progressView = new TextView(this);
        progressView.setTextSize(14);
        progressView.setTextColor(Color.rgb(31, 41, 55));
        progressView.setPadding(0, dp(4), 0, dp(10));
        progressView.setLineSpacing(0f, 1.2f);
        root.addView(progressView);

        FrameLayout previewBox = new FrameLayout(this);
        previewBox.setBackgroundColor(Color.rgb(17, 24, 39));
        LinearLayout.LayoutParams boxParams =
                new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f);
        boxParams.topMargin = dp(6);
        root.addView(previewBox, boxParams);

        preview = new SurfaceView(this);
        preview.getHolder().addCallback(this);
        previewBox.addView(preview, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));

        TextView hint = new TextView(this);
        hint.setText("提示：室内指南针易受钢构/设备干扰，请远离金属与强磁；手机需保持解锁。");
        hint.setTextSize(12);
        hint.setTextColor(Color.rgb(107, 114, 128));
        hint.setPadding(0, dp(8), 0, dp(8));
        root.addView(hint);

        LinearLayout buttons = new LinearLayout(this);
        buttons.setOrientation(LinearLayout.HORIZONTAL);
        manualButton = buildButton("手动拍照");
        manualButton.setOnClickListener(view -> takePhoto(false));
        buttons.addView(manualButton, new LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
        cancelButton = buildButton("取消");
        cancelButton.setOnClickListener(view -> finishWith(false, "操作员取消拍照"));
        LinearLayout.LayoutParams cancelParams = new LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        cancelParams.leftMargin = dp(10);
        buttons.addView(cancelButton, cancelParams);
        root.addView(buttons);

        updateUi();
        return root;
    }

    private Button buildButton(String text) {
        Button button = new Button(this);
        button.setText(text);
        button.setAllCaps(false);
        button.setTextSize(16);
        return button;
    }

    private int dp(int value) {
        return Math.round(getResources().getDisplayMetrics().density * value);
    }

    private void updateUi() {
        if (headingView == null) {
            return;
        }
        if (azimuth < 0) {
            headingView.setText("--°");
            directionView.setText("  朝向未知（无指南针数据）");
        } else {
            headingView.setText(String.format(Locale.US, "%d°", Math.round(azimuth) % 360));
            directionView.setText("  朝向" + directionLabel(azimuth));
        }
        if (target >= DIRECTIONS.length) {
            targetView.setText("四向拍摄已完成，正在回传…");
        } else {
            int[] range = RANGES[target];
            String rangeText = range[0] < range[1]
                    ? range[0] + "°~" + range[1] + "°"
                    : range[0] + "°~" + range[1] + "°（跨正北）";
            targetView.setText("请朝向「" + LABELS[target] + "」" + rangeText
                    + "，稳定 0.6 秒自动拍照");
        }
        StringBuilder builder = new StringBuilder("进度 ").append(records.size())
                .append("/").append(DIRECTIONS.length).append("：");
        for (int index = 0; index < DIRECTIONS.length; index++) {
            if (index > 0) {
                builder.append("  ");
            }
            builder.append(LABELS[index]).append(index < records.size() ? " ✓" : " …");
        }
        if (!compassAvailable) {
            builder.append("\n未检测到方向传感器：请点「手动拍照」，每张记录实际朝向为空。");
        }
        progressView.setText(builder.toString());
    }

    // ------------------------------------------------------------------
    // 相机
    // ------------------------------------------------------------------
    @Override
    public void surfaceCreated(SurfaceHolder holder) {
        surfaceReady = true;
        openCameraIfReady();
    }

    @Override
    public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
        if (camera != null) {
            try {
                camera.setPreviewDisplay(holder);
                camera.startPreview();
            } catch (Throwable error) {
                Log.w(TAG, "restart preview failed", error);
            }
        }
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        surfaceReady = false;
        releaseCamera();
    }

    private void openCameraIfReady() {
        if (!active || !surfaceReady || camera != null || finished || !hasCameraPermission()) {
            return;
        }
        try {
            Camera.CameraInfo info = new Camera.CameraInfo();
            int count = Camera.getNumberOfCameras();
            int chosen = -1;
            for (int index = 0; index < count; index++) {
                Camera.getCameraInfo(index, info);
                if (info.facing == Camera.CameraInfo.CAMERA_FACING_BACK) {
                    chosen = index;
                    break;
                }
            }
            cameraIndex = chosen >= 0 ? chosen : 0;
            camera = chosen >= 0 ? Camera.open(chosen) : Camera.open();
            try {
                Camera.Parameters parameters = camera.getParameters();
                parameters.setJpegQuality(88);
                Camera.Size pictureSize = bestSize(parameters.getSupportedPictureSizes(), 1600);
                Camera.Size previewSize = bestSize(parameters.getSupportedPreviewSizes(), 1280);
                parameters.setPictureSize(pictureSize.width, pictureSize.height);
                parameters.setPreviewSize(previewSize.width, previewSize.height);
                List<String> focusModes = parameters.getSupportedFocusModes();
                if (focusModes != null) {
                    for (String mode : focusModes) {
                        if (Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE.equals(mode)) {
                            parameters.setFocusMode(mode);
                            break;
                        }
                    }
                }
                List<String> whiteBalances = parameters.getSupportedWhiteBalance();
                if (whiteBalances != null) {
                    for (String mode : whiteBalances) {
                        if (Camera.Parameters.WHITE_BALANCE_AUTO.equals(mode)) {
                            parameters.setWhiteBalance(mode);
                            break;
                        }
                    }
                }
                camera.setParameters(parameters);
            } catch (Throwable ignored) {
                // 个别 ROM 不接受某些尺寸/对焦组合：退回默认参数，保证还能拍
                Camera.Parameters fallback = camera.getParameters();
                fallback.setJpegQuality(85);
                camera.setParameters(fallback);
            }
            camera.setDisplayOrientation(previewOrientation());
            camera.setPreviewDisplay(preview.getHolder());
            camera.startPreview();
            camera.autoFocus(null);
        } catch (Throwable error) {
            Log.e(TAG, "open camera failed", error);
            releaseCamera();
            finishWith(false, "相机打开失败：" + error.getClass().getSimpleName()
                    + "（可能被其他应用占用或 ROM 限制后台相机）");
        }
    }

    private int previewOrientation() {
        try {
            Camera.CameraInfo info = new Camera.CameraInfo();
            Camera.getCameraInfo(cameraIndex, info);
            int rotation = getWindowManager().getDefaultDisplay().getRotation();
            int degrees;
            switch (rotation) {
                case Surface.ROTATION_90:
                    degrees = 90;
                    break;
                case Surface.ROTATION_180:
                    degrees = 180;
                    break;
                case Surface.ROTATION_270:
                    degrees = 270;
                    break;
                default:
                    degrees = 0;
                    break;
            }
            int result;
            if (info.facing == Camera.CameraInfo.CAMERA_FACING_FRONT) {
                result = (info.orientation + degrees) % 360;
                result = (360 - result) % 360;
            } else {
                result = (info.orientation - degrees + 360) % 360;
            }
            return result;
        } catch (Throwable ignored) {
            return 90;
        }
    }

    private static Camera.Size bestSize(List<Camera.Size> sizes, int targetWidth) {
        if (sizes == null || sizes.isEmpty()) {
            throw new IllegalStateException("相机没有可用尺寸");
        }
        Camera.Size best = sizes.get(0);
        int bestCost = Integer.MAX_VALUE;
        for (Camera.Size size : sizes) {
            int longSide = Math.max(size.width, size.height);
            int cost = Math.abs(longSide - targetWidth);
            if (cost < bestCost) {
                bestCost = cost;
                best = size;
            }
        }
        return best;
    }

    private void releaseCamera() {
        if (camera == null) {
            return;
        }
        try {
            camera.stopPreview();
        } catch (Throwable ignored) {
            // 已经停止时忽略
        }
        try {
            camera.release();
        } catch (Throwable ignored) {
            // 已经释放时忽略
        }
        camera = null;
    }

    // ------------------------------------------------------------------
    // 指南针
    // ------------------------------------------------------------------
    private void registerSensors() {
        SensorManager manager = (SensorManager) getSystemService(SENSOR_SERVICE);
        if (manager == null) {
            return;
        }
        Sensor rotation = manager.getDefaultSensor(Sensor.TYPE_ROTATION_VECTOR);
        if (rotation != null) {
            manager.registerListener(sensorListener, rotation, SensorManager.SENSOR_DELAY_GAME);
            return;
        }
        @SuppressWarnings("deprecation")
        Sensor orientation = manager.getDefaultSensor(Sensor.TYPE_ORIENTATION);
        if (orientation != null) {
            manager.registerListener(sensorListener, orientation, SensorManager.SENSOR_DELAY_GAME);
        }
    }

    private void unregisterSensors() {
        SensorManager manager = (SensorManager) getSystemService(SENSOR_SERVICE);
        if (manager != null) {
            manager.unregisterListener(sensorListener);
        }
    }

    private void updateAzimuth(float degrees) {
        if (degrees < 0 || degrees >= 360) {
            degrees = (degrees + 360f) % 360f;
        }
        azimuth = degrees;
        compassAvailable = true;
        // 界面由 150ms 的 ticker 统一刷新，避免 50Hz 传感器事件频繁重绘
    }

    private void evaluateAutoCapture() {
        if (finished || capturing || target >= DIRECTIONS.length) {
            return;
        }
        updateUi();
        if (azimuth < 0 || camera == null) {
            return;
        }
        if (!inQuadrant(target, azimuth)) {
            inRangeSince = 0L;
            return;
        }
        long now = System.currentTimeMillis();
        if (inRangeSince == 0L) {
            inRangeSince = now;
            return;
        }
        if (now - inRangeSince >= STABLE_MS) {
            inRangeSince = 0L;
            takePhoto(true);
        }
    }

    private static boolean inQuadrant(int index, float degrees) {
        int start = RANGES[index][0];
        int end = RANGES[index][1];
        if (start < end) {
            return degrees >= start && degrees < end;
        }
        // English: north range crosses 0°, so it is a union of two intervals.
        return degrees >= start || degrees < end;
    }

    private static String directionLabel(float degrees) {
        String[] names = {"北", "东北", "东", "东南", "南", "西南", "西", "西北"};
        int index = Math.round(((degrees % 360f) + 360f) % 360f / 45f) % 8;
        return names[index];
    }

    private void toast(String text) {
        Toast.makeText(this, text, Toast.LENGTH_SHORT).show();
    }

    // ------------------------------------------------------------------
    // 拍照
    // ------------------------------------------------------------------
    private void takePhoto(boolean automatic) {
        if (finished) {
            return;
        }
        if (camera == null) {
            toast("相机未就绪，请稍候或检查相机权限");
            return;
        }
        if (capturing) {
            return;
        }
        if (target >= DIRECTIONS.length) {
            toast("四张照片已拍完");
            return;
        }
        final float heading = azimuth;
        final int index = target;
        capturing = true;
        try {
            camera.takePicture(null, null, (data, pictureCamera) -> {
                PhotoRecord record = null;
                String failure = "";
                try {
                    record = savePhoto(index, heading, automatic, data);
                } catch (Throwable error) {
                    Log.e(TAG, "save photo failed", error);
                    failure = "保存照片失败：" + error;
                }
                final PhotoRecord saved = record;
                final String errorText = failure;
                handler.post(() -> {
                    capturing = false;
                    if (saved == null) {
                        toast(errorText.isEmpty() ? "拍照失败，请重试" : errorText);
                        return;
                    }
                    records.add(saved);
                    target = index + 1;
                    inRangeSince = 0L;
                    writeResult(false, "");
                    updateUi();
                    try {
                        if (pictureCamera != null) {
                            pictureCamera.startPreview();
                        }
                    } catch (Throwable ignored) {
                        // 预览恢复失败不影响已保存的照片
                    }
                    if (target >= DIRECTIONS.length) {
                        toast("四向照片采集完成");
                        writeResult(true, "");
                        handler.postDelayed(() -> finishWith(true, ""), 700L);
                    } else {
                        toast("已拍 " + LABELS[index] + "，请转向「" + LABELS[target] + "」");
                    }
                });
            });
        } catch (Throwable error) {
            capturing = false;
            toast("调用相机失败：" + error);
        }
    }

    private PhotoRecord savePhoto(int index, float heading, boolean automatic, byte[] data)
            throws Exception {
        String direction = DIRECTIONS[index];
        String fileName = String.format(Locale.US, "%d_%s.jpg", index + 1, direction);
        File file = new File(photoDir, fileName);
        FileOutputStream output = new FileOutputStream(file);
        try {
            output.write(data);
            output.flush();
            output.getFD().sync();
        } finally {
            output.close();
        }
        PhotoRecord record = new PhotoRecord();
        record.seq = index + 1;
        record.direction = direction;
        record.label = LABELS[index];
        record.heading = heading;
        record.inRange = heading >= 0 && inQuadrant(index, heading);
        record.file = file.getAbsolutePath();
        record.relative = relativePath(file);
        record.bytes = file.length();
        record.sha256 = sha256(data);
        record.time = nowText();
        record.auto = automatic;
        try {
            BitmapFactory.Options options = new BitmapFactory.Options();
            options.inJustDecodeBounds = true;
            BitmapFactory.decodeByteArray(data, 0, data.length, options);
            record.width = options.outWidth;
            record.height = options.outHeight;
        } catch (Throwable ignored) {
            record.width = 0;
            record.height = 0;
        }
        return record;
    }

    private void finishWith(boolean ok, String failure) {
        if (!ok && (finished || target >= DIRECTIONS.length)) {
            // 四张已拍完时，晚到的 BACK / 取消不应把成功结果覆盖成失败
            return;
        }
        finished = true;
        writeResult(ok, failure);
        releaseCamera();
        unregisterSensors();
        finish();
    }

    private String relativePath(File file) {
        try {
            String base = appDir.getAbsolutePath();
            String full = file.getAbsolutePath();
            if (full.startsWith(base)) {
                String tail = full.substring(base.length());
                if (tail.startsWith(File.separator)) {
                    tail = tail.substring(1);
                }
                return tail.replace(File.separatorChar, '/');
            }
        } catch (Throwable ignored) {
            // 回落到文件名
        }
        return file.getName();
    }

    // ------------------------------------------------------------------
    // 结果 JSON
    // ------------------------------------------------------------------
    private synchronized void writeResult(boolean ok, String failure) {
        if (resultFile == null) {
            return;
        }
        File tmp = new File(resultFile.getParentFile(), RESULT_NAME + ".tmp");
        try {
            JSONObject root = new JSONObject();
            root.put("ok", ok);
            root.put("version", 1);
            root.put("point_id", pointId);
            root.put("point_name", pointName);
            root.put("compass_available", compassAvailable);
            root.put("total", DIRECTIONS.length);
            root.put("done", records.size());
            root.put("started", startedText);
            root.put("updated", nowText());
            boolean ended = ok || (failure != null && !failure.isEmpty());
            if (ended) {
                root.put("finished", nowText());
            }
            if (failure != null && !failure.isEmpty()) {
                root.put("error", failure);
            }
            JSONArray array = new JSONArray();
            for (PhotoRecord record : records) {
                array.put(record.toJson());
            }
            root.put("photos", array);
            FileOutputStream output = new FileOutputStream(tmp);
            try {
                output.write(root.toString().getBytes("UTF-8"));
                output.flush();
                output.getFD().sync();
            } finally {
                output.close();
            }
            if (!tmp.renameTo(resultFile)) {
                // 个别 ROM 不允许覆盖 rename，先删再改名
                //noinspection ResultOfMethodCallIgnored
                resultFile.delete();
                if (!tmp.renameTo(resultFile)) {
                    throw new IllegalStateException("无法写入 " + resultFile.getAbsolutePath());
                }
            }
        } catch (Throwable error) {
            Log.e(TAG, "write photos.json failed", error);
        } finally {
            //noinspection ResultOfMethodCallIgnored
            tmp.delete();
        }
    }

    private static String sha256(byte[] data) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            byte[] bytes = digest.digest(data);
            StringBuilder builder = new StringBuilder(bytes.length * 2);
            for (byte value : bytes) {
                builder.append(String.format(Locale.US, "%02x", value));
            }
            return builder.toString();
        } catch (Throwable error) {
            Log.w(TAG, "sha256 failed", error);
            return "";
        }
    }

    private static String nowText() {
        return new SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)
                .format(new Date(System.currentTimeMillis()));
    }

    /** 单张照片的入库元数据（照片本体留在 files/photos/<point_id>/ 下）。 */
    private static final class PhotoRecord {
        int seq;
        String direction;
        String label;
        float heading;
        boolean inRange;
        String file;
        String relative;
        long bytes;
        String sha256;
        String time;
        boolean auto;
        int width;
        int height;

        JSONObject toJson() throws Exception {
            JSONObject item = new JSONObject();
            item.put("seq", seq);
            item.put("direction", direction);
            item.put("label", label);
            if (heading >= 0) {
                item.put("heading", Math.round(heading * 10.0) / 10.0);
            }
            item.put("in_range", inRange);
            item.put("file", file);
            item.put("relative", relative);
            item.put("bytes", bytes);
            if (sha256 != null && !sha256.isEmpty()) {
                item.put("sha256", sha256);
            }
            item.put("time", time);
            item.put("auto", auto);
            if (width > 0 && height > 0) {
                item.put("width", width);
                item.put("height", height);
            }
            return item;
        }
    }
}

