"""Optional actual UI smoke test (synthetic files only). Run with Playwright installed."""
import json,os,sys,tempfile,threading
from pathlib import Path
from playwright.sync_api import sync_playwright,expect
from media_studio import create_server
def main():
 with tempfile.TemporaryDirectory() as td:
  temp=Path(td);root=temp/'source';root.mkdir();(root/'a.txt').write_text('Synthetic duplicate');(root/'b.txt').write_text('Synthetic duplicate')
  dest=temp/'archive';dest.mkdir();server=create_server();thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
  url=f'http://127.0.0.1:{server.server_port}/#{server.token}'
  try:
   with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=os.getenv('CHROMIUM') or None,args=['--no-sandbox','--disable-dev-shm-usage'])
    ctx=browser.new_context(viewport={'width':1366,'height':1000},accept_downloads=True);p=ctx.new_page();p.set_default_timeout(10000);errors=[];external=[];p.on('pageerror',lambda e:errors.append(str(e)));p.on('request',lambda r:external.append(r.url) if not r.url.startswith(f'http://127.0.0.1:{server.server_port}/') and not r.url.startswith('blob:') else None)
    p.goto(url);expect(p.locator('#metric-files')).to_have_text('0')
    p.locator('#root').fill(str(root));p.locator('#authorized').check();p.locator('#scan').click();expect(p.locator('#metric-files')).to_have_text('2')
    p.get_by_role('button',name='a.txt',exact=True).click();p.locator('#preview-file').click();expect(p.locator('#preview-content')).to_contain_text('Synthetic duplicate')
    p.locator('#star-file').click();expect(p.locator('#star-file')).to_contain_text('★')
    p.locator('[data-tab=duplicates]').click();p.on('dialog',lambda dialog:dialog.accept());p.locator('#find-dupes').click();expect(p.locator('#dupe-info')).to_contain_text('Групп 1')
    p.get_by_role('button',name='Выбрать копии (без удаления)').click();expect(p.locator('#metric-selected')).to_have_text('1')
    p.locator('[data-tab=organizer]').click();p.locator('#plan').click();expect(p.locator('#plan-list tr')).to_have_count(1);assert (root/'b.txt').exists()
    p.locator('#execute').click();expect(p.locator('#operation-report')).to_contain_text('"status": "moved"');expect(p.locator('#metric-files')).to_have_text('2')
    expect(p.locator('#operations option')).to_have_count(2);p.locator('#operations').select_option(index=1);p.locator('#inspect').click();expect(p.locator('#undo')).to_be_enabled();p.locator('#undo').click();expect(p.locator('#operation-report')).to_contain_text('"status": "restored"');assert (root/'b.txt').exists()
    p.locator('[data-tab=library]').click();p.locator('#select-filter').click();expect(p.locator('#metric-selected')).to_have_text('2')
    p.locator('[data-tab=archive]').click();p.locator('#manifest').click();expect(p.locator('#archive-info')).to_contain_text('2 файлов')
    with p.expect_download() as downloaded:p.locator('#download-manifest').click()
    data=json.loads(Path(downloaded.value.path()).read_text());assert len(data['files'])==2
    p.locator('#verify').click();expect(p.locator('#status')).to_contain_text('Совпадает: 2')
    p.locator('#destination').fill(str(dest));p.locator('#copy-archive').click();expect(p.locator('#status')).to_contain_text('2 проверенных файлов');assert (dest/'a.txt').read_text()=='Synthetic duplicate' and (root/'a.txt').exists()
    p.locator('[data-tab=library]').click()
    if os.getenv('MEDIA_STUDIO_SCREENSHOT'):
      p.locator('#root').fill('Демонстрационная папка · тестовые файлы')
      p.screenshot(path=os.getenv('MEDIA_STUDIO_SCREENSHOT'),full_page=False)
    for width in (1366,390,320):
      p.set_viewport_size({'width':width,'height':900})
      for tab in ('library','duplicates','archive'):
       p.locator('[data-tab='+tab+']').click();assert p.evaluate('document.documentElement.scrollWidth <= innerWidth+1'),(width,tab)
    assert not errors,errors;assert not external,external
    browser.close();print('PASS: local UI, scan, preview, duplicate, move/undo, manifest/copy, mobile layouts, no external requests.')
  finally:server.shutdown();server.server_close();thread.join()
if __name__=='__main__':main()
