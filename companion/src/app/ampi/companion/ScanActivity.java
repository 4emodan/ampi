package app.ampi.companion;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.ImageFormat;
import android.graphics.SurfaceTexture;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.OutputConfiguration;
import android.hardware.camera2.params.SessionConfiguration;
import android.media.Image;
import android.media.ImageReader;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.view.Surface;
import android.view.TextureView;
import android.view.WindowManager;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.io.IOException;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.security.GeneralSecurityException;
import java.util.List;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLSocketFactory;

/** Pairing by QR code (docs/COMPANION.md): `ampi-phone pair` on the box shows it; this screen reads it with the camera. */
public final class ScanActivity extends Activity {
    private static final int WIDTH = 1280, HEIGHT = 720;

    private HandlerThread thread;
    private Handler handler;
    private CameraDevice camera;
    private ImageReader reader;
    private TextureView preview;
    private volatile boolean scanning;
    private long lastFrame;

    // The pairing under way (only touched on the UI thread, apart from the network calls on a thread of their own).
    private QrPairing pairing;
    private String alias;
    private boolean saved;
    private boolean confirmed;  // "I typed it": the box may add this phone any moment now

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        getWindow().setHideOverlayWindows(true);
        if (Config.load(this) != null) {
            LinearLayout card = Ui.card(Ui.page(this));
            Ui.body(card, "This phone is already paired. Unpair it first (Ampi, at the bottom).");
            Ui.button(card, "Close", true, v -> finish());
            return;
        }
        scanner();
    }

    private void scanner() {
        LinearLayout page = Ui.page(this);
        Ui.title(page, "Pair with Ampi's box");
        LinearLayout card = Ui.card(page);
        Ui.body(card, "Point the camera at the QR code that `ampi-phone pair` shows on the box.");
        preview = new TextureView(this);
        card.addView(preview, new LinearLayout.LayoutParams(Ui.FULL, Ui.dp(this, 300)));
        preview.setSurfaceTextureListener(new TextureView.SurfaceTextureListener() {
            @Override public void onSurfaceTextureAvailable(SurfaceTexture s, int w, int h) { startCamera(); }
            @Override public void onSurfaceTextureSizeChanged(SurfaceTexture s, int w, int h) {}
            @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture s) { stopCamera(); return true; }
            @Override public void onSurfaceTextureUpdated(SurfaceTexture s) {}
        });
        Ui.button(card, "Paste the text instead", false, v -> paste());
        Ui.button(card, "Cancel", false, v -> finish());
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[] {Manifest.permission.CAMERA}, 1);
        }
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] permissions, int[] results) {
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) {
            startCamera();
        } else if (preview != null) {
            Ui.small((LinearLayout) preview.getParent(), "Without the camera: paste the text the box shows under the code.");
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        startCamera();
    }

    @Override
    protected void onPause() {
        stopCamera();
        super.onPause();
    }

    private void startCamera() {
        if (thread != null || preview == null || !preview.isAvailable() || pairing != null
                || checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) return;
        CameraManager cm = getSystemService(CameraManager.class);
        try {
            String id = null;
            for (String c : cm.getCameraIdList()) {
                Integer facing = cm.getCameraCharacteristics(c).get(CameraCharacteristics.LENS_FACING);
                if (facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) {
                    id = c;
                    break;
                }
            }
            if (id == null && cm.getCameraIdList().length > 0) id = cm.getCameraIdList()[0];
            if (id == null) return;
            thread = new HandlerThread("scan");
            thread.start();
            handler = new Handler(thread.getLooper());
            scanning = true;
            cm.openCamera(id, getMainExecutor(), new CameraDevice.StateCallback() {
                @Override
                public void onOpened(CameraDevice c) {
                    if (!scanning) {
                        c.close();
                        return;
                    }
                    camera = c;
                    session(c);
                }

                @Override public void onDisconnected(CameraDevice c) { c.close(); camera = null; }
                @Override public void onError(CameraDevice c, int error) { c.close(); camera = null; }
            });
        } catch (CameraAccessException | SecurityException | IllegalArgumentException e) {
            stopCamera();
        }
    }

    private void session(CameraDevice c) {
        try {
            reader = ImageReader.newInstance(WIDTH, HEIGHT, ImageFormat.YUV_420_888, 2);
            reader.setOnImageAvailableListener(this::frame, handler);
            SurfaceTexture st = preview.getSurfaceTexture();
            st.setDefaultBufferSize(WIDTH, HEIGHT);
            Surface shown = new Surface(st);
            CaptureRequest.Builder b = c.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
            b.addTarget(shown);
            b.addTarget(reader.getSurface());
            b.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE);
            c.createCaptureSession(new SessionConfiguration(SessionConfiguration.SESSION_REGULAR,
                    List.of(new OutputConfiguration(shown), new OutputConfiguration(reader.getSurface())), getMainExecutor(),
                    new CameraCaptureSession.StateCallback() {
                        @Override
                        public void onConfigured(CameraCaptureSession s) {
                            try {
                                if (camera == c) s.setRepeatingRequest(b.build(), null, handler);
                            } catch (CameraAccessException | IllegalStateException e) {
                                stopCamera();
                            }
                        }

                        @Override public void onConfigureFailed(CameraCaptureSession s) { stopCamera(); }
                    }));
        } catch (CameraAccessException | IllegalStateException | IllegalArgumentException e) {
            stopCamera();
        }
    }

    /** On the camera's thread: a few frames a second through the decoder. */
    private void frame(ImageReader r) {
        Image img = r.acquireLatestImage();
        if (img == null) return;
        try {
            long now = SystemClock.elapsedRealtime();
            if (!scanning || now - lastFrame < 200) return;
            lastFrame = now;
            Image.Plane y = img.getPlanes()[0];
            ByteBuffer buf = y.getBuffer();
            byte[] luma = new byte[buf.remaining()];
            buf.get(luma);
            QrPairing.Offer o = QrPairing.parse(QrDecode.decode(luma, img.getWidth(), img.getHeight(), y.getRowStride()));
            if (o != null && scanning) {
                scanning = false;
                runOnUiThread(() -> {
                    stopCamera();
                    offer(o);
                });
            }
        } finally {
            img.close();
        }
    }

    private void stopCamera() {
        scanning = false;
        if (camera != null) {
            camera.close();
            camera = null;
        }
        if (reader != null) {
            reader.close();
            reader = null;
        }
        if (thread != null) {
            thread.quitSafely();
            thread = null;
        }
    }

    private void paste() {
        EditText field = new EditText(this);
        field.setHint("AMPI3|…");
        new AlertDialog.Builder(this).setTitle("The text under the QR code").setView(field)
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Go on", (d, w) -> {
                    QrPairing.Offer o = QrPairing.parse(field.getText().toString());
                    if (o == null) {
                        new AlertDialog.Builder(this).setMessage("That isn't an Ampi pairing code.").setPositiveButton("OK", null).show();
                    } else {
                        stopCamera();
                        offer(o);
                    }
                }).show();
    }

    private void offer(QrPairing.Offer o) {
        LinearLayout page = Ui.page(this);
        Ui.title(page, "Pair with Ampi's box");
        LinearLayout card = Ui.card(page);
        Ui.body(card, "Ampi's box, through the relay " + o.relay());
        Ui.small(card, "Only go on if you started this on the box yourself, just now. Ampi will be able to show notifications and "
                + "set alarms on this phone, and to ask for saved logins and approvals (each time you decide with your fingerprint).");
        Ui.button(card, "Pair", true, v -> connect(o));
        Ui.button(card, "Cancel", false, v -> finish());
    }

    private void waiting(String what) {
        LinearLayout page = Ui.page(this);
        Ui.title(page, "Pair with Ampi's box");
        Ui.body(Ui.card(page), what);
    }

    private void connect(QrPairing.Offer o) {
        waiting("Connecting to the box…");
        new Thread(() -> {
            String a = null;
            try {
                a = Keys.create();
                byte[] mine = Keys.certificate(a).getEncoded();
                QrPairing p = QrPairing.open(o, mine, new Socket(), (SSLSocketFactory) SSLSocketFactory.getDefault(),
                        HttpsURLConnection.getDefaultHostnameVerifier());
                String code = Texts.pairCode(p.server, mine, p.signin);
                String key = a;
                runOnUiThread(() -> {
                    if (isFinishing() || isDestroyed()) {
                        quietly(p, false);
                        Keys.delete(key);
                        return;
                    }
                    pairing = p;
                    alias = key;
                    compare(o, code);
                });
            } catch (IOException | GeneralSecurityException | RuntimeException e) {
                if (a != null) Keys.delete(a);
                String why = e.getMessage();
                runOnUiThread(() -> failed(why));
            }
        }, "pair").start();
    }

    private void compare(QrPairing.Offer o, String code) {
        LinearLayout page = Ui.page(this);
        Ui.title(page, "Compare the code");
        LinearLayout card = Ui.card(page);
        Ui.body(card, "Type this code on the box:");
        TextView t = Ui.add(card, code.substring(0, 11), 30, Ui.accent(this));
        t.setTypeface(android.graphics.Typeface.MONOSPACE);
        t.setPadding(0, Ui.dp(this, 12), 0, Ui.dp(this, 12));
        Ui.small(card, "Then press the button here. If the box says another phone came first, cancel.");
        Ui.button(card, "I typed it on the box", true, v -> confirm(o, code));
        Ui.button(card, "Cancel", false, v -> finish());
    }

    private void confirm(QrPairing.Offer o, String code) {
        QrPairing p = pairing;
        if (p == null) return;
        confirmed = true;
        waiting("Waiting for the box…");
        new Thread(() -> {
            String error;
            try {
                error = p.confirm(true);
            } catch (IOException e) {
                error = e.getMessage();
            }
            String why = error;
            runOnUiThread(() -> {
                if (why == null && pairing == p && Config.load(this) == null) {
                    int colon = o.relay().lastIndexOf(':');
                    new Config(o.relay().substring(0, colon), Integer.parseInt(o.relay().substring(colon + 1)), p.server,
                            p.signin, alias, code, o.relay(), o.box()).save(this);
                    saved = true;
                    pairing = null;
                    quietly(p, null);
                    LinkService.start(this, false);
                    startActivity(new Intent(this, MainActivity.class));
                    finish();
                } else {
                    confirmed = false;  // the box said no: nothing was added there
                    failed(why == null ? "this phone was paired meanwhile" : why);
                }
            });
        }, "pair").start();
    }

    private void failed(String why) {
        drop();
        LinearLayout page = Ui.page(this);
        Ui.title(page, "Not paired");
        LinearLayout card = Ui.card(page);
        Ui.body(card, why == null ? "The connection ended." : Texts.line(why, 200));
        Ui.small(card, "Start again on the box: each code works once.");
        Ui.button(card, "Close", true, v -> finish());
    }

    /** Ends a pairing that didn't finish here, and its key. */
    private void drop() {
        QrPairing p = pairing;
        pairing = null;
        if (p != null) quietly(p, confirmed ? null : false);
        // After "I typed it" the box may have added this phone: its key stays, so the box's entry isn't left without one.
        if (!saved && !confirmed && alias != null) Keys.delete(alias);
        alias = null;
    }

    private static void quietly(QrPairing p, Boolean answer) {
        new Thread(() -> {
            try {
                if (answer != null) p.confirm(answer);
            } catch (IOException e) {
                // It ends either way.
            }
            try {
                p.close();
            } catch (IOException e) {
                // Already closed.
            }
        }, "pair-end").start();
    }

    @Override
    protected void onDestroy() {
        stopCamera();
        if (isFinishing()) drop();
        super.onDestroy();
    }
}
