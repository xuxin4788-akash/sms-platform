"""Run with PYTHONPATH=.:tests and Docker on Linux. No production requests."""
import http.client
import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from werkzeug.serving import make_server
import voice_test_util as fixture


def main():
    os.environ["APP_ENVIRONMENT"] = "test"
    a = fixture.setup_db()
    with a.app.app_context():
        db = a.get_db()
        team = db.execute("INSERT INTO users(username,role,password_hash) VALUES('testboss','team_admin','x') RETURNING id").fetchone()['id']
        db.execute("INSERT INTO users(username,role,team_creator_id,password_hash) VALUES('testworker','team_member',?,?)",
                   (team, a.hash_password('fixture-password')))
        db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                   (team,team,json.dumps({'work_watch':True})))
        db.commit()
    server = make_server('127.0.0.1', 0, a.app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    name = 'home-limit-' + uuid.uuid4().hex[:12]
    root = Path(__file__).resolve().parents[1]
    conf = (root/'nginx/templates/default.conf.template').read_text()
    conf = conf.replace('server app:5000;', f'server 127.0.0.1:{server.server_port};')
    conf = conf[:conf.index('# HTTP (port 80)')] + conf[conf.index('# HTTPS (port 443)'):]
    conf = conf.replace('listen 443 ssl;', f'listen 127.0.0.1:{port} ssl;')
    # Shape only test responses to hold 10 active downloads reliably.
    conf = conf.replace('location = /home {', 'location = /home { limit_rate 2k;')
    held = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t/'default.conf').write_text(conf.replace('${DOMAIN}', 'pagoserve.com'))
            subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1',
                            '-subj','/CN=localhost','-addext','subjectAltName=IP:127.0.0.1',
                            '-keyout',str(t/'privkey.pem'),'-out',str(t/'fullchain.pem')],
                           check=True,stderr=subprocess.DEVNULL)
            ctx = ssl.create_default_context(cafile=str(t/'fullchain.pem'))
            subprocess.run(['docker','run','--rm','-d','--network','host','--name',name,
                            '-v',f'{t}:/etc/letsencrypt/live/pagoserve.com:ro',
                            '-v',f'{t}/default.conf:/etc/nginx/conf.d/default.conf:ro',
                            '-v',f'{root}/static/pagoserve:/app/static/pagoserve:ro',
                            'nginx:alpine'],check=True)
            cookie = ''
            def call(path, expected=200, post=None, hold=False):
                nonlocal cookie
                c = http.client.HTTPSConnection('127.0.0.1', port, context=ctx, timeout=4)
                c.request('GET' if post is None else 'POST',path,
                          None if post is None else json.dumps(post),
                          {'Host':'pagoserve.com','Cookie':cookie,'Content-Type':'application/json'})
                res = c.getresponse()
                assert res.status == expected, (path,res.status)
                if hold:
                    held.append((c,res))
                    return
                if res.getheader('Set-Cookie'):
                    cookie=res.getheader('Set-Cookie').split(';')[0]
                if expected==302:
                    assert res.getheader('Location').endswith('/home?probe=1')
                body=res.read()
                c.close()
                return body
            for i in range(80):
                try:
                    call('/?probe=1',302)
                    break
                except ConnectionRefusedError:
                    time.sleep(.1)
            for i in range(10):
                call('/home?key='+str(i),hold=True)
            assert b'ocupada' in call('/home',429)
            for path in ('/', '/home/', '/static/pagoserve/home.html'):
                call(path+'?probe=1',302)
            for path in ('/privacy','/contact','/terms','/acceptable-use','/static/pagoserve/portal.css'):
                call(path)
            for path in ('/login','/panel'):
                assert b'js/app.js' in call(path)
            call('/api/contacts',401)
            call('/api/auth/login',post={'username':'testworker','password':'fixture-password'})
            call('/api/auth/me')
            call('/api/contacts',403)
            call('/api/work/shift',post={'phase':'working'})
            call('/api/work/pulse',post={})
            call('/api/contacts')
            call('/home?retry=1',429)
            held[0][1].close()
            held[0][0].close()
            time.sleep(1.5)
            call('/home',hold=True)
            call('/home',429)
            call('/api/auth/me')
            print('PASS: 10 active, 11th refused, employee login/session/heartbeat/contacts OK, release and re-admit OK')
    finally:
        for c,res in held:
            res.close()
            c.close()
        subprocess.run(['docker','stop','-t','1',name],check=False)
        server.shutdown()
        server.server_close()
        fixture.teardown_db()


if __name__ == '__main__':
    main()
