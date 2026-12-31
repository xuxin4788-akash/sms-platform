"""Public APK metadata and native bridge contracts, without an Android SDK."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

with patch.dict(os.environ, APP_ENVIRONMENT='test'):
    from tests.voice_test_util import A

MOBILE = Path(__file__).resolve().parents[1] / 'mobile'
APP = MOBILE / 'android/app'
JAVA = APP / 'src/main/java/com/smsmarketing/app'
ANDROID = '{http://schemas.android.com/apk/res/android}'


class AndroidVersion(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        for key in ('VERSION_CODE', 'VERSION_NAME', 'DOWNLOAD_URL'):
            os.environ.pop('ANDROID_APP_' + key, None)

    def version(self):
        with patch.object(A, 'get_db', side_effect=AssertionError('unexpected database access')):
            response = A.app.test_client().get('/api/app/android-version')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.cache_control.no_cache)
        return response.json

    def test_public_default(self):
        self.assertEqual(self.version(), dict(
            version_code=2, version_name='1.1',
            download_url='https://github.com/xuxin4788-akash/sms-platform/releases/latest/download/sms-marketing-android.apk',
            release_notes_es='Cámara en /empleado, modo horizontal, pantalla completa y descarga de archivos.',
            release_notes_zh='支持 /empleado 实拍相机、横屏切换、报表全屏与原生文件导出保存。'))

    def test_override_and_invalid_codes(self):
        os.environ.update(ANDROID_APP_VERSION_CODE='3', ANDROID_APP_VERSION_NAME='1.2',
                          ANDROID_APP_DOWNLOAD_URL='https://pagoserve.com/app.apk')
        data = self.version()
        self.assertEqual((data['version_code'], data['version_name'], data['download_url']),
                         (3, '1.2', 'https://pagoserve.com/app.apk'))
        for value in ('', '-1', '0', '2.5', 'invalid', '2147483648'):
            os.environ['ANDROID_APP_VERSION_CODE'] = value
            self.assertEqual(self.version()['version_code'], 2)

    def check_manifest(self, path):
        root = ET.parse(path).getroot()
        permissions = [p.get(ANDROID+'name') for p in root.findall('uses-permission')]
        self.assertEqual(permissions.count('android.permission.CAMERA'), 1)
        for name in ('RECORD_AUDIO', 'MODIFY_AUDIO_SETTINGS'):
            self.assertNotIn('android.permission.' + name, permissions)
        camera = [f.get(ANDROID+'required') for f in root.findall('uses-feature')
                  if f.get(ANDROID+'name') == 'android.hardware.camera']
        self.assertEqual(camera, ['false'])

    def test_patch_after_sync(self):
        self.check_manifest(APP / 'src/main/AndroidManifest.xml')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'android/app/src/main/AndroidManifest.xml'
            manifest.parent.mkdir(parents=True)
            manifest.write_text('<manifest xmlns:android="http://schemas.android.com/apk/res/android">'
                                '<application /></manifest>')
            script = root / 'scripts/patch-android.py'
            script.parent.mkdir()
            shutil.copyfile(MOBILE / 'scripts/patch-android.py', script)
            (root / 'capacitor.config.json').write_text('{"server":{"url":"https://pagoserve.com"}}')
            subprocess.check_output([sys.executable, script])
            first = manifest.read_bytes()
            subprocess.check_output([sys.executable, script])
            self.assertEqual(first, manifest.read_bytes())
            self.check_manifest(manifest)

    def test_native_contract(self):
        gradle = (APP / 'build.gradle').read_text()
        self.assertRegex(gradle, r'\bversionCode\s+2\b')
        self.assertIn('versionName "1.1"', gradle)
        activity = (JAVA / 'MainActivity.java').read_text()
        self.assertLess(activity.index('super.onCreate('), activity.index('setWebChromeClient('))
        for token in ('new BridgeWebChromeClient(bridge)', 'onPermissionRequest(', 'request.getOrigin()',
                      '"https".equalsIgnoreCase', '"pagoserve.com".equalsIgnoreCase', 'getPort() == 443',
                      'getRawUserInfo()', 'BuildConfig.DEBUG', 'bridge.getServerUrl()', 'request.deny()',
                      'Manifest.permission.CAMERA', 'ActivityCompat.requestPermissions(', 'onDestroy()',
                      'super.onRequestPermissionsResult(', 'onPermissionRequestCanceled('):
            self.assertIn(token, activity)
        self.assertEqual(activity.count('.grant('), 1)
        self.assertIn('request.grant(new String[]{PermissionRequest.RESOURCE_VIDEO_CAPTURE})', activity)
        self.assertNotIn('AUDIO', activity)
        plugin = (JAVA / 'AppShellPlugin.java').read_text()
        for method in ('getAppVersion', 'openExternalUrl'):
            self.assertRegex(plugin, r'@PluginMethod\s+public void ' + method + r'\(PluginCall call\)')
        for token in ('getPackageInfo(', 'getLongVersionCode()', 'BuildConfig.VERSION_CODE',
                      'BuildConfig.VERSION_NAME', 'getUserInfo()', 'Intent.ACTION_VIEW',
                      'Intent.FLAG_ACTIVITY_NEW_TASK', 'URL no permitida'):
            self.assertIn(token, plugin)
        for host in ('github.com', 'objects.githubusercontent.com', 'pagoserve.com'):
            self.assertIn(f'"{host}".equalsIgnoreCase(host)', plugin)
