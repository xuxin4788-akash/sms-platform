package com.smsmarketing.app;

import android.app.Activity;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.provider.MediaStore;
import android.util.Base64;
import android.view.Window;

import androidx.core.content.FileProvider;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowInsetsControllerCompat;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URI;
import java.util.HashMap;
import java.util.Map;
import java.util.UUID;

/**
 * Screen orientation, immersive fullscreen and file export for the WebView.
 *
 * Android WebView ignores {@code <a download href="blob:...">}, so web exports
 * stream the file here in base64 chunks; it is saved to Downloads (Android 10+)
 * or handed to the share sheet on older devices.
 */
@CapacitorPlugin(name = "AppShell")
public class AppShellPlugin extends Plugin {

    private static final long MAX_EXPORT_BYTES = 200L * 1024 * 1024;

    private static final class Pending {
        File file;
        OutputStream out;
        String name;
        String mime;
        long size;
    }

    private final Map<String, Pending> pending = new HashMap<>();

    @PluginMethod
    public void getAppVersion(PluginCall call) {
        String packageName = getContext().getPackageName();
        int code = BuildConfig.VERSION_CODE;
        String name = BuildConfig.VERSION_NAME;
        try {
            PackageInfo info = getContext().getPackageManager().getPackageInfo(packageName, 0);
            code = Build.VERSION.SDK_INT >= 28 ? (int) info.getLongVersionCode() : info.versionCode;
            if (info.versionName != null) name = info.versionName;
        } catch (PackageManager.NameNotFoundException ignored) {
            // Keep the build metadata if PackageManager cannot resolve this package.
        }
        JSObject result = new JSObject();
        result.put("packageName", packageName);
        result.put("versionCode", code);
        result.put("versionName", name);
        call.resolve(result);
    }

    @PluginMethod
    public void openExternalUrl(PluginCall call) {
        String url = call.getString("url", "").trim();
        Uri uri = Uri.parse(url);
        // Android Uri tolerates malformed authorities. Require both parsers to agree.
        try {
            URI parsed = URI.create(url);
            String host = parsed.getHost();
            if (url.isEmpty() || !"https".equalsIgnoreCase(uri.getScheme())
                    || parsed.getRawUserInfo() != null || uri.getUserInfo() != null
                    || host == null || !host.equalsIgnoreCase(uri.getHost()) || parsed.getPort() > 65535
                    || !("github.com".equalsIgnoreCase(host)
                        || "objects.githubusercontent.com".equalsIgnoreCase(host)
                        || "pagoserve.com".equalsIgnoreCase(host))) {
                call.reject("URL no permitida");
                return;
            }
        } catch (IllegalArgumentException invalid) {
            call.reject("URL no permitida");
            return;
        }
        try {
            Intent intent = new Intent(Intent.ACTION_VIEW, uri);
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            getContext().startActivity(intent);
        } catch (android.content.ActivityNotFoundException | SecurityException unavailable) {
            call.reject("No se pudo abrir el enlace");
            return;
        }
        JSObject result = new JSObject();
        result.put("opened", true);
        call.resolve(result);
    }

    @PluginMethod
    public void setOrientation(PluginCall call) {
        String mode = call.getString("mode", "auto");
        final int value;
        if ("landscape".equals(mode)) value = ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE;
        else if ("portrait".equals(mode)) value = ActivityInfo.SCREEN_ORIENTATION_SENSOR_PORTRAIT;
        else { mode = "auto"; value = ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED; }
        final String applied = mode;
        Activity activity = getActivity();
        if (activity == null) { call.reject("activity unavailable"); return; }
        activity.runOnUiThread(() -> {
            activity.setRequestedOrientation(value);
            JSObject ret = new JSObject();
            ret.put("mode", applied);
            call.resolve(ret);
        });
    }

