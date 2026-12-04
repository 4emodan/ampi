package app.ampi.device;

import android.Manifest;
import android.app.admin.DeviceAdminReceiver;
import android.app.admin.DevicePolicyManager;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.provider.Settings;

/** Device owner (set once over USB: `dpm set-device-owner app.ampi.device/.Admin`). What it sets up for itself. */
public final class Admin extends DeviceAdminReceiver {
    static ComponentName who(Context c) {
        return new ComponentName(c, Admin.class);
    }

    static boolean owner(Context c) {
        return c.getSystemService(DevicePolicyManager.class).isDeviceOwnerApp(c.getPackageName());
    }

    @Override
    public void onEnabled(Context c, Intent i) {
        setUp(c);
    }

    /** No lock screen, the screen on while charging, its own notification allowed. Safe to call again. */
    static void setUp(Context c) {
        if (!owner(c)) return;
        DevicePolicyManager dpm = c.getSystemService(DevicePolicyManager.class);
        ComponentName me = who(c);
        dpm.setKeyguardDisabled(me, true);
        dpm.setGlobalSetting(me, Settings.Global.STAY_ON_WHILE_PLUGGED_IN, "7");
        dpm.setPermissionGrantState(me, c.getPackageName(), Manifest.permission.POST_NOTIFICATIONS,
                DevicePolicyManager.PERMISSION_GRANT_STATE_GRANTED);
        // No other app may read or press anything on this phone (it could press "Let Ampi control again", or act later).
        dpm.setPermittedAccessibilityServices(me, java.util.List.of(c.getPackageName()));
        // Nothing on this phone keeps or offers what is typed into it (logins typed in by Vault above all): no autofill
        // service, no password manager or passkey provider, only the system's own keyboards.
        dpm.addUserRestriction(me, android.os.UserManager.DISALLOW_AUTOFILL);
        dpm.setPermittedInputMethods(me, java.util.List.of());
        if (android.os.Build.VERSION.SDK_INT >= 34) {
            dpm.setCredentialManagerPolicy(new android.app.admin.PackagePolicy(
                    android.app.admin.PackagePolicy.PACKAGE_POLICY_ALLOWLIST, java.util.Set.of()));
        }
        Switch.show(c);
    }
}
