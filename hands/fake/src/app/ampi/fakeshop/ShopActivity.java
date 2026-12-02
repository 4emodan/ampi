package app.ampi.fakeshop;

import android.app.Activity;
import android.os.Bundle;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

/** A checkout to test against: extras "sensitive" and "secure" make it one Ampi may not see or photograph. */
public final class ShopActivity extends Activity {
    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        if (getIntent().getBooleanExtra("secure", false)) getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setPadding(40, 300, 40, 40);
        for (String s : new String[] {"Deliver to Example Street 12", "Total", "12,50 \u20ac"}) {
            TextView t = new TextView(this);
            t.setText(s);
            col.addView(t);
        }
        Button b = new Button(this);
        b.setText("Place order");
        b.setOnClickListener(v -> b.setText("Ordered"));
        if (getIntent().getBooleanExtra("sensitive", false)) b.setAccessibilityDataSensitive(View.ACCESSIBILITY_DATA_SENSITIVE_YES);
        col.addView(b);
        setContentView(col);
    }
}