    @PluginMethod
    public void setImmersive(PluginCall call) {
        boolean enabled = Boolean.TRUE.equals(call.getBoolean("enabled", false));
        Activity activity = getActivity();
        if (activity == null) { call.reject("activity unavailable"); return; }
        activity.runOnUiThread(() -> {
            Window window = activity.getWindow();
            WindowInsetsControllerCompat controller = WindowCompat.getInsetsController(window, window.getDecorView());
            if (enabled) {
                controller.setSystemBarsBehavior(WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                controller.hide(WindowInsetsCompat.Type.systemBars());
            } else {
                controller.show(WindowInsetsCompat.Type.systemBars());
            }
            JSObject ret = new JSObject();
            ret.put("enabled", enabled);
            call.resolve(ret);
        });
    }

    private static String safeName(String raw) {
        String name = raw == null ? "" : raw.replaceAll("[^A-Za-z0-9._\\-]", "_");
        name = name.replaceAll("^[._]+", "");
        if (name.isEmpty()) name = "export";
        if (name.length() > 120) name = name.substring(name.length() - 120);
        return name;
    }

    @PluginMethod
    public void fileBegin(PluginCall call) {
        try {
            File dir = new File(getContext().getCacheDir(), "exports");
            if (!dir.exists() && !dir.mkdirs()) throw new Exception("cache unavailable");
            Pending p = new Pending();
            p.name = safeName(call.getString("name", "export"));
            String mime = call.getString("mime", "");
            p.mime = mime == null || mime.isEmpty() ? "application/octet-stream" : mime;
            String id = UUID.randomUUID().toString();
            p.file = new File(dir, id + "-" + p.name);
            p.out = new FileOutputStream(p.file);
            synchronized (pending) { pending.put(id, p); }
            JSObject ret = new JSObject();
            ret.put("id", id);
            call.resolve(ret);
        } catch (Exception e) {
            call.reject("No se pudo preparar el archivo: " + e.getMessage());
        }
    }

    @PluginMethod
    public void fileAppend(PluginCall call) {
        Pending p;
        synchronized (pending) { p = pending.get(call.getString("id", "")); }
        if (p == null) { call.reject("export not found"); return; }
        try {
            byte[] bytes = Base64.decode(call.getString("data", ""), Base64.DEFAULT);
            p.size += bytes.length;
            if (p.size > MAX_EXPORT_BYTES) throw new Exception("archivo demasiado grande");
            p.out.write(bytes);
            call.resolve();
        } catch (Exception e) {
            discard(call.getString("id", ""));
            call.reject("No se pudo escribir el archivo: " + e.getMessage());
        }
    }

    @PluginMethod
    public void fileAbort(PluginCall call) {
        discard(call.getString("id", ""));
        call.resolve();
    }

    @PluginMethod
    public void fileFinish(PluginCall call) {
        String id = call.getString("id", "");
        Pending p;
        synchronized (pending) { p = pending.remove(id); }
        if (p == null) { call.reject("export not found"); return; }
        try {
            p.out.close();
            JSObject ret = new JSObject();
            ret.put("name", p.name);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                ContentResolver resolver = getContext().getContentResolver();
                ContentValues values = new ContentValues();
                values.put(MediaStore.MediaColumns.DISPLAY_NAME, p.name);
                values.put(MediaStore.MediaColumns.MIME_TYPE, p.mime);
                values.put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS);
                values.put(MediaStore.MediaColumns.IS_PENDING, 1);
                Uri uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
                if (uri == null) throw new Exception("Downloads unavailable");
                try (InputStream in = new FileInputStream(p.file); OutputStream out = resolver.openOutputStream(uri)) {
                    if (out == null) throw new Exception("Downloads unavailable");
                    byte[] buf = new byte[64 * 1024];
                    int n;
                    while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
                } catch (Exception e) {
                    resolver.delete(uri, null, null);
                    throw e;
                }
                values.clear();
                values.put(MediaStore.MediaColumns.IS_PENDING, 0);
                resolver.update(uri, values, null, null);
                //noinspection ResultOfMethodCallIgnored
                p.file.delete();
                ret.put("saved", true);
                ret.put("location", Environment.DIRECTORY_DOWNLOADS + "/" + p.name);
            } else {
                // Android 9 and older: no scoped Downloads API without storage permission.
                Uri uri = FileProvider.getUriForFile(getContext(), getContext().getPackageName() + ".fileprovider", p.file);
                Intent send = new Intent(Intent.ACTION_SEND);
                send.setType(p.mime);
                send.putExtra(Intent.EXTRA_STREAM, uri);
                send.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                Intent chooser = Intent.createChooser(send, p.name);
                chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                getContext().startActivity(chooser);
                ret.put("saved", false);
                ret.put("shared", true);
            }
            call.resolve(ret);
        } catch (Exception e) {
            //noinspection ResultOfMethodCallIgnored
            p.file.delete();
            call.reject("No se pudo guardar el archivo: " + e.getMessage());
        }
    }

    private void discard(String id) {
        Pending p;
        synchronized (pending) { p = pending.remove(id); }
        if (p == null) return;
        try { p.out.close(); } catch (Exception ignored) {}
        //noinspection ResultOfMethodCallIgnored
        p.file.delete();
    }
}
