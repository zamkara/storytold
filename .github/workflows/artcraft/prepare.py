"""Pin upstream HEAD, skip already published inputs, and generate a PKGBUILD."""
import argparse,base64,datetime,hashlib,json,os,pathlib,re,shlex,time,tomllib
import urllib.error,urllib.parse,urllib.request
from registry import load_apps
HERE=pathlib.Path(__file__).resolve().parent
API='https://api.github.com/'

def request(url,accept='application/vnd.github+json'):
    headers={'Accept':accept,'User-Agent':'artcraft-archlinux-workflow'}
    if url.startswith(API) and os.environ.get('GH_TOKEN'):
        headers['Authorization']='Bearer '+os.environ['GH_TOKEN']
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url,headers=headers),timeout=90) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code not in (429,500,502,503,504) or attempt==3:raise
        except (TimeoutError,urllib.error.URLError):
            if attempt==3:raise
        time.sleep(2**attempt)
    raise RuntimeError('Unreachable request')

def api(path):return json.loads(request(API+path))
def content(repo,path,sha):
    value=api(f'repos/{repo}/contents/{path}?ref={sha}')
    return base64.b64decode(value['content']).decode()

def releases(repo):
    page=1
    while True:
        values=api(f'repos/{repo}/releases?per_page=100&page={page}')
        yield from values
        if len(values)<100:break
        page+=1

def previous(repo,app):
    for release in releases(repo):
        if release['draft']:continue
        asset=next((x for x in release['assets'] if x['name']==app+'.upstream.json'),None)
        if asset is None and release['tag_name'].startswith(app+'-'):
            asset=next((x for x in release['assets'] if x['name']=='upstream.json'),None)
        if asset:
            state=json.loads(request(asset['url'],'application/octet-stream'))
            if state.get('app')!=app:raise ValueError('Incorrect release state')
            if not any(x['name']==state.get('package') for x in release['assets']):raise ValueError('Incomplete published release')
            return state
    return None

def recipe_hash(config=None):
    config=config or {}
    h=hashlib.sha256(json.dumps(config,sort_keys=True).encode())
    template={'tauri':'tauri.PKGBUILD.in','solidcraft':'solidcraft.PKGBUILD.in','fieldcraft':'fieldcraft.PKGBUILD.in'}.get(config.get('kind'),'PKGBUILD.in')
    for name in (template,'build.sh','validate.py')+ (('patch_updater.py',) if config.get('package_updater') else ()):
        h.update(name.encode());h.update((HERE/name).read_bytes())
    return h.hexdigest()

def build_metadata(config,cargo,repo,sha):
    binary=config.get('binary',repo.split('/')[-1])
    if config.get('kind')=='tauri':
        tauri=json.loads(content(repo,config['crate_path']+'/tauri.conf.json',sha))
        return str(tauri['version']),str(tauri['identifier']),''
    if config.get('kind')=='notecraft':
        return str(cargo['workspace']['package']['version']),'com.alientechsoftware.notecraft',''
    if config.get('kind')=='pcbcraft':
        return str(cargo['workspace']['package']['version']),'io.tangencylabs.pcbcraft',''
    if config.get('kind') in ('solidcraft','fieldcraft'):
        env=content(repo,'packaging/env.sh',sha)
        match=re.search(r'^APP_ID=([a-zA-Z0-9_.-]+)$',env,re.M)
        if not match:raise ValueError(f'Missing upstream {config["kind"]} application ID')
        return str(cargo['workspace']['package']['version']),match.group(1),''
    return str(cargo['workspace']['package']['version']),config.get('app_id','ai.storyteller.'+binary),font_commit(content(repo,'.github/workflows/release.yml',sha))

def font_commit(workflow):
    shared=re.search(r'craft-fonts-ref:\s*[\'\"]?([0-9a-f]{40})',workflow)
    if shared:return shared.group(1)
    if 'craft-fonts-ref:' in workflow:raise ValueError('Upstream craft-fonts input must be pinned to a commit')
    if 'repository: storytold/craft-fonts' not in workflow:return ''
    match=re.search(r'CRAFT_FONTS_REF:\s*[\'"]?([0-9a-f]{40})',workflow)
    if not match:match=re.search(r'repository:\s*storytold/craft-fonts\s+ref:\s*[\'"]?([0-9a-f]{40})',workflow)
    if not match:raise ValueError('Upstream craft-fonts input must be pinned to a commit')
    return match.group(1)

def same_inputs(old,new):
    return old is not None and all(old.get(k)==new.get(k) for k in ('commit','fonts_commit','recipe_sha256'))

def pkgversion(version,stamp,sha):
    # Timestamp comes from the commit, not this workflow run, for deterministic rebuilds.
    base=re.sub(r'[^A-Za-z0-9.+_]','.',version)
    date=re.sub(r'[^0-9]','',stamp)[:14]
    return f'{base}.r{date}.g{sha[:12]}'

