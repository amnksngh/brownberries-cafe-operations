"""Consistent SQLite and upload backup; credentials come from the EC2 role."""
import datetime
import hashlib
import shutil
import json
import sqlite3
import subprocess
import tarfile
import tempfile
from pathlib import Path

instance = Path('/srv/brownberries/production-instance')
uploads = Path('/srv/brownberries/app/static/uploads')
bucket = 's3://brownberries-backups-774770453295-sydney/daily/'
stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
with tempfile.TemporaryDirectory(prefix='brownberries-backup-') as folder:
    root = Path(folder)
    database = root / 'brownberries.db'
    source = sqlite3.connect(f'file:{instance / "brownberries.db"}?mode=ro', uri=True)
    target = sqlite3.connect(database)
    source.backup(target)
    if target.execute('pragma integrity_check').fetchone()[0] != 'ok':
        raise RuntimeError('SQLite integrity check failed')
    target.close()
    source.close()
    archive = root / (stamp + '.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:
        tar.add(database, arcname='instance/brownberries.db')
        for name in ['deployment_config.json', 'session.key', 'uploads']:
            tar.add(instance / name, arcname='instance/' + name)
        tar.add(uploads, arcname='static/uploads')
    key = bucket + archive.name
    subprocess.run(['aws','s3','cp',str(archive),key,'--sse','AES256','--region','ap-southeast-2','--only-show-errors'],check=True)
    # Verify the remotely stored archive, not only the local original.
    restored = root / 'download.tar.gz'
    subprocess.run(['aws','s3','cp',key,str(restored),'--region','ap-southeast-2','--only-show-errors'],check=True)
    with archive.open('rb') as original, restored.open('rb') as downloaded:
        if hashlib.file_digest(original, 'sha256').digest() != hashlib.file_digest(downloaded, 'sha256').digest():
            raise RuntimeError('Downloaded backup checksum mismatch')
    with tarfile.open(restored) as tar:
        with tar.extractfile('instance/brownberries.db') as member:
            with (root / 'restored.db').open('wb') as output:
                shutil.copyfileobj(member, output, length=256 * 1024)
    db = sqlite3.connect(root / 'restored.db')
    if db.execute('pragma integrity_check').fetchone()[0] != 'ok':
        raise RuntimeError('SQLite integrity check failed')
    db.close()
    Path('/srv/brownberries/last-backup.json').write_text(json.dumps({'utc':stamp,'object':key,'verified':True}))
    print('Encrypted remote backup and restore verification passed:',stamp)
