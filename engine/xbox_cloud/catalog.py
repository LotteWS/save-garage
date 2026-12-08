import math
import re
from datetime import datetime, timezone

from .common import ToolError, canonical
from .storage import atoms_of


def scan(storage, codec):
    containers, _ = storage.list_containers()
    rows, versions = [], {}
    for container in containers:
        name = container['fileName']
        slot = name.split(',')[0]
        if not re.fullmatch(r'SARC00(?:0[0-9]|1[0-5]),savedgame', name, re.IGNORECASE):
            continue
        row = {'container': name, 'slot': slot, 'title': slot, 'percent': None,
               'savedAt': None, 'cloudAt': container.get('clientFileTime'), 'available': False}
        try:
            manifest, response = storage.manifest(name)
            atoms = {a['name']: a for a in atoms_of(manifest)}
            if codec.BLOB_DATA not in atoms or codec.BLOB_HEADER not in atoms:
                raise ToolError('Story save files are missing')
            small = storage.preview(atoms[codec.BLOB_HEADER]['atom'], codec.SGH_SIZE)
            header = codec.read_save_game_header(small)
            if header['version'] != codec.SGH_VERSION or not header['chainOk']:
                raise ToolError('Save header verification failed')
            row['title'] = header['title'] or slot
            row['savedAt'] = datetime.fromtimestamp(header['time'], timezone.utc).isoformat()
            row['size'] = header['dataSize']
            prefix = storage.preview(atoms[codec.BLOB_DATA]['atom'], codec.HDR, partial=True)
            row['progressAvailable'] = prefix is not None
            if prefix is not None:
                h = codec.parse_header(prefix)
                codec.check_story_header(h, sizes=False)
                if h.version != codec.XBOX or h.slot != slot or not h.checksum_ok:
                    raise ToolError('Save preview verification failed')
                if h.title != header['title'] or h.time != header['time']:
                    raise ToolError('Cloud save changed since download')
                if math.isfinite(h.percent) and 0 <= h.percent <= 100:
                    row['percent'] = round(h.percent, 4)
            again, latest = storage.manifest(name)
            etag = response.headers.get('etag') or container.get('etag')
            if canonical(again) != canonical(manifest) or (etag and latest.headers.get('etag') and latest.headers['etag'] != etag):
                raise ToolError('Cloud save changed since download')
            versions[name] = {'manifest': manifest, 'etag': etag}
            row['available'] = True
        except (ToolError, codec.XboxSaveError, ValueError, OverflowError, OSError) as exc:
            row['error'] = str(exc)
        rows.append(row)
    return rows, versions