def changes(repo,base,head):
    result=[];page=1
    while True:
        data=api(f'repos/{repo}/compare/{base}...{head}?per_page=100&page={page}')
        commits=data.get('commits',[])
        result.extend(f"- {x['commit']['message']}\n  {x['html_url']}" for x in commits)
        if len(commits)<100:break
        page+=1
    return '\n\n'.join(result)

def notes(repo,sha,old):
    if old:
        text=changes(repo,old['commit'],sha)
        return text or f'https://github.com/{repo}/commit/{sha}\n'
    try:release=api(f'repos/{repo}/releases/latest')
    except urllib.error.HTTPError as error:
        if error.code!=404:raise
        release=None
    if release:
        text=release.get('body') or release['html_url']
        tag=release['tag_name']
        extra=changes(repo,tag,sha)
        return text+('\n\n'+extra if extra else '')+'\n'
    commits=api(f'repos/{repo}/commits?sha={sha}&per_page=100')
    return '\n\n'.join(f"- {x['commit']['message']}\n  {x['html_url']}" for x in reversed(commits))+'\n'

def download_archive(repo,sha,directory,name):
    url=f'https://codeload.github.com/{repo}/tar.gz/{sha}'
    path=directory/name
    data=request(url);path.write_bytes(data)
    return f'{name}::{url}',hashlib.sha256(data).hexdigest()

def output(values):
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'],'a') as stream:
            for key,value in values.items():stream.write(f'{key}={value}\n')
    print(json.dumps(values))

