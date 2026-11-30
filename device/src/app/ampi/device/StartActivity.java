package app.ampi.device;

import android.app.Activity;
import android.os.Bundle;
import android.view.Gravity;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

/** "Let Ampi control again": only a person's tap here starts Ampi after it was stopped. */
public final class StartActivity extends Activity {
    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setGravity(Gravity.CENTER);
        page.setPadding(64, 64, 64, 64);
        TextView t = new TextView(this);
        t.setText("Let Ampi read and touch this phone again?");
        t.setTextSize(20);
        page.addView(t);
        Button yes = new Button(this);
        yes.setText("Let Ampi control again");
        yes.setFilterTouchesWhenObscured(true);
        yes.setOnClickListener(v -> {
            Switch.set(this, false);
            finish();
        });
        page.addView(yes);
        Button no = new Button(this);
        no.setText("Keep it stopped");
        no.setOnClickListener(v -> finish());
        page.addView(no);
        setContentView(page);
    }
}
