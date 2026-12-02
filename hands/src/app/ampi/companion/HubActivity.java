package app.ampi.companion;

import android.app.Activity;
import android.content.ClipData;
import android.content.ContentValues;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.SystemClock;
import android.provider.MediaStore;
import android.provider.Settings;
import android.widget.LinearLayout;
import android.widget.Toast;
import java.io.IOException;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;

/** The test, step by step. */
public final class HubActivity extends Activity {
    @Override
    protected void onResume() {
        super.onResume();
        draw();
    }

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        draw();
    }

    private void draw() {
        LinearLayout page = Ui.page(this);
        Ui.title(page, "Ampi Hub test");
        Ui.body(page, "Finds out what Ampi would see in Wolt's checkout. It only looks: it can't press or type, and has no internet access.");
        boolean rec = Recording.on(SystemClock.elapsedRealtime());

        Ui.heading(page, "1. Allow it");
        if (HandsService.on()) Ui.small(page, "On.");
        else {
            Ui.small(page, "Accessibility > Ampi Hub test > on. If Android says it's restricted: App info > \u22ee > Allow restricted settings, then try again.");
            Ui.button(page, "Accessibility settings", true, v -> startActivity(new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)));
            Ui.button(page, "App info", false, v -> startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", getPackageName(), null))));
        }

        Ui.heading(page, "2. Record");
        Ui.small(page, "Opens Wolt. Go to a basket and its checkout, scroll to the end, and come back here. Don't order. Stops after 10 minutes.");
        if (rec) Ui.button(page, "Stop (" + Recording.count() + " screens)", true, v -> {
            Recording.stop();
            draw();
        });
        else Ui.button(page, "Start and open Wolt", HandsService.on(), v -> start());

        if (!rec && Recording.count() > 0) {
            Ui.heading(page, "3. Result");
            Ui.body(page, Recording.verdict());
            Ui.small(page, "The report has the layout of the screens, with names, addresses and numbers covered. Read it before you share it.");
            Ui.button(page, "Save and share the report", true, v -> share());
            Ui.heading(page, "4. Finish");
            Ui.button(page, "Turn off and forget", false, v -> {
                HandsService.off();
                Recording.clear();
                draw();
            });
            Ui.button(page, "Uninstall", false, v -> startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", getPackageName(), null))));
        }
    }

    private void start() {
        Intent i = getPackageManager().getLaunchIntentForPackage(Target.APP);
        if (!HandsService.on() || i == null) {
            Toast.makeText(this, i == null ? "Wolt isn't on this phone" : "Allow it first (step 1)", Toast.LENGTH_LONG).show();
            return;
        }
        Recording.start(SystemClock.elapsedRealtime());
        startActivity(i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
    }

    private String about() {
        String v = "?";
        try {
            v = getPackageManager().getPackageInfo(Target.APP, 0).versionName;
        } catch (PackageManager.NameNotFoundException e) {
            // shown as ?
        }
        return Target.APP + " " + v + ", Android " + Build.VERSION.SDK_INT + ", " + Build.MODEL;
    }

    private void share() {
        ContentValues c = new ContentValues();
        c.put(MediaStore.Downloads.DISPLAY_NAME, "ampi-hub-report.txt");
        c.put(MediaStore.Downloads.MIME_TYPE, "text/plain");
        Uri uri = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, c);
        try (OutputStream o = uri == null ? null : getContentResolver().openOutputStream(uri)) {
            if (o == null) throw new IOException("no file");
            o.write(Recording.report(about()).getBytes(StandardCharsets.UTF_8));
        } catch (IOException e) {
            Toast.makeText(this, "Saving failed", Toast.LENGTH_LONG).show();
            return;
        }
        Toast.makeText(this, "Saved to Downloads", Toast.LENGTH_LONG).show();
        Intent i = new Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_STREAM, uri).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        i.setClipData(ClipData.newRawUri("", uri));
        startActivity(Intent.createChooser(i, "Share the report"));
    }
}
