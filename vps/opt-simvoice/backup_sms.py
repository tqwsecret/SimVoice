#!/usr/bin/env python3
"""Private, consistent backup of the added SMS service. Existing Asterisk backup is separate."""
import argparse,datetime,hashlib,json,os,pathlib,sqlite3,tarfile,tempfile
from site_config import SITE
p=argparse.ArgumentParser();p.add_argument('output');args=p.parse_args()
out=pathlib.Path(args.output)
if out.exists(): raise SystemExit('Refusing to overwrite existing backup')
os.umask(0o077)
with tempfile.TemporaryDirectory(prefix='simvoice-sms-backup-') as tmp:
    snap=pathlib.Path(tmp)/'sms.sqlite3'
    with sqlite3.connect('file:/var/lib/simvoice/sms.sqlite3?mode=ro',uri=True) as source, sqlite3.connect(snap) as dest:
        source.backup(dest)
        assert dest.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
    metadata=pathlib.Path(tmp)/'metadata.json'
    metadata.write_text(json.dumps({'created_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'scope':'SMS API only; includes credentials and TLS private keys','restore':'Inspect paths and platform first; never extract over a live service automatically.'}))
    with tarfile.open(out,'w:gz') as archive:
        archive.add(snap,arcname='var/lib/simvoice/sms.sqlite3')
        archive.add(metadata,arcname='metadata.json')
        for name in ('etc/simvoice.env','etc/systemd/system/simvoice.service','opt/simvoice','etc/letsencrypt',SITE['nginx_extension_conf']):
            archive.add('/'+name,arcname=name)
out.chmod(0o600)
pathlib.Path(str(out)+'.sha256').write_text(hashlib.sha256(out.read_bytes()).hexdigest()+'  '+out.name+'\n')
print('Private SMS backup created:',out)
