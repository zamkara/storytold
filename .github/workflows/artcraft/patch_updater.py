"""Patch only the locked craft-update dependency in this job's private Cargo checkout.

Cargo still resolves the original locked revision. The deterministic transformation is part
of the recipe fingerprint; an unknown source layout fails the build instead of silently
shipping a broken updater. No dependency revision or lockfile is changed.
"""
import argparse,json,os,pathlib,re,subprocess


def inject(source,pattern,code):
    matches=list(re.finditer(pattern,source,re.S))
    if len(matches)!=1:raise ValueError('Unsupported craft-update source layout: '+pattern)
    end=matches[0].end()
    return source[:end]+code+source[end:]


def transform(lib,updater):
    check='''
    #[cfg(target_os = "linux")]
    if let (Some(helper), Some(package)) = (option_env!("ARTCRAFT_PACKAGE_BRIDGE"), option_env!("ARTCRAFT_PACKAGE_NAME")) {
        let result = std::process::Command::new(helper).args(["check", package]).output()
            .map_err(|e| format!("could not check native package updates: {e}"))?;
        if !result.status.success() {
            return Err(String::from_utf8_lossy(&result.stderr).trim().to_string().into());
        }
        return Ok(serde_json::from_slice(&result.stdout).map_err(|e| format!("invalid native release: {e}"))?);
    }
'''
    restart='relaunch_after_exit(app, std::process::id(), &[exe.as_os_str()])'
    # Patch the deepest entry point because the UI can prepare a restart directly.
    if 'pub fn prepare_update_with_options(' in updater:
        entry=r'pub fn prepare_update_with_options\([^{}]*?\) -> Result<Restart, String> \{'
    elif 'pub fn prepare_update(' in updater:
        entry=r'pub fn prepare_update\([^{}]*?\) -> Result<Restart, String> \{'
    else:
        entry=r'pub fn update\([^{}]*?\) -> Result<\(\), String> \{'
        if 'pub struct Restart' in updater or re.search(r'fn relaunch_after_exit\([^{}]*?\) -> Restart',updater):
            restart+='.start()'
    if 'Result<Restart' in entry:
        restart='Ok('+restart+')'
    install='''
    #[cfg(target_os = "linux")]
    if let (Some(helper), Some(package)) = (option_env!("ARTCRAFT_PACKAGE_BRIDGE"), option_env!("ARTCRAFT_PACKAGE_NAME")) {
        stop.check()?;
        last()?;
        phase(JobPhase::Installing);
        let result = std::process::Command::new(helper).args(["install", package]).output()
            .map_err(|e| format!("could not start native package update: {e}"))?;
        if !result.status.success() {
            return Err(String::from_utf8_lossy(&result.stderr).trim().to_string());
        }
        let exe = std::env::current_exe().map_err(|e| format!("could not locate application: {e}"))?;
        mark_installed(paths, release);
        return @RESTART@;
    }
'''.replace('@RESTART@',restart)
    lib=inject(lib,r'pub fn check_for_update\([^{}]*?\) -> Result<Option<Release>, (?:String|CheckError)> \{',check)
    updater=inject(updater,entry,install)
    return lib,updater


def transform_solid(update,install):
    release=re.search(r'pub struct Release \{([^}]+)\}',update)
    if not release:raise ValueError('Unsupported SolidCraft release layout')
    from_feed=', from_feed: false' if 'pub from_feed: bool' in release[1] else ''
    update=inject(update,r'fn fetch_latest\([^{}]*?\) -> Result<Release, FetchError> \{','''
    #[cfg(target_os = "linux")]
    if let (Some(helper), Some(package)) = (option_env!("ARTCRAFT_PACKAGE_BRIDGE"), option_env!("ARTCRAFT_PACKAGE_NAME")) {
        let result = std::process::Command::new(helper).args(["check", package]).output()
            .map_err(|e| FetchError::Failed(format!("native package check: {e}")))?;
        if !result.status.success() {
            return Err(FetchError::Failed(String::from_utf8_lossy(&result.stderr).trim().to_string()));
        }
        let value: serde_json::Value = serde_json::from_slice(&result.stdout)
            .map_err(|e| FetchError::Failed(format!("native release metadata: {e}")))?;
        let version = value.get("version").and_then(serde_json::Value::as_str).unwrap_or(current_version());
        return Ok(Release { tag: format!("v{version}"), name: format!("SolidCraft {version}"),
            notes: value.get("notes").and_then(serde_json::Value::as_str).unwrap_or("").to_string(),
            page: value.get("html_url").and_then(serde_json::Value::as_str).unwrap_or("https://github.com/zamkara/storytold/releases/latest").to_string(),
            assets: Vec::new()@FROM_FEED@ });
    }
'''.replace('@FROM_FEED@',from_feed))
    update=inject(update,r'pub fn install_method\([^{}]*?\) -> Option<install::Method> \{','''
    #[cfg(target_os = "linux")]
    if option_env!("ARTCRAFT_PACKAGE_BRIDGE").is_some() {
        return std::env::current_exe().ok().map(install::Method::Exe);
    }
''')
    install=inject(install,r'pub fn run\([^{}]*?\) -> Result<Outcome, String> \{','''
    #[cfg(target_os = "linux")]
    if let (Some(helper), Some(package)) = (option_env!("ARTCRAFT_PACKAGE_BRIDGE"), option_env!("ARTCRAFT_PACKAGE_NAME")) {
        if progress.cancel.load(Ordering::Relaxed) { return Err("cancelled".into()); }
        let result = std::process::Command::new(helper).args(["install", package]).output()
            .map_err(|e| format!("native package update: {e}"))?;
        if !result.status.success() { return Err(String::from_utf8_lossy(&result.stderr).trim().to_string()); }
        return std::env::current_exe().map(Outcome::Restart).map_err(|e| format!("application path: {e}"));
    }
''')
    return update,install


