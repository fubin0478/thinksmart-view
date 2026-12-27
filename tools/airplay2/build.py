#!/usr/bin/env python3
"""Build an optional native .deb in a clean Ubuntu builder, never on OTA."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / 'device/system/bin'))
from thinksmart_deps import download_trusted_https

SOURCES = {
    'shairport-sync': ('5.9', '4f64fa88742f980be8fb376938f8a5d5eab535bfb042da3184074d5ec7d0909e'),
    'nqptp': ('1.2.9', '6aa1d73b8ee760bf19378c319db0d0537a867ff961764b150e19f87d96a02210'),
}


def unpack(name, work, cache):
    tag, digest = SOURCES[name]
    archive = work / (name + '.tar.gz')
    if cache:
        shutil.copyfile(cache / archive.name, archive)
    else:
        url = f'https://codeload.github.com/mikebrady/{name}/tar.gz/refs/tags/{tag}'
        download_trusted_https(url, max_bytes=8 * 1024 * 1024, dest_file=archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise ValueError(f'{name} {tag} SHA256 mismatch')
    (work / name).mkdir()
    subprocess.run(['tar', '-xzf', archive, '--strip-components=1', '-C', work / name], check=True)


def build(output, cache=None):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / 'source'
        shutil.copytree(HERE / 'debian', work / 'debian')
        for name in SOURCES:
            unpack(name, work, cache)
        subprocess.run(['dpkg-buildpackage', '-us', '-uc', '-b', '-j4'], cwd=work, check=True)
        package, = Path(tmp).glob('thinksmart-airplay2_*.deb')
        output.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(package, output / package.name)
        print(hashlib.sha256(package.read_bytes()).hexdigest(), package.name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, help='directory of pinned source archives for offline builds')
    parser.add_argument('--output', type=Path, default=Path.cwd())
    args = parser.parse_args()
    build(args.output, args.cache)