def main():
    parser=argparse.ArgumentParser();parser.add_argument('app');parser.add_argument('--repository',default=os.environ.get('GITHUB_REPOSITORY','zamkara/storytold'));parser.add_argument('--directory',required=True)
    args=parser.parse_args();apps=load_apps()
    config=apps[args.app];repo=config['repo'];directory=pathlib.Path(args.directory);directory.mkdir(parents=True,exist_ok=True)
    info=api(f'repos/{repo}');commit=api(f'repos/{repo}/commits/{urllib.parse.quote(info["default_branch"],safe="")}')
    sha=commit['sha'];cargo=tomllib.loads(content(repo,'Cargo.toml',sha))
    version,app_id,fonts=build_metadata(config,cargo,repo,sha)
    state={'app':args.app,'description':config['description'],'upstream':repo,'branch':info['default_branch'],'commit':sha,'version':version,'commit_date':commit['commit']['committer']['date'],'fonts_commit':fonts,'recipe_sha256':recipe_hash(config),'architecture':'x86_64','kind':config.get('kind','craft'),'binary':config.get('binary',args.app),'cli':config.get('cli',True),'mime':config.get('mime',True),'app_id':app_id,'package_updater':bool(config.get('package_updater'))}
    old=previous(args.repository,args.app)
    if same_inputs(old,state):
        output({'changed':'false','app':args.app});return
    pkgver=pkgversion(version,state['commit_date'],sha)
    pkgrel=old.get('pkgrel',1)+1 if old and old.get('pkgver')==pkgver else 1
    state.update(pkgver=pkgver,pkgrel=pkgrel,previous_commit=old['commit'] if old else None)
    sources=[];checksums=[]
    source,checksum=download_archive(repo,sha,directory,f'{args.app}-{sha}.tar.gz');sources.append(source);checksums.append(checksum)
    if fonts:
        source,checksum=download_archive('storytold/craft-fonts',fonts,directory,f'craft-fonts-{fonts}.tar.gz');sources.append(source);checksums.append(checksum)
    if config.get('package_updater'):
        builder_sha=os.environ.get('GITHUB_SHA','')
        if not re.fullmatch(r'[a-f0-9]{40}',builder_sha):raise ValueError('Package updater requires a pinned builder GITHUB_SHA')
        url=f'https://raw.githubusercontent.com/{args.repository}/{builder_sha}/.github/workflows/artcraft/patch_updater.py'
        data=request(url);(directory/'patch_updater.py').write_bytes(data)
        sources.append('patch_updater.py::'+url);checksums.append(hashlib.sha256(data).hexdigest())
    # Follow official build features without adding a distro-specific fork.
    linux_script=content(repo,'packaging/linux/package.sh',sha) if state['kind'] not in ('tauri','pcbcraft') else ''
    features=' --features heif' if '--features heif' in linux_script else ''
    replacements={'APP':args.app,'PKGVER':pkgver,'PKGREL':str(pkgrel),'DESCRIPTION':shlex.quote(config['description']),'URL':shlex.quote('https://github.com/'+repo),'FONT_LICENSE':" 'OFL-1.1'" if fonts else '', 'AUDIO':" 'alsa-lib'" if config['audio'] else '', 'SHA':sha,'FONT_SHA':shlex.quote(fonts),'UPSTREAM_VERSION':shlex.quote(version),'BUILD_DATE':state['commit_date'][:10],'SOURCES':'\n        '.join(shlex.quote(x) for x in sources),'CHECKSUMS':'\n            '.join(shlex.quote(x) for x in checksums),'ENV_PREFIX':args.app.upper(),'FEATURES':features}
    binary=config.get('binary',args.app)
    build_stage = ''
    appstream = r"""  install -d "$pkgdir/usr/share/metainfo" "$pkgdir/usr/share/icons"
  sed -e "s/@VERSION@/$_upstream_version/g" -e "s/@DATE@/$_build_date/g" \
    "packaging/linux/$app_id.metainfo.xml.in" > "$pkgdir/usr/share/metainfo/$app_id.metainfo.xml"
  cp -a assets/app-icon/hicolor "$pkgdir/usr/share/icons/"
"""
    if state['kind']=='pcbcraft':
        appstream = """  install -Dm644 "crates/app/assets/icon/$app_id.svg" "$pkgdir/usr/share/icons/hicolor/scalable/apps/$app_id.svg"
  install -Dm644 "crates/app/assets/icon/$app_id-256.png" "$pkgdir/usr/share/icons/hicolor/256x256/apps/$app_id.png"
"""
    if state['kind']=='notecraft':
        if 'FEATURES=(--features notecraft/voice)' not in linux_script:
            raise ValueError('Unsupported NoteCraft Linux feature layout')
        features = ' --features notecraft/voice'
        build_stage = (
            '  DIST="$srcdir/notecraft-dist" CMAKE_BUILD_PARALLEL_LEVEL="$CARGO_BUILD_JOBS" '
            'bash packaging/linux/package.sh --skip-build --formats tar'
        )
        appstream = '  cp -a "$CARGO_TARGET_DIR/linux-package/root/usr/." "$pkgdir/usr/"'
    replacements.update(
        FEATURES=features,
        BUILD_STAGE=build_stage,
        APPSTREAM_INSTALL=appstream.rstrip(),
        SOURCE_DIR=repo.split('/')[-1], BINARY=binary, APP_ID=shlex.quote(app_id),
        PACKAGE_DEPENDENCY=" 'artcraft-package-bridge'" if config.get('package_updater') else '',
        UPDATER_ENV=('  export ARTCRAFT_PACKAGE_BRIDGE=/usr/lib/artcraft/package-bridge\n  export ARTCRAFT_PACKAGE_NAME='+shlex.quote(args.app)) if config.get('package_updater') else '',
        UPDATER_PATCH=('  python "$srcdir/patch_updater.py" '+('--solidcraft' if config.get('package_updater')=='solidcraft' else '--required')) if config.get('package_updater') else '  :',
        CARGO_PACKAGES='-p '+shlex.quote(binary)+(' -p '+shlex.quote(binary+'-cli') if state['cli'] else ''),
        CLI_CHECK=f'  "$CARGO_TARGET_DIR/release/{binary}-cli" --version' if state['cli'] else '  :',
        CLI_INSTALL=f'  install -Dm755 "$CARGO_TARGET_DIR/release/{binary}-cli" "$pkgdir/usr/bin/{args.app}-cli"' if state['cli'] else '  :',
        MIME_INSTALL='  install -Dm644 "packaging/linux/$app_id.mime.xml" "$pkgdir/usr/share/mime/packages/$app_id.xml"' if state['mime'] else '  :',
        ENV_PREFIX=config.get('env_prefix',args.app.upper().replace('-','_')),
        DISPLAY_NAME=config.get('display_name',args.app), CRATE_PATH=config.get('crate_path',''),
        LICENSES="'MIT' 'Apache-2.0'" if args.app!='artcraftx' else "'LicenseRef-Upstream-Unspecified'")
    template={'tauri':'tauri.PKGBUILD.in','solidcraft':'solidcraft.PKGBUILD.in','fieldcraft':'fieldcraft.PKGBUILD.in'}.get(config.get('kind'),'PKGBUILD.in')
    recipe=(HERE/template).read_text()
    for key,value in replacements.items():recipe=recipe.replace('@'+key+'@',value)
    (directory/'PKGBUILD').write_text(recipe)
    (directory/'upstream.json').write_text(json.dumps(state,indent=2)+'\n')
    # Release notes consist of upstream release text and unedited upstream commit messages.
    (directory/'CHANGELOG.md').write_text(notes(repo,sha,old))
    output({'changed':'true','app':args.app,'tag':f'{args.app}-{pkgver}-{pkgrel}','pkgver':pkgver,'recipe':state['recipe_sha256']})
if __name__=='__main__':main()
