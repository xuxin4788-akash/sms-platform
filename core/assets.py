"""One immutable panel asset revision per application build."""
from functools import lru_cache
from hashlib import sha256
from pathlib import Path


@lru_cache(maxsize=1)
def panel_assets(static_folder):
    root = Path(static_folder)
    digest = sha256()
    modules = []
    for pattern in ('js/**/*.js', 'css/**/*.css'):
        for path in sorted(root.glob(pattern)):
            name = path.relative_to(root).as_posix()
            digest.update(name.encode() + b'\0' + sha256(path.read_bytes()).digest())
            if name.startswith(('js/core/', 'js/pages/', 'js/staff/')):
                modules.append('/static/' + name)
    version = digest.hexdigest()[:16]
    return dict(asset_version=version, asset_imports={
        name: f'{name}?v={version}' for name in modules
    })
