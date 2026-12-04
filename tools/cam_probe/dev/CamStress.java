package dev;

import android.graphics.SurfaceTexture;
import android.hardware.Camera;
import android.opengl.EGL14;
import android.opengl.EGLConfig;
import android.opengl.EGLContext;
import android.opengl.EGLDisplay;
import android.opengl.EGLSurface;
import android.opengl.GLES20;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;

import java.io.FileOutputStream;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Opens the guest's cameras over and over with the camera API 1 (works on every image: HAL1 on
 * Android 7/11, the camera3 HAL through the shim on 9/13), switching preview sizes, and counts
 * preview frames (NOTES 10ad). Root, from app_process:
 *
 *   CLASSPATH=/data/local/tmp/cam.dex app_process /system/bin dev.CamStress <cycles> [WxH,...] [shot.yuv]
 *
 * Prints one line per open: camera id, size, frames received in 5 s, last frame's mean luma
 * (16 = the device's black frames).
 * With shot.yuv the last NV21 preview frame of the first open is written there.
 */
public class CamStress {
    static EGLDisplay dpy;
    static EGLContext ctx;
    static EGLSurface surf;

    static int glTexture() {
        if (ctx != null) {
            int[] t = new int[1];
            GLES20.glGenTextures(1, t, 0);
            return t[0];
        }
        dpy = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY);
        int[] v = new int[2];
        EGL14.eglInitialize(dpy, v, 0, v, 1);
        int[] attr = {EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
                      EGL14.EGL_SURFACE_TYPE, EGL14.EGL_PBUFFER_BIT, EGL14.EGL_NONE};
        EGLConfig[] cfg = new EGLConfig[1];
        int[] n = new int[1];
        EGL14.eglChooseConfig(dpy, attr, 0, cfg, 0, 1, n, 0);
        ctx = EGL14.eglCreateContext(dpy, cfg[0], EGL14.EGL_NO_CONTEXT,
                new int[]{EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE}, 0);
        surf = EGL14.eglCreatePbufferSurface(dpy, cfg[0],
                new int[]{EGL14.EGL_WIDTH, 16, EGL14.EGL_HEIGHT, 16, EGL14.EGL_NONE}, 0);
        EGL14.eglMakeCurrent(dpy, surf, surf, ctx);
        int[] t = new int[1];
        GLES20.glGenTextures(1, t, 0);
        return t[0];
    }

    /* Camera.open needs an op package name: a system context like tools/mic_probe's REC_CTX */
    static void initCtx() throws Exception {
        Class<?> atc = Class.forName("android.app.ActivityThread");
        Looper.prepareMainLooper();
        Object at = atc.getMethod("systemMain").invoke(null);
        Object ctx = atc.getMethod("getSystemContext").invoke(at);
        Class<?> appc = Class.forName("android.app.Application");
        Object app = appc.newInstance();
        java.lang.reflect.Method m = appc.getDeclaredMethod("attach",
                Class.forName("android.content.Context"));
        m.setAccessible(true);
        m.invoke(app, ctx);
        java.lang.reflect.Field f = atc.getDeclaredField("mInitialApplication");
        f.setAccessible(true);
        f.set(at, app);
    }

    public static void main(String[] args) throws Exception {
        initCtx();
        int cycles = args.length > 0 ? Integer.parseInt(args[0]) : 3;
        String[] sizes = (args.length > 1 ? args[1] : "1280x720,640x480,320x240").split(",");
        final String shot = args.length > 2 ? args[2] : null;
        HandlerThread ht = new HandlerThread("cam");
        ht.start();
        final Handler h = new Handler(ht.getLooper());
        int ncam = Camera.getNumberOfCameras();
        System.out.println("cameras: " + ncam);
        int fails = 0, opens = 0;
        boolean wrote = false;
        for (int c = 0; c < cycles; c++) {
            for (int id = 0; id < ncam; id++) {
                for (String sz : sizes) {
                    final int w = Integer.parseInt(sz.split("x")[0]);
                    final int hh = Integer.parseInt(sz.split("x")[1]);
                    final AtomicInteger frames = new AtomicInteger();
                    final long[] luma = {-1};
                    final byte[][] last = {null};
                    final Camera[] cam = {null};
                    final String[] err = {null};
                    final CountDownLatch opened = new CountDownLatch(1);
                    final int cid = id;
                    h.post(() -> {
                        try {
                            cam[0] = Camera.open(cid);
                            Camera.Parameters p = cam[0].getParameters();
                            boolean ok = false;
                            for (Camera.Size s : p.getSupportedPreviewSizes()) {
                                ok |= s.width == w && s.height == hh;
                            }
                            if (!ok) {
                                err[0] = "size not offered";
                            } else {
                                p.setPreviewSize(w, hh);
                                cam[0].setParameters(p);
                                final SurfaceTexture st = new SurfaceTexture(glTexture());
                                // consume the preview (no consumer = the stream stalls)
                                st.setOnFrameAvailableListener(t -> t.updateTexImage(), h);
                                cam[0].setPreviewTexture(st);
                                cam[0].setPreviewCallback((data, camera) -> {
                                    frames.getAndIncrement();
                                    last[0] = data;
                                });
                                cam[0].startPreview();
                            }
                        } catch (Throwable t) {
                            err[0] = t.toString();
                        }
                        opened.countDown();
                    });
                    opened.await(10, TimeUnit.SECONDS);
                    Thread.sleep(5000);
                    final CountDownLatch closed = new CountDownLatch(1);
                    h.post(() -> {
                        try {
                            if (cam[0] != null) {
                                cam[0].setPreviewCallback(null);
                                cam[0].stopPreview();
                                cam[0].release();
                            }
                        } catch (Throwable t) {
                            err[0] = (err[0] == null ? "" : err[0] + "; ") + "close: " + t;
                        }
                        closed.countDown();
                    });
                    closed.await(10, TimeUnit.SECONDS);
                    opens++;
                    if (last[0] != null) {          // mean luma of the last frame (16 = black)
                        long s = 0;
                        for (int i = 0; i < w * hh; i++) s += last[0][i] & 255;
                        luma[0] = s / (w * hh);
                    }
                    if (err[0] != null || frames.get() == 0) fails++;
                    System.out.println("cycle " + c + " cam " + id + " " + sz + ": frames=" + frames.get()
                            + " luma=" + luma[0] + (err[0] != null ? " ERR " + err[0] : ""));
                    if (shot != null && !wrote && last[0] != null) {
                        try (FileOutputStream o = new FileOutputStream(shot)) {
                            o.write(last[0]);
                        }
                        wrote = true;
                    }
                }
            }
        }
        System.out.println("summary: " + opens + " opens, " + fails + " failed");
        System.exit(fails == 0 ? 0 : 1);
    }
}
