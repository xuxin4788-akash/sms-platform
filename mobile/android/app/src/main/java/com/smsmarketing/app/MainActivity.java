package com.smsmarketing.app;

import android.Manifest;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Bundle;
import android.webkit.PermissionRequest;

import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import com.getcapacitor.BridgeActivity;
import com.getcapacitor.BridgeWebChromeClient;

import java.net.URI;
import java.util.Arrays;

public class MainActivity extends BridgeActivity {
    private static final int REQ_CAMERA_PERMISSION = 0x5343;
    private PermissionRequest pendingCameraRequest;
    private boolean cameraPromptOpen;

    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(FloatingBubblePlugin.class);
        registerPlugin(AppShellPlugin.class);
        super.onCreate(savedInstanceState);
        bridge.getWebView().setWebChromeClient(new BridgeWebChromeClient(bridge) {
            @Override
            public void onPermissionRequest(PermissionRequest request) {
                runOnUiThread(() -> requestCamera(request));
            }

            @Override
            public void onPermissionRequestCanceled(PermissionRequest request) {
                if (pendingCameraRequest == request) pendingCameraRequest = null;
            }
        });
        FloatingBubbleService.startIfEnabled(getApplicationContext());
    }

    private static int effectivePort(URI url) {
        if (url.getPort() != -1) return url.getPort();
        return "https".equalsIgnoreCase(url.getScheme()) ? 443 : 80;
    }

    private boolean trustedCameraOrigin(Uri origin) {
        if (origin == null) return false;
        try {
            URI url = URI.create(origin.toString());
            String host = url.getHost();
            if (host == null || url.getRawUserInfo() != null || url.getScheme() == null) return false;
            if ("https".equalsIgnoreCase(url.getScheme()) && "pagoserve.com".equalsIgnoreCase(host)
                    && (url.getPort() == -1 || url.getPort() == 443)) return true;
            if (!BuildConfig.DEBUG || bridge.getServerUrl() == null) return false;
            URI server = URI.create(bridge.getServerUrl());
            return server.getRawUserInfo() == null && host.equalsIgnoreCase(server.getHost())
                    && url.getScheme().equalsIgnoreCase(server.getScheme())
                    && effectivePort(url) == effectivePort(server);
        } catch (IllegalArgumentException invalid) {
            return false;
        }
    }

    private void requestCamera(PermissionRequest request) {
        if (!trustedCameraOrigin(request.getOrigin()) || request.getResources() == null
                || !Arrays.asList(request.getResources()).contains(PermissionRequest.RESOURCE_VIDEO_CAPTURE)) {
            request.deny();
            return;
        }
        finishCameraRequest(false);
        pendingCameraRequest = request;
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            finishCameraRequest(true);
        } else if (!cameraPromptOpen) {
            // A replacement WebView request can share the outstanding system prompt.
            cameraPromptOpen = true;
            ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.CAMERA}, REQ_CAMERA_PERMISSION);
        }
    }

    private void finishCameraRequest(boolean granted) {
        PermissionRequest request = pendingCameraRequest;
        pendingCameraRequest = null;
        if (request == null) return;
        if (granted) request.grant(new String[]{PermissionRequest.RESOURCE_VIDEO_CAPTURE});
        else request.deny();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        if (requestCode != REQ_CAMERA_PERMISSION) {
            super.onRequestPermissionsResult(requestCode, permissions, grantResults);
            return;
        }
        cameraPromptOpen = false;
        finishCameraRequest(permissions.length == 1 && Manifest.permission.CAMERA.equals(permissions[0])
                && grantResults.length == 1 && grantResults[0] == PackageManager.PERMISSION_GRANTED);
    }

    @Override
    public void onDestroy() {
        finishCameraRequest(false);
        super.onDestroy();
    }

    @Override
    public void onResume() {
        super.onResume();
        FloatingBubbleService.startIfEnabled(getApplicationContext());
    }
}
