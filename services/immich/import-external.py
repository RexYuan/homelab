#!/usr/bin/env python3
"""Manual additive Btrfs reflink importer for Immich v3.4.2.

Initial full build: --initial [--apply]. Later: [folder] [--apply].
Dry run by default. Ledger is permanent: never recreate a recorded path or
previously accepted byte-identical media on later imports. Initial import
preserves existing duplicate paths. Never modifies the canonical source.
Keep the ledger backed up; do not edit it to retry an interrupted import.
"""
import argparse
import fcntl
import hashlib
import tempfile
from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

SOURCE = Path('/home/rex/Pictures')
DEST = Path('/home/rex/homelab/immich/external')
EXCLUDED = {'Dad', 'Doujin', 'Girls'}
# Immich v3.4.2: metadata.service.ts and mime-types.ts
TAGS = ('SubSecDateTimeOriginal', 'SubSecCreateDate', 'DateTimeOriginal',
        'CreationDate', 'CreateDate', 'MediaCreateDate', 'DateTimeCreated',
        'GPSDateTime', 'DateTimeUTC', 'SonyDateTime2', 'SourceImageCreateTime')
EXTENSIONS = set(('3fr ari arw cap cin cr2 cr3 crw dcr dng erf fff iiq k25 kdc '
                  'mrw nef nrw orf ori pef psd raf raw rw2 rwl sr2 srf srw x3f '
                  'avif bmp gif jfif jpeg jpg png webp heic heif hif insp jp2 jpe '
                  'jxl mpo svg tif tiff 3gp 3gpp avi flv insv m2t m2ts m4v mkv '
                  'mov mp4 mpe mpeg mpg mts mxf ts vob webm wmv').split())
DATE = re.compile(r'^(\d{4})[:-](\d{2})[:-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:\s*(?:Z|[+-]\d{2}:?\d{2}))?$')


def valid_date(value):
    if not isinstance(value, str):
        return False
    match = DATE.fullmatch(value.strip())
    if not match:
        return False
    try:
        parsed = datetime(*map(int, match.groups()))
    except ValueError:
        return False
    # Common unset QuickTime epoch / Unix epoch placeholders.
    return parsed not in (datetime(1904, 1, 1), datetime(1970, 1, 1))


def regular(path):
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def exists(path):
    return os.path.lexists(path)


def sidecar(path):
    # v3.4.2 prefers IMG.jpg.xmp, then IMG.xmp.
    for candidate in (Path(str(path) + '.xmp'), path.with_suffix('.xmp')):
        if exists(candidate):
            if not regular(candidate):
                raise RuntimeError(f'Non-regular sidecar: {candidate}')
            return candidate
    return None


def metadata(paths):
    results = {}
    ordered = sorted(set(paths))
    for start in range(0, len(ordered), 128):
        batch = ordered[start:start + 128]
        proc = subprocess.run(
            ['exiftool', '-j', '-G1', '-a', '-s', *['-' + t for t in TAGS],
             '-Error', *map(str, batch)], capture_output=True, text=True,
            encoding='utf-8', errors='strict', check=False)
        # ExifTool may exit 1 for individual read errors. Never treat a missing
        # JSON record as evidence that a file is undated.
        rows = json.loads(proc.stdout)
        if not isinstance(rows, list):
            raise RuntimeError('Unexpected ExifTool response')
        indexed = {Path(row['SourceFile']): row for row in rows}
        if set(indexed) != set(batch):
            raise RuntimeError('Incomplete ExifTool results; no links created')
        if proc.returncode not in (0, 1):
            raise RuntimeError(proc.stderr.strip() or 'ExifTool failed')
        errors = False
        for path in batch:
            row = indexed[path]
            if any(key.split(':')[-1] == 'Error' for key in row):
                results[path] = None
                errors = True
            else:
                results[path] = any(key.split(':')[-1] in TAGS and valid_date(value)
                                    for key, value in row.items())
        if proc.returncode and not errors:
            raise RuntimeError(proc.stderr.strip() or 'ExifTool returned an error')
        print(f'Checked metadata: {min(start + 128, len(ordered)):,}/{len(ordered):,}',
              file=sys.stderr, flush=True)
    return results


def walk_error(error):
    raise error




def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fingerprint(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode):
        raise RuntimeError(f'Not a regular file: {path}')
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def read_ledger(ledger):
    paths, hashes = {}, set()
    complete = False
    if exists(ledger):
        if not regular(ledger):
            raise RuntimeError('Ledger must be a regular file')
        with ledger.open(encoding='utf-8') as f:
            for line in f:
                if not line.endswith('\n'):
                    raise RuntimeError('Incomplete ledger record; manual recovery required')
                row = json.loads(line)
                if row == {'initial_complete': True}:
                    if complete:
                        raise RuntimeError('Duplicate initial completion record')
                    complete = True
                    continue
                rel = Path(row['path'])
                h = row['sha256']
                if rel.is_absolute() or '..' in rel.parts or rel == Path('.') or not re.fullmatch(r'[0-9a-f]{64}', h) or rel in paths:
                    raise RuntimeError('Invalid or duplicate ledger record')
                paths[rel] = h
                hashes.add(h)
    return paths, hashes, complete


