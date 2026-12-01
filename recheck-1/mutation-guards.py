from pathlib import Path
import json
import os
import subprocess
import time

out=Path(__file__).parent
repo=Path('/home/node/local/git/msgboard-outside-agent-mutations')
api='tests/test_channel_participation.py::test_candidates_include_readable_nonmembers_and_mentions_notify'
guest='tests/test_channel_participation.py::test_candidates_preserve_private_dm_and_guest_directory_boundaries'
browser='tests/test_myagents.py::test_myagents_suggestions_labels_and_recipient_highlights'
cases=[
 ('owner-eligibility','store.py','        if not _owner_allows_role(row):\n            continue\n','',api),
 ('server-member-order','store.py','not x["member"], ','',api),
 ('guest-owner-privacy','store.py','item = principal_json(conn, row, visible)','item = principal_json(conn, row)',guest),
 ('client-member-order','dashboard.html','Number(b[1].member) - Number(a[1].member) || ','',browser),
 ('marker-shrink','dashboard.html','.mention-away { flex:none; }','.mention-away { flex:1; }',browser),
 ('bare-outsiders','dashboard.html','(p.member || q) && insertName(p)','true && insertName(p)',browser),
 ('ambiguous-name','dashboard.html','const ambiguous = displayCounts.get(nameOf(p).toLowerCase()) > 1;','const ambiguous = false;',browser),
 ('exact-outside-slot','dashboard.html','if (exactOutside && !shown.includes(exactOutside) && slots) shown = rest.slice(0, slots - 1).concat([exactOutside]);','',browser),
]
env=dict(os.environ,PYTHONPATH=str(repo/'src'),PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH='/opt/pw-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell')
results=[]
for name,file,old,new,test in cases:
    path=repo/'src/msgboard'/file
    original=path.read_text();assert original.count(old)==1,(name,original.count(old))
    start=time.monotonic()
    try:
        path.write_text(original.replace(old,new))
        with (out/f'guard-{name}.log').open('w') as log:
            r=subprocess.run(['/home/node/local/envs/msgboard-outside-agent-mentions/bin/python','-m','pytest','-q',test],cwd=repo,env=env,stdout=log,stderr=subprocess.STDOUT)
        result={'guard':name,'returncode':r.returncode,'seconds':time.monotonic()-start,'caught':r.returncode==1}
        results.append(result);(out/'guards.json').write_text(json.dumps(results,indent=2)+'\n');print(result,flush=True)
        assert result['caught'],result
    finally:
        path.write_text(original)
