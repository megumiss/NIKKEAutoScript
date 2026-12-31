# NKAS Android native ScreenCapture server

`nkas-sc-server.jar` runs on Android 17 (API 37) and above through `app_process`.
It calls `android.window.ScreenCapture.capture` (the replacement for the removed
`SurfaceControl.captureDisplay` / `DisplayCaptureArgs` APIs) and serves frames to
the host over a loopback TCP socket forwarded with `adb forward`. It does not use
virtual displays, MediaProjection prompts, or root, and does not touch DroidCast.

At startup the server initializes `ApplicationSharedMemory` (`create` +
`setInstance`) when the class is present; `ScreenCapture.capture` requires it under
`app_process` and otherwise throws `IllegalStateException`. The process exits
automatically on stdin EOF (in addition to the host's normal stop path).

The Python client is `module/device/adb/method/screen_capture.py`. The remote JAR
path includes the JAR's SHA-256 prefix (`/data/local/tmp/nkas-sc-server-<hash>.jar`).

## Protocol

Each command is one line on a fresh TCP connection; the server writes one reply
and closes the connection.

`FRAME\n` reply: 12-byte big-endian header `width, height, size` followed by `size`
bytes of zlib-compressed (level 1) RGB888 pixels (`uncompressed length = width*height*3`).
On error the server replies `width=0, height=0, size=len(message)` with a UTF-8 message.

## Build

Source is `src/com/nkas/screencap/Server.java`. Android classes are only referenced
by reflection, so `javac` needs no `android.jar`. Build with JDK 17+ and R8/D8
(`com.android.tools:r8` from Google Maven):

```sh
javac --release 8 -encoding UTF-8 -d build/classes src/com/nkas/screencap/Server.java
java -cp r8.jar com.android.tools.r8.D8 --release --min-api 28 \
    --output build/dex build/classes/com/nkas/screencap/*.class
# Zip build/dex/classes.dex as classes.dex into nkas-sc-server.jar (ZIP_DEFLATED)
```