def append(ledger, row):
    with ledger.open('a', encoding='utf-8') as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(json.dumps(row, ensure_ascii=True, separators=(',', ':')) + '\n')
        f.flush()
        os.fsync(f.fileno())
    sync_dir(ledger.parent)


def target_path(dest, rel):
    path = dest / rel
    if path.resolve() != path:
        raise RuntimeError(f'Symlink in destination: {path}')
    return path


def clone(src, staged, expected):
    if fingerprint(src) != expected:
        raise RuntimeError(f'Source changed during import: {src}')
    subprocess.run(['cp', '--reflink=always', '--preserve=timestamps', '--', str(src), str(staged)], check=True)
    if fingerprint(src) != expected or os.path.samefile(src, staged) or staged.stat().st_nlink != 1:
        raise RuntimeError(f'Clone verification failed: {src}')
    staged.chmod(0o644)
    with staged.open('rb') as f:
        os.fsync(f.fileno())
    sync_dir(staged.parent)


def publish(staged, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.resolve() != target:
        raise RuntimeError(f'Symlink in destination: {target}')
    # Atomic, no-overwrite publication. Only the independent clone is linked
    # here, never the canonical original. Remove the private staging name.
    os.link(staged, target, follow_symlinks=False)
    sync_dir(target.parent)
    staged.unlink()
    sync_dir(staged.parent)
    if target.stat().st_nlink != 1:
        raise RuntimeError(f'Unexpected link count: {target}')


def run(args, source, dest, ledger):
    paths, hashes, complete = read_ledger(ledger)
    if list(dest.parent.glob('.import-stage-*')):
        raise RuntimeError('Interrupted import staging exists; review before continuing')
    if exists(dest) and not dest.is_dir():
        raise RuntimeError('Destination must be a directory')
    if not exists(ledger) and exists(dest) and any(dest.iterdir()):
        raise RuntimeError('Nonempty destination without ledger; refusing to adopt it')
    if not exists(dest) and paths:
        raise RuntimeError('Destination missing but ledger has imports; investigate before continuing')
    if args.initial and (complete or args.folder):
        raise RuntimeError('--initial is only for the initial full archive build')
    if not args.initial and not complete and not args.verify:
        raise RuntimeError('First run must use --initial')
    if args.verify:
        if not complete or not dest.is_dir():
            raise RuntimeError('Initial build is incomplete')
        checked = 0
        for root, dirs, files in os.walk(dest, followlinks=False, onerror=walk_error):
            root = Path(root)
            for name in dirs:
                if (root / name).is_symlink():
                    raise RuntimeError(f'Symlink: {root / name}')
            for name in files:
                p = root / name
                rel = p.relative_to(dest)
                if not regular(p) or p.stat().st_nlink != 1:
                    raise RuntimeError(f'Not an independent regular file: {p}')
                if exists(source / rel) and os.path.samefile(source / rel, p):
                    raise RuntimeError(f'Shares source inode: {p}')
                if p.suffix.lower().lstrip('.') in EXTENSIONS and rel not in paths:
                    raise RuntimeError(f'Unrecorded media: {p}')
                checked += 1
        missing = sum(not regular(dest / rel) for rel in paths)
        print(f'Independent files verified: {checked:,}; recorded media missing: {missing:,}')
        print('Missing media are expected only after intentional deletion; initial build should have zero.')
        return
    scope = Path(args.folder).expanduser() if args.folder else source
    if not scope.is_absolute():
        scope = source / scope
    if scope.resolve() != scope or not scope.is_dir() or not scope.is_relative_to(source):
        raise RuntimeError('Folder must be a real directory under Pictures')
    rel_scope = scope.relative_to(source)
    if rel_scope.parts and rel_scope.parts[0] in EXCLUDED:
        raise RuntimeError('Requested folder is excluded')
    if not shutil.which('exiftool'):
        raise RuntimeError('Install libimage-exiftool-perl first')
    assets = {}
    counts = Counter()
    for root, dirs, files in os.walk(scope, followlinks=False, onerror=walk_error):
        root = Path(root)
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not (root / d).is_symlink() and not (root == source and d in EXCLUDED))
        for name in sorted(files):
            p = root / name
            if name.startswith('.') or p.suffix.lower().lstrip('.') not in EXTENSIONS:
                continue
            if not regular(p):
                counts['non_regular'] += 1
                continue
            counts['examined'] += 1
            rel = p.relative_to(source)
            if rel in paths:
                counts['recorded'] += 1
                continue
            if exists(target_path(dest, rel)):
                raise RuntimeError(f'Unrecorded destination exists: {rel}')
            assets[p] = sidecar(p)
    inputs = set(assets) | {x for x in assets.values() if x is not None}
    fingerprints = {p: fingerprint(p) for p in inputs}
    tags = metadata(inputs)
    pending = []
    seen = set(hashes)
    for p, xmp in assets.items():
        if fingerprint(p) != fingerprints[p] or (xmp is not None and fingerprint(xmp) != fingerprints[xmp]):
            raise RuntimeError(f'Source changed during metadata extraction: {p}')
        if tags[p] is None or (xmp is not None and tags[xmp] is None):
            counts['metadata_error'] += 1
            print(f'Metadata read error: {p}', file=sys.stderr)
            continue
        if not (tags[p] or (xmp is not None and tags[xmp])):
            counts['undated'] += 1
            continue
        h = digest(p)
        if fingerprint(p) != fingerprints[p]:
            raise RuntimeError(f'Source changed during hashing: {p}')
        if not args.initial and h in seen:
            counts['duplicate'] += 1
            continue
        seen.add(h)
        pending.append((p, xmp, h))
    for key, label in [('examined','Media examined'),('recorded','Previously imported paths (including deleted)'),('duplicate','Previously imported or duplicate content'),('undated','Undated media'),('metadata_error','Metadata read errors'),('non_regular','Non-regular media skipped')]:
        print(f'{label}: {counts[key]:,}')
    print(f'New media to import: {len(pending):,}')
    if counts['metadata_error']:
        raise RuntimeError('Metadata errors found; no new media imported')
    if args.initial and not pending and not paths:
        raise RuntimeError('No eligible media; refusing empty initial library')
    if not args.apply:
        print('Dry run complete. No changes made.')
        return
    dest.mkdir(mode=0o755, exist_ok=True)
    if pending:
        stage = Path(tempfile.mkdtemp(prefix='.import-stage-', dir=dest.parent))
        sync_dir(stage.parent)
        for i, (p, xmp, h) in enumerate(pending, 1):
            rel = p.relative_to(source)
            target = target_path(dest, rel)
            if exists(target):
                raise RuntimeError(f'Destination conflict: {target}')
            media_stage = stage / 'media'
            clone(p, media_stage, fingerprints[p])
            if digest(media_stage) != h:
                raise RuntimeError(f'Clone hash differs: {p}')
            if xmp is not None:
                xmp_target = target_path(dest, xmp.relative_to(source))
                if not exists(xmp_target):
                    xmp_stage = stage / 'sidecar'
                    clone(xmp, xmp_stage, fingerprints[xmp])
                    publish(xmp_stage, xmp_target)
                elif not regular(xmp_target) or xmp_target.stat().st_nlink != 1:
                    raise RuntimeError(f'Unsafe sidecar destination: {xmp_target}')
            # Persist the decision BEFORE exposing the media to Immich. If
            # interrupted here, fail closed; staging is kept for manual review.
            append(ledger, {'path': rel.as_posix(), 'sha256': h})
            publish(media_stage, target)
            if i % 1000 == 0 or i == len(pending):
                print(f'Imported: {i:,}/{len(pending):,}', flush=True)
        stage.rmdir()
        sync_dir(stage.parent)
    if args.initial:
        append(ledger, {'initial_complete': True})
    print('Import complete. Scan Immich manually.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', nargs='?', help='Absolute path or folder relative to Pictures')
    parser.add_argument('--initial', action='store_true', help='Initial full build (preserve duplicate paths)')
    parser.add_argument('--apply', action='store_true', help='Actually import independent reflinks')
    parser.add_argument('--verify', action='store_true', help='Verify destination inodes and ledger')
    parser.add_argument('--source', type=Path, default=SOURCE, help=argparse.SUPPRESS)
    parser.add_argument('--destination', type=Path, default=DEST, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.verify and (args.folder or args.initial or args.apply):
        parser.error('--verify cannot be combined with other modes')
    source, dest = args.source.absolute(), args.destination.absolute()
    if source.resolve() != source or not source.is_dir():
        raise RuntimeError('Source must be an existing non-symlink directory')
    if dest.resolve() != dest or not dest.parent.is_dir():
        raise RuntimeError('Destination parent must exist and must not use symlinks')
    if dest.is_relative_to(source) or source.is_relative_to(dest):
        raise RuntimeError('Source and destination must be separate trees')
    ledger = dest.parent / 'imported.jsonl'
    # Only applying writes a lock file. Dry runs are advisory; apply rechecks.
    if args.apply:
        fd = os.open(dest.parent / '.import-external.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'r+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(args, source, dest, ledger)
    else:
        run(args, source, dest, ledger)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f'ERROR: {error}')
