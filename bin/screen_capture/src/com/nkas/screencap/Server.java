package com.nkas.screencap;

import java.io.BufferedReader;
import java.io.DataOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.lang.reflect.Field;
import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.Executor;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ThreadFactory;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

public final class Server {
    private static final int CAPTURE_TIMEOUT_SECONDS = 10;
    private static final int THREAD_POOL_SIZE = 4;

    private static Class<?> screenCaptureClass;
    private static Class<?> paramsClass;
    private static Class<?> receiverClass;
    private static Class<?> bitmapClass;
    private static Class<?> configClass;
    private static Method captureMethod;
    private static Object params;
    private static Object argb8888Config;
    private static ServerSocket serverSocket;
    private static ExecutorService pool;
    private static ByteBuffer directBuffer;
    private static final Object CAPTURE_LOCK = new Object();

    private Server() {
    }

    public static void main(String[] args) {
        try {
            int displayId = args.length > 0 ? Integer.parseInt(args[0]) : 0;
            initApplicationSharedMemory();
            initScreenCapture(displayId);

            serverSocket = new ServerSocket(0, 64, InetAddress.getByName("127.0.0.1"));
            pool = Executors.newFixedThreadPool(THREAD_POOL_SIZE, new ThreadFactory() {
                @Override
                public Thread newThread(Runnable r) {
                    Thread t = new Thread(r, "nkas-sc-worker");
                    t.setDaemon(true);
                    return t;
                }
            });
            startStdinWatchdog();

            int port = serverSocket.getLocalPort();
            int pid = getMyPid();
            System.out.println("NKAS_SC_READY port=" + port + " pid=" + pid);
            System.out.flush();

            Runtime.getRuntime().addShutdownHook(new Thread(new Runnable() {
                @Override
                public void run() {
                    release();
                }
            }, "nkas-sc-shutdown"));

            while (!serverSocket.isClosed()) {
                final Socket socket;
                try {
                    socket = serverSocket.accept();
                } catch (IOException e) {
                    break;
                }
                pool.submit(new Runnable() {
                    @Override
                    public void run() {
                        handle(socket);
                    }
                });
            }
        } catch (Throwable t) {
            t.printStackTrace(System.err);
            System.err.flush();
            System.exit(1);
        }
    }

    private static void initApplicationSharedMemory() throws Exception {
        Class<?> asmClass;
        try {
            asmClass = Class.forName("com.android.internal.os.ApplicationSharedMemory");
        } catch (ClassNotFoundException e) {
            return;
        }
        Field instanceField = asmClass.getDeclaredField("sInstance");
        instanceField.setAccessible(true);
        if (instanceField.get(null) != null) {
            return;
        }
        Object instance = asmClass.getMethod("create").invoke(null);
        asmClass.getMethod("setInstance", asmClass).invoke(null, instance);
    }

    private static void initScreenCapture(int displayId) throws Exception {
        screenCaptureClass = Class.forName("android.window.ScreenCapture");
        paramsClass = Class.forName("android.window.ScreenCapture$ScreenCaptureParams");
        Class<?> builderClass = Class.forName("android.window.ScreenCapture$ScreenCaptureParams$Builder");
        receiverClass = Class.forName("android.os.OutcomeReceiver");
        bitmapClass = Class.forName("android.graphics.Bitmap");
        configClass = Class.forName("android.graphics.Bitmap$Config");

        Class<?> hardwareBufferClass = Class.forName("android.hardware.HardwareBuffer");
        int rgba8888Format = hardwareBufferClass.getField("RGBA_8888").getInt(null);
        argb8888Config = configClass.getField("ARGB_8888").get(null);

        Object builder = builderClass.getDeclaredConstructor(int.class).newInstance(displayId);
        builderClass.getMethod("setPixelFormat", int.class).invoke(builder, rgba8888Format);
        params = builderClass.getMethod("build").invoke(builder);
        captureMethod = screenCaptureClass.getMethod("capture", paramsClass, Executor.class, receiverClass);
    }

    private static int getMyPid() {
        try {
            return (Integer) Class.forName("android.os.Process").getMethod("myPid").invoke(null);
        } catch (Throwable ignored) {
            return -1;
        }
    }

