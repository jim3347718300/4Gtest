package com.g4test.cellprobe;

import android.app.Activity;
import android.os.Bundle;

/**
 * 兜底触发通道：部分 ROM 拦截后台广播时，采集器改用
 * {@code am start -W -n com.g4test.cellprobe/.CellDumpActivity}。
 *
 * <p>使用 {@code Theme.NoDisplay}（Manifest 指定），在 onCreate 里同步写完 JSON
 * 立刻 finish，因此 {@code -W} 返回时文件一定已经是最新内容。
 */
public final class CellDumpActivity extends Activity {

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        CellDumpWriter.write(getApplicationContext(), true);
        finish();
    }
}
