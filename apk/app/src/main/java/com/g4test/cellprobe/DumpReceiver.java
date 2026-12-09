package com.g4test.cellprobe;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/**
 * 首选触发通道：{@code adb shell am broadcast -n com.g4test.cellprobe/.DumpReceiver
 * -a com.g4test.cellprobe.DUMP}。
 *
 * <p>不弹界面、不闪屏。写文件放在后台线程并通过 {@link PendingResult#finish()}
 * 把广播“撑住”，这样 adb 的 {@code am broadcast} 会等 JSON 落盘后才返回，
 * 采集端可以在同一条 shell 命令里直接 cat。
 */
public final class DumpReceiver extends BroadcastReceiver {

    static final String ACTION_DUMP = "com.g4test.cellprobe.DUMP";

    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null || !ACTION_DUMP.equals(intent.getAction())) {
            return;
        }
        final Context app = context.getApplicationContext();
        final PendingResult pending = goAsync();
        Thread worker = new Thread(() -> {
            try {
                CellDumpWriter.write(app, false);
            } finally {
                pending.finish();
            }
        }, "cellprobe-dump");
        worker.start();
    }
}
