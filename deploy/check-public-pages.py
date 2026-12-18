"""Browser check against an isolated Nginx container, with no outbound requests."""
from playwright.sync_api import sync_playwright
import sys

host='https://127.0.0.1:'+str(int(sys.argv[1]))
paths=['/home','/privacy','/terms','/contact','/acceptable-use']
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path='/usr/bin/chromium')
    p=browser.new_page(ignore_https_errors=True)
    failures=[]
    p.on('pageerror',lambda e:failures.append(str(e)))
    def handle(route):
        if route.request.url.startswith(host+'/'):
            route.continue_()
        else:
            failures.append("external request")
            route.abort()
    p.route('**/*',handle)
    p.add_init_script("localStorage.setItem('panel.language','zh')")
    for width in (320,390,900,1440):
        p.set_viewport_size(dict(width=width,height=1024))
        anchors=set()
        links=set()
        for path in paths:
            assert p.goto(host+path).status==200
            assert p.locator('html').get_attribute('lang')==('es' if path=='/home' else 'es-MX')
            assert p.locator('h1').count()==1
            assert p.locator('form,input,select,.login,.language-picker').count()==0
            assert p.evaluate('document.documentElement.scrollWidth')<=width
            assert p.evaluate('document.querySelector("header").offsetHeight')>30
            txt=p.locator('body').inner_text().lower()
            assert not any(k in txt for k in ('borrador','vista previa','acceso interno','iniciar sesión','preliminar')),path
            if path=='/contact':
                assert p.locator('a[href^="mailto:antonio@rileciones.com?subject="]').count()==5
            if path=='/home':
                assert all(k in txt for k in ('méxico','perú','argentina','cobranza'))
            anchors.add(path)
            anchors.update(path+'#'+i for i in p.locator('[id]').evaluate_all('els=>els.map(e=>e.id)'))
            links.update(a for a in p.locator('a').evaluate_all('els=>els.map(e=>e.getAttribute("href"))') if not a.startswith('mailto:'))
        assert not links-anchors,links-anchors
        print(width,'5 pages and',len(links),'links OK')
    p.route(host+'/login*',lambda r:r.fulfill(content_type='text/html',body='saved panel'))
    p.goto(host+'/home?src=test#/agent-report',wait_until='commit')
    p.wait_for_url(host+'/login?src=test#/agent-report',timeout=5000)
    assert not failures,failures
    browser.close()
