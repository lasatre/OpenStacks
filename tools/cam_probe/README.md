# cam_probe

`CamStress` opens the guest's cameras over and over with the camera API 1 (HAL1 on Android
7/11, the camera3 HAL through the shim on 9/13), switching preview sizes, and prints the frames
received and the last frame's mean luma per open (16 = bstcamera's black frames). Used for
NOTES 10ad.

Build (a JDK and an Android SDK with build-tools and a platform):

    SDK=E:/Programs/Android/StudioTools
    javac --release 8 -cp $SDK/platforms/android-33/android.jar -d out dev/CamStress.java
    $SDK/build-tools/34.0.0/d8.bat --lib $SDK/platforms/android-33/android.jar --min-api 24 --output out out/dev/*.class

Run as root (the Camera app must be closed: `/dev/video0` takes one user):

    adb push out/classes.dex /data/local/tmp/cam.dex
    adb shell "su -c 'export CLASSPATH=/data/local/tmp/cam.dex; app_process /system/bin dev.CamStress <cycles> [WxH,...] [shot.nv21]'"

Android 11 refuses it ("disabled by policy" for the `android` package as root); use the Camera
app there.