    private static void startStdinWatchdog() {
        Thread watcher = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    while (System.in.read() != -1) {
                        // 只监控 EOF，不读取任何指令
                    }
                } catch (Throwable ignored) {
                }
                release();
                System.exit(0);
            }
        }, "nkas-sc-stdin-watchdog");
        watcher.setDaemon(true);
        watcher.start();
    }

    private static void handle(Socket socket) {
        try {
            socket.setTcpNoDelay(true);
            socket.setSoTimeout(15000);
            BufferedReader reader = new BufferedReader(new InputStreamReader(socket.getInputStream(), StandardCharsets.UTF_8));
            String command = reader.readLine();
            DataOutputStream out = new DataOutputStream(socket.getOutputStream());
            String cmd = command == null ? "" : command.trim();
            if (cmd.equals("FRAME")) {
                writeFrame(out);
            } else {
                byte[] msg = "unknown command".getBytes(StandardCharsets.UTF_8);
                out.writeInt(0);
                out.writeInt(0);
                out.writeInt(msg.length);
                out.write(msg);
                out.flush();
            }
        } catch (Throwable ignored) {
        } finally {
            try {
                socket.close();
            } catch (IOException ignored) {
            }
        }
    }

    private static final class Frame {
        final int width;
        final int height;
        final byte[] rgba;

        Frame(int width, int height, byte[] rgba) {
            this.width = width;
            this.height = height;
            this.rgba = rgba;
        }
    }

    private static void writeFrame(DataOutputStream out) throws Exception {
        try {
            Frame frame = captureRgba();
            int w = frame.width;
            int h = frame.height;
            byte[] rgba = frame.rgba;
            byte[] rgb = new byte[w * h * 3];
            for (int i = 0, j = 0; j < rgb.length; i += 4, j += 3) {
                rgb[j] = rgba[i];
                rgb[j + 1] = rgba[i + 1];
                rgb[j + 2] = rgba[i + 2];
            }
            byte[] data = zlibCompress(rgb);
            out.writeInt(frame.width);
            out.writeInt(frame.height);
            out.writeInt(data.length);
            out.write(data);
            out.flush();
        } catch (Throwable t) {
            String msg = t.getClass().getSimpleName() + ": " + t.getMessage();
            byte[] err = msg.getBytes(StandardCharsets.UTF_8);
            out.writeInt(0);
            out.writeInt(0);
            out.writeInt(err.length);
            out.write(err);
            out.flush();
        }
    }

    private static byte[] zlibCompress(byte[] data) throws IOException {
        java.util.zip.Deflater deflater = new java.util.zip.Deflater(1);
        try {
            deflater.setInput(data);
            deflater.finish();
            java.io.ByteArrayOutputStream bos = new java.io.ByteArrayOutputStream(data.length / 2);
            byte[] chunk = new byte[16384];
            while (!deflater.finished()) {
                int n = deflater.deflate(chunk);
                bos.write(chunk, 0, n);
            }
            return bos.toByteArray();
        } finally {
            deflater.end();
        }
    }

    private static Frame captureRgba() throws Exception {
        synchronized (CAPTURE_LOCK) {
            final Object[] box = new Object[2];
            final CountDownLatch latch = new CountDownLatch(1);
            Object receiver = Proxy.newProxyInstance(
                Server.class.getClassLoader(),
                new Class<?>[]{receiverClass},
                new InvocationHandler() {
                    @Override
                    public Object invoke(Object proxy, Method method, Object[] args) {
                        if ("onResult".equals(method.getName())) {
                            box[0] = args[0];
                        } else if ("onError".equals(method.getName())) {
                            box[1] = args[0];
                        } else {
                            return null;
                        }
                        latch.countDown();
                        return null;
                    }
                }
            );
            Executor directExecutor = new Executor() {
                @Override
                public void execute(Runnable command) {
                    command.run();
                }
            };

            captureMethod.invoke(null, params, directExecutor, receiver);
            if (!latch.await(CAPTURE_TIMEOUT_SECONDS, TimeUnit.SECONDS)) {
                throw new IllegalStateException("ScreenCapture timeout");
            }
            if (box[1] != null) {
                throw new IllegalStateException("ScreenCapture failed: " + box[1]);
            }
            if (box[0] == null) {
                throw new IllegalStateException("ScreenCapture returned null result");
            }

            Object result = box[0];
            Method getHw = result.getClass().getMethod("getHardwareBuffer");
            getHw.setAccessible(true);
            Object hwBuffer = getHw.invoke(result);
            Method getCs = result.getClass().getMethod("getColorSpace");
            getCs.setAccessible(true);
            Object colorSpace = getCs.invoke(result);

            Class<?> hwBufferClass = Class.forName("android.hardware.HardwareBuffer");
            Class<?> colorSpaceClass = Class.forName("android.graphics.ColorSpace");
            Object wrapped = bitmapClass.getMethod("wrapHardwareBuffer", hwBufferClass, colorSpaceClass)
                .invoke(null, hwBuffer, colorSpace);
            Object copy = bitmapClass.getMethod("copy", configClass, boolean.class).invoke(wrapped, argb8888Config, false);

            int width = (Integer) bitmapClass.getMethod("getWidth").invoke(copy);
            int height = (Integer) bitmapClass.getMethod("getHeight").invoke(copy);
            int size = width * height * 4;
            if (directBuffer == null || directBuffer.capacity() < size) {
                directBuffer = ByteBuffer.allocateDirect(size);
            }
            directBuffer.clear();
            bitmapClass.getMethod("copyPixelsToBuffer", java.nio.Buffer.class).invoke(copy, directBuffer);
            directBuffer.flip();
            byte[] rgba = new byte[directBuffer.remaining()];
            directBuffer.get(rgba);

            bitmapClass.getMethod("recycle").invoke(copy);
            bitmapClass.getMethod("recycle").invoke(wrapped);
            hwBufferClass.getMethod("close").invoke(hwBuffer);

            return new Frame(width, height, rgba);
        }
    }

    private static void release() {
        try {
            if (pool != null) {
                pool.shutdownNow();
            }
        } catch (Throwable ignored) {
        }
        try {
            if (serverSocket != null) {
                serverSocket.close();
            }
        } catch (Throwable ignored) {
        }
    }
}
