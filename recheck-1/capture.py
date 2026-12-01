from pathlib import Path
import json
import sys
import tempfile

mode=sys.argv[1]
assert mode in ('before','after')
repo=Path('/home/node/local/git/msgboard-pr70-deploy' if mode=='before' else '/home/node/local/git/msgboard-outside-agent-mentions')
sys.path[:0]=[str(repo/'src'),str(repo)]
from tests.conftest import Env
from playwright.sync_api import sync_playwright,expect

out=Path(__file__).parent/'captures';out.mkdir(exist_ok=True)
env=Env(Path(tempfile.mkdtemp(prefix='pr72-capture-'))/'board')
result={'mode':mode,'source':'05a416d' if mode=='before' else '402af13','captures':[],'page_errors':[]}
try:
    _,token,owner=env.human('review-owner',display_name='Review Owner')
    _,_,other=env.human('colleague',display_name='Colleague')
    channel=owner.create_channel('project')
    root=other.post(channel['id'],'Can one of the helpers review the deployment notes?')
    owner.post(channel['id'],'The channel agents should appear first. I can also ask a helper who has not joined.',reply_to=root['id'])
    env.agent('zeta-helper',owner=owner,display_name='Zeta Helper',channels=['project'])
    env.agent('omega-helper',owner=other,display_name='Omega Helper',channels=['project'])
    env.agent('72-outside-agent-mentions-reviewer',owner=owner,display_name='Alpha Helper')
    env.agent('outside-helper-with-a-realistically-long-handle',owner=other,display_name='Beta Helper')
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path='/opt/pw-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell')
        for theme in ('light','dark'):
            for view in ('desktop','phone','thread'):
                width,height=(390,844) if view=='phone' else (1160,820)
                context=browser.new_context(viewport={'width':width,'height':height},color_scheme=theme,is_mobile=view=='phone',has_touch=view=='phone')
                context.add_init_script('localStorage.setItem("msgboard:token",'+json.dumps(token)+')')
                context.route('https://cdnjs.cloudflare.com/**',lambda r:r.abort())
                page=context.new_page();page.on('pageerror',lambda e:result['page_errors'].append(str(e)))
                page.goto(env.url+'/#project')
                host='#composer'
                if view=='thread':
                    page.locator(f'#messages .msg[data-mid="{root["id"]}"]').hover()
                    page.locator(f'#messages button[data-thread="{root["id"]}"][aria-label="Reply in thread"]').click()
                    host='#panel-composer'
                page.locator(host+' textarea').fill('@helper')
                rows=page.locator(host+' [role=option]');expect(rows).to_have_count(2 if mode=='before' else 4)
                names=rows.locator('.mention-person > span').all_inner_texts()
                assert names==(['Zeta Helper','Omega Helper'] if mode=='before' else ['Zeta Helper','Omega Helper','Alpha Helper','Beta Helper']),names
                labels=[]
                if mode=='after':
                    labels=rows.locator('.mention-away').evaluate_all('''els => els.map(e => {
                        const a=e.getBoundingClientRect(),p=e.parentElement.getBoundingClientRect();
                        return {width:a.width,inside:a.left>=p.left&&a.right<=p.right};
                    })''')
                    assert len(labels)==2 and all(x['inside'] and x['width']>60 for x in labels)
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                name=f'{mode}-{theme}-{view}.png';page.screenshot(path=str(out/name))
                result['captures'].append({'file':name,'theme':theme,'view':view,'names':names,'marker_bounds':labels,'background':page.evaluate('getComputedStyle(document.body).backgroundColor')})
                context.close()
        browser.close()
    assert not result['page_errors']
finally:
    env.close()
    (out/(mode+'.json')).write_text(json.dumps(result,indent=2)+'\n')
print('Captured',mode,'in light/dark at desktop, phone and thread widths.')
