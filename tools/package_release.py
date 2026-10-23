"""Package the already-built executable, docs and installed dependency notices."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import json
from pathlib import Path
import shutil
import sys
import zipfile

from packaging.requirements import Requirement
from marsdesk import __version__


def collect_licenses(destination):
    queue=['pywebview','websocket-client','av','Pillow','numpy','pyinstaller']
    seen=set();inventory=[]
    while queue:
        name=queue.pop(0)
        key=name.casefold().replace('_','-')
        if key in seen:continue
        seen.add(key)
        dist=metadata.distribution(name)
        folder=destination/key;folder.mkdir(parents=True,exist_ok=True)
        files=[]
        for item in dist.files or []:
            path=Path(str(item));lower=path.name.casefold()
            if '__pycache__' in path.parts or path.suffix in ('.pyc','.pyd','.dll'):continue
            if not (any(x in ('licenses','license') for x in path.parts) or
                    lower.startswith(('license','copying','copyright','notice'))):continue
            source=Path(dist.locate_file(item))
            if source.is_file() and source.stat().st_size<2_000_000:
                target=folder/f'{len(files):02d}-{path.name}'
                shutil.copy2(source,target);files.append(target.name)
        inventory.append(dict(name=dist.metadata['Name'],version=dist.version,
            license=dist.metadata.get('License-Expression') or dist.metadata.get('License',''),
            homepage=dist.metadata.get('Home-page',''),
            project_urls=dist.metadata.get_all('Project-URL',[]),files=files))
        for raw in dist.requires or []:
            requirement=Requirement(raw)
            if requirement.marker is None or requirement.marker.evaluate({'extra':''}):
                queue.append(requirement.name)
    python_license=Path(sys.base_prefix)/'LICENSE.txt'
    if python_license.exists():shutil.copy2(python_license,destination/'Python-LICENSE.txt')
    (destination/'INDEX.json').write_text(json.dumps(inventory,ensure_ascii=False,indent=2),'utf8')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--exe',type=Path,default=Path('dist/release04/MarsDesk.exe'))
    args=parser.parse_args()
    output=Path('dist')/f'LayerDock-{__version__}-windows-x64'
    if output.exists():raise SystemExit(f'Refusing to overwrite {output}')
    output.mkdir()
    shutil.copy2(args.exe,output/'MarsDesk.exe')
    for name in ('README.md','README.en.md','LICENSE','THIRD_PARTY_NOTICES.md','CHANGELOG.md'):
        shutil.copy2(name,output/name)
    shutil.copytree('docs',output/'docs')
    shutil.copytree('src/marsdesk/web/brand',output/'src/marsdesk/web/brand')
    model_notice=output/'src/marsdesk/web/printers';model_notice.mkdir(parents=True)
    shutil.copy2('src/marsdesk/web/printers/manifest.json',model_notice/'manifest.json')
    collect_licenses(output/'third-party-licenses')
    archive=output.with_name(output.name+'.zip')
    with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED,compresslevel=6) as bundle:
        for file in sorted(output.rglob('*')):
            if file.is_file():bundle.write(file,Path(output.name)/file.relative_to(output))
    checksums=Path('dist')/'SHA256SUMS.txt'
    checksums.write_text('\n'.join(hashlib.sha256(file.read_bytes()).hexdigest()+'  '+file.name
                                  for file in (archive,args.exe))+'\n','utf8')
    print(json.dumps(dict(archive=str(archive),exe=str(args.exe),checksums=str(checksums))))


if __name__=='__main__':main()
