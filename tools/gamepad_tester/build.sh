#!/bin/sh
# Builds padtest.apk (debug-signed) with the Android SDK in $ANDROID_SDK
# (default E:/Programs/Android/StudioTools). Output: ./out/padtest.apk.
# Needs a JDK (javac, keytool). A dev tool for the gamepad checks; the APK is not shipped.
set -e
cd "$(dirname "$0")"
SDK="${ANDROID_SDK:-E:/Programs/Android/StudioTools}"
BT="$SDK/build-tools/${BUILD_TOOLS:-34.0.0}"
PLAT="$SDK/platforms/${PLATFORM:-android-34}/android.jar"
rm -rf out && mkdir -p out/classes
javac --release 8 -cp "$PLAT" -d out/classes $(find src -name "*.java")
"$BT/d8.bat" --lib "$PLAT" --min-api 21 --output out $(find out/classes -name "*.class")
"$BT/aapt2.exe" link -o out/unsigned.apk -I "$PLAT" --manifest AndroidManifest.xml
(cd out && jar uf unsigned.apk classes.dex)
"$BT/zipalign.exe" -f 4 out/unsigned.apk out/aligned.apk
keytool -genkeypair -keystore out/debug.keystore -storepass android -keypass android \
  -alias dbg -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=OpenStacks test" >/dev/null 2>&1
"$BT/apksigner.bat" sign --ks out/debug.keystore --ks-pass pass:android --key-pass pass:android \
  --out out/padtest.apk out/aligned.apk
echo built out/padtest.apk
