package app.ampi.companion;

import android.app.Activity;
import android.app.PendingIntent;
import android.content.Intent;
import android.content.pm.PackageInstaller;
import android.net.Uri;
import android.os.Bundle;
import android.provider.Settings;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;

/** A fetched update (Updater): Install hands it to Android, which asks once more and checks the signature itself. */
public final class UpdateActivity extends Activity {
    private static final String RESULT = "app.ampi.companion.INSTALL_RESULT";
    private TextView state;
    private Button install;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        LinearLayout page = Ui.page(this);
        File apk = Updater.file(this);
        String name = getIntent().getStringExtra("name");
        Ui.title(page, "Update the Ampi app");
        Ui.body(page, "Version " + (name == null ? "(new)" : Texts.line(name, 20)) + " is ready; this is " + Checks.version(this)
                + ". It was checked: this app, newer, signed with your own key. Android asks once more.");
        state = Ui.small(page, "");
        install = Ui.button(page, "Install", true, v -> install());
        install.setFilterTouchesWhenObscured(true);
        Ui.button(page, "Later", false, v -> finish());
        if (!apk.exists()) {
            state.setText("Nothing to install: the update is gone, or already installed.");
            install.setEnabled(false);
        }
        result(getIntent());
    }

    @Override
    protected void onNewIntent(Intent i) {
        super.onNewIntent(i);
        result(i);
    }

    private void install() {
        if (!getPackageManager().canRequestPackageInstalls()) {
            state.setText("Allow the Ampi app to install updates (once), then come back and tap Install.");
            startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + getPackageName())));
            return;
        }
        File apk = Updater.file(this);
        PackageInstaller pi = getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams p = new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        p.setAppPackageName(getPackageName());
        p.setSize(apk.length());
        try {
            int id = pi.createSession(p);
            try (PackageInstaller.Session s = pi.openSession(id)) {
                try (InputStream in = new FileInputStream(apk); OutputStream out = s.openWrite("ampi", 0, apk.length())) {
                    in.transferTo(out);
                    s.fsync(out);
                }
                PendingIntent back = PendingIntent.getActivity(this, 11,
                        new Intent(this, UpdateActivity.class).setAction(RESULT),
                        PendingIntent.FLAG_MUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
                s.commit(back.getIntentSender());
            }
            install.setEnabled(false);
            state.setText("Installing…");
        } catch (IOException | RuntimeException e) {
            state.setText("Android didn't take it: " + e.getMessage());
        }
    }

    private void result(Intent i) {
        if (i == null || !RESULT.equals(i.getAction())) return;
        int status = i.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE);
        if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
            Intent ask = i.getParcelableExtra(Intent.EXTRA_INTENT, Intent.class);
            if (ask != null) startActivity(ask);
        } else if (status == PackageInstaller.STATUS_SUCCESS) {
            Updater.clear(this);
            //noinspection ResultOfMethodCallIgnored
            Updater.file(this).delete();
            state.setText("Installed.");
        } else {
            install.setEnabled(true);
            String why = i.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE);
            state.setText("Not installed" + (why == null ? "." : ": " + Texts.line(why, 120)));
        }
    }
}
