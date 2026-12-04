package org.openstacks.padtest;

import android.app.Activity;
import android.graphics.Color;
import android.graphics.Typeface;
import android.hardware.input.InputManager;
import android.os.Bundle;
import android.util.Log;
import android.view.InputDevice;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.ArrayDeque;
import java.util.List;
import java.util.TreeMap;
import java.util.TreeSet;

/**
 * Minimal gamepad tester for OpenStacks (tools/gamepad_tester): shows every game controller
 * Android reports (name, sources, axes), the buttons held, the live axis values and the last
 * events, and logs them to logcat (tag PadTest). No permissions, no network.
 */
public class MainActivity extends Activity implements InputManager.InputDeviceListener {
    private static final String TAG = "PadTest";
    private static final int[] AXES = {
        MotionEvent.AXIS_X, MotionEvent.AXIS_Y, MotionEvent.AXIS_Z, MotionEvent.AXIS_RZ,
        MotionEvent.AXIS_LTRIGGER, MotionEvent.AXIS_RTRIGGER, MotionEvent.AXIS_BRAKE,
        MotionEvent.AXIS_GAS, MotionEvent.AXIS_HAT_X, MotionEvent.AXIS_HAT_Y};

    private TextView text;
    private final TreeSet<String> down = new TreeSet<>();
    private final TreeMap<String, Float> axes = new TreeMap<>();
    private final ArrayDeque<String> log = new ArrayDeque<>();
    private InputManager im;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        text = new TextView(this);
        text.setTypeface(Typeface.MONOSPACE);
        text.setTextSize(13);
        text.setTextColor(Color.WHITE);
        text.setBackgroundColor(Color.BLACK);
        text.setPadding(16, 16, 16, 16);
        ScrollView sv = new ScrollView(this);
        sv.addView(text);
        setContentView(sv);
        im = (InputManager) getSystemService(INPUT_SERVICE);
        im.registerInputDeviceListener(this, null);
        redraw();
    }

    @Override
    protected void onDestroy() {
        im.unregisterInputDeviceListener(this);
        super.onDestroy();
    }

    private static boolean isPad(InputDevice d) {
        int s = d.getSources();
        return (s & InputDevice.SOURCE_GAMEPAD) == InputDevice.SOURCE_GAMEPAD
            || (s & InputDevice.SOURCE_JOYSTICK) == InputDevice.SOURCE_JOYSTICK;
    }

    private void note(String s) {
        Log.i(TAG, s);
        log.addFirst(s);
        while (log.size() > 12) log.removeLast();
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        if ((e.getSource() & (InputDevice.SOURCE_GAMEPAD | InputDevice.SOURCE_DPAD)) != 0
                && e.getRepeatCount() == 0) {
            String k = KeyEvent.keyCodeToString(e.getKeyCode()).replace("KEYCODE_", "");
            boolean d = e.getAction() == KeyEvent.ACTION_DOWN;
            if (d) down.add(k); else down.remove(k);
            note("KEY " + k + (d ? " DOWN" : " UP") + " dev=" + e.getDeviceId());
            redraw();
            return true;
        }
        return super.dispatchKeyEvent(e);
    }

    @Override
    public boolean dispatchGenericMotionEvent(MotionEvent e) {
        if ((e.getSource() & InputDevice.SOURCE_JOYSTICK) == InputDevice.SOURCE_JOYSTICK
                && e.getAction() == MotionEvent.ACTION_MOVE) {
            StringBuilder sb = new StringBuilder();
            for (int a : AXES) {
                float v = e.getAxisValue(a);
                String n = MotionEvent.axisToString(a).replace("AXIS_", "");
                Float old = axes.get(n);
                if (old == null || old != v) {
                    if (old != null || v != 0f) {
                        sb.append(' ').append(n).append('=').append(String.format("%.2f", v));
                    }
                    axes.put(n, v);
                }
            }
            if (sb.length() > 0) note("MOTION" + sb + " dev=" + e.getDeviceId());
            redraw();
            return true;
        }
        return super.dispatchGenericMotionEvent(e);
    }

    private void redraw() {
        StringBuilder s = new StringBuilder("== Pad Tester (OpenStacks) ==\n\nGame controllers:\n");
        int n = 0;
        for (int id : InputDevice.getDeviceIds()) {
            InputDevice d = InputDevice.getDevice(id);
            if (d == null || !isPad(d)) continue;
            n++;
            s.append(" #").append(id).append(" \"").append(d.getName()).append("\"\n");
            s.append("    sources=0x").append(Integer.toHexString(d.getSources()))
             .append(" vendor=").append(d.getVendorId()).append(" product=")
             .append(d.getProductId()).append('\n');
            List<InputDevice.MotionRange> rs = d.getMotionRanges();
            s.append("    axes:");
            for (InputDevice.MotionRange r : rs) {
                s.append(' ').append(MotionEvent.axisToString(r.getAxis()).replace("AXIS_", ""))
                 .append('[').append(r.getMin()).append("..").append(r.getMax()).append(']');
            }
            s.append('\n');
        }
        if (n == 0) s.append(" (none)\n");
        s.append("\nHeld: ").append(down.isEmpty() ? "-" : down.toString());
        s.append("\nAxes:");
        for (String k : axes.keySet()) {
            s.append(' ').append(k).append('=').append(String.format("%.2f", axes.get(k)));
        }
        s.append("\n\nLast events:\n");
        for (String l : log) s.append(' ').append(l).append('\n');
        text.setText(s);
    }

    @Override public void onInputDeviceAdded(int id) { note("DEVICE added #" + id); redraw(); }
    @Override public void onInputDeviceRemoved(int id) { note("DEVICE removed #" + id); redraw(); }
    @Override public void onInputDeviceChanged(int id) { redraw(); }
}
