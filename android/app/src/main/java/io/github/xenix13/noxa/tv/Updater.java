package io.github.xenix13.noxa.tv;

import android.app.Activity;
import android.app.ProgressDialog;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;

import androidx.core.content.FileProvider;

import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;

/**
 * App update without going through a store: the Noxa server publishes the TV app (/api/apps lists its version,
 * /apps/tv is the APK). Checked once a day when the home screen opens, or from the settings. Android shows its
 * own install screen: nothing is installed without the person's OK.
 */
final class Updater {
    private static final long DAY = 24 * 3600 * 1000L;

    private Updater() {}

    /** At most once a day, silent when up to date or the server cannot tell. */
    static void checkDaily(Activity act) {
        long last = Api.store().getLong("update_checked", 0);
        long now = System.currentTimeMillis();
        if (now - last >= 0 && now - last < DAY) return;
        Api.store().edit().putLong("update_checked", now).apply();
        check(act, false);
    }

    /** manual: from the settings, also says "up to date" and why it could not check. */
    static void check(Activity act, boolean manual) {
        Api.obj("/api/apps", r -> {
            JSONObject versions = r.optJSONObject("versions");
            JSONObject tv = versions == null ? null : versions.optJSONObject("tv");
            if (tv != null && tv.optInt("code", 0) > BuildConfig.VERSION_CODE) offer(act, tv.optString("version", ""));
            else if (manual) Ui.toast(act, tv == null ? Tr.t("Ce serveur ne publie pas encore l'application TV.")
                    : Tr.t("L'application est à jour (version ") + BuildConfig.VERSION_NAME + ").");
        }, e -> {
            if (manual) Ui.toast(act, e.getMessage());
        });
    }

    private static void offer(Activity act, String version) {
        if (act.isFinishing()) return;
        Ui.dialog(act).setTitle(Tr.t("Mise à jour disponible : version ") + version)
                .setMessage(Tr.t("Une nouvelle version de l'application TV est disponible sur votre serveur Noxa. "
                        + "L'installer maintenant ? Vos réglages et votre connexion sont conservés."))
                .setPositiveButton(Tr.t("Mettre à jour"), (d, w) -> download(act))
                .setNegativeButton(Tr.t("Plus tard"), null).show();
    }

    @SuppressWarnings("deprecation")
    private static void download(Activity act) {
        if (Build.VERSION.SDK_INT >= 26 && !act.getPackageManager().canRequestPackageInstalls()) {
            // Android asks once to allow this app to install updates
            Ui.toast(act, Tr.t("Autorisez Noxa à installer des applications, puis relancez la mise à jour."));
            try {
                act.startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + act.getPackageName())));
            } catch (Exception ignored) {
                // some TVs have no such screen: the installer will ask itself
            }
            return;
        }
        ProgressDialog progress = new ProgressDialog(act, ProgressDialog.THEME_DEVICE_DEFAULT_DARK);
        progress.setMessage(Tr.t("Téléchargement de la mise à jour…"));
        progress.setProgressStyle(ProgressDialog.STYLE_HORIZONTAL);
        progress.setCancelable(false);
        progress.show();
        Api.run(() -> {
            try {
                return fetch(act, progress);
            } catch (IOException e) {
                throw new Api.Error(0, Tr.t("Échec du téléchargement : ") + e.getMessage());
            }
        }, apk -> {
            progress.dismiss();
            Uri uri = FileProvider.getUriForFile(act, act.getPackageName() + ".files", apk);
            Intent install = new Intent(Intent.ACTION_VIEW);
            install.setDataAndType(uri, "application/vnd.android.package-archive");
            install.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
            try {
                act.startActivity(install);
            } catch (Exception e) {
                Ui.toast(act, Tr.t("Impossible d'ouvrir l'installateur d'Android."));
            }
        }, e -> {
            progress.dismiss();
            Ui.toast(act, e.getMessage());
        });
    }

    /** Downloads /apps/tv into the cache (the folder the FileProvider shares with the installer). */
    private static File fetch(Activity act, ProgressDialog progress) throws IOException, Api.Error {
        File dir = new File(act.getCacheDir(), "updates");
        dir.mkdirs();
        File apk = new File(dir, "noxa-tv.apk");
        URL from = new URL(Api.url("/apps/tv"));
        HttpURLConnection c = (HttpURLConnection) from.openConnection();
        c.setRequestProperty("User-Agent", Api.VERSION_HEADER);
        c.setConnectTimeout(15000);
        c.setReadTimeout(60000);
        int code = c.getResponseCode();
        if (code / 100 == 3) { // the server redirects to GitHub until it has its own copy (http -> https: not followed by Android)
            String loc = c.getHeaderField("Location");
            c.disconnect();
            c = (HttpURLConnection) new URL(from, loc).openConnection();
            c.setConnectTimeout(15000);
            c.setReadTimeout(60000);
            code = c.getResponseCode();
        }
        try {
            if (code != 200) throw new Api.Error(code, Tr.t("Échec du téléchargement (HTTP ") + code + ")");
            long total = c.getContentLengthLong();
            try (InputStream in = c.getInputStream(); OutputStream out = new FileOutputStream(apk)) {
                byte[] buf = new byte[65536];
                long got = 0;
                int n;
                while ((n = in.read(buf)) > 0) {
                    out.write(buf, 0, n);
                    got += n;
                    if (total > 0) {
                        final int pct = (int) (got * 100 / total);
                        Api.MAIN.post(() -> progress.setProgress(pct));
                    }
                }
            }
        } finally {
            c.disconnect();
        }
        return apk;
    }
}
