# mic_probe

Records from the guest with the real `AudioRecord` API (the images have no tinycap or recorder
app) and analyses the result on the host. Used for NOTES 10aa.

Build (host: a JDK plus Android Studio's `r8.jar`; no Android SDK needed). Put a stub
`android/media/AudioRecord.java` next to `Rec.java` (the 5-int constructor, `getMinBufferSize`,
`getState`, `startRecording`, `read`, `stop`, `release`), then:

    javac -d out android/media/AudioRecord.java tools/mic_probe/Rec.java    (Rec.java is in package dev)
    delete out/android
    java -cp r8.jar com.android.tools.r8.D8 --min-api 28 --output . out/dev/Rec.class

Run: `adb push classes.dex /data/local/tmp/rec.dex`, then

    CLASSPATH=/data/local/tmp/rec.dex app_process /system/bin dev.Rec <secs> <rate> <out.raw> [source]

Android 9 needs root (`su -c '...'`, the shell uid lacks RECORD_AUDIO) and `REC_CTX=1` in the
environment (builds an Application context; without it AudioRecord's native setup crashes on a
null package name).

`analyze.py <raw> <rate> <name>` writes `<name>.wav`, `<name>.json` (per 0.5 s RMS, peak and
dominant frequency) and a spectrogram png. Needs numpy and matplotlib.