def invalidate_updater_cache(packages=()):
    # Cargo treats Git dependencies as immutable: editing a checkout does not make
    # an existing fingerprint stale. Remove this crate's compiled artifacts so
    # Cargo recompiles it and its dependants with the injected code and env vars.
    selectors=[item['id'] for item in packages] if len(packages)>1 else ['craft-update']
    subprocess.run(['cargo','clean','--release','--locked','--offline',
                    *[part for selector in selectors for part in ('--package',selector)]],check=True)


def main():
    p=argparse.ArgumentParser();p.add_argument('--required',action='store_true');p.add_argument('--solidcraft',action='store_true');args=p.parse_args()
    if args.solidcraft:
        paths=[pathlib.Path('crates/ui-egui/src/update.rs'),pathlib.Path('crates/ui-egui/src/update/install.rs')]
        for path,text in zip(paths,transform_solid(*(path.read_text() for path in paths))):path.write_text(text)
        print('Integrated SolidCraft package updater');return
    data=json.loads(subprocess.check_output(['cargo','metadata','--locked','--format-version=1'],text=True))
    packages=[item for item in data['packages'] if item['name']=='craft-update']
    if not packages:
        if args.required:raise SystemExit('No supported craft-update dependency; refusing to ship an unintegrated updater')
        print('No shared craft-update dependency');return
    home=pathlib.Path(os.environ['CARGO_HOME']).resolve()
    for item in packages:
        root=pathlib.Path(item['manifest_path']).resolve().parent
        if not root.is_relative_to(home/'git/checkouts'):
            raise SystemExit('Updater must come from a pinned checkout in this job Cargo home')
        originals=[]
        for name in ['lib.rs','self_update.rs']:
            path=root/'src'/name
            # Reset our previous cached transformation, retaining the locked Git revision.
            checkout=pathlib.Path(subprocess.check_output(
                ['git','-C',str(root),'rev-parse','--show-toplevel'],text=True).strip())
            relative=path.relative_to(checkout)
            original=subprocess.check_output(
                ['git','-C',str(checkout),'show','HEAD:'+relative.as_posix()],text=True)
            originals.append(original)
        changed=transform(*originals)
        for name,text in zip(['lib.rs','self_update.rs'],changed):
            (root/'src'/name).write_text(text)
        detect=root/'src/self_update/detect.rs'
        detection=detect if detect.is_file() else root/'src/self_update.rs'
        if detect.is_file() or 'fn current_at(' in changed[1]:
            if detection==detect:
                relative=detect.relative_to(checkout).as_posix()
                source=subprocess.check_output(['git','-C',str(checkout),'show','HEAD:'+relative],text=True)
            else:
                source=changed[1]
            detection.write_text(inject(source,r'(?:pub\(super\) )?fn current_at\([^{}]*?\) -> Option<Install> \{','''
    #[cfg(target_os = "linux")]
    if let Some(package) = option_env!("ARTCRAFT_PACKAGE_NAME") {
        if exe == std::path::Path::new("/usr/bin").join(package) {
            return Some(Install::Standalone(exe.to_path_buf()));
        }
    }
'''))
        print('Integrated locked updater:',item['source'])
    invalidate_updater_cache(packages)

if __name__=='__main__':main()
