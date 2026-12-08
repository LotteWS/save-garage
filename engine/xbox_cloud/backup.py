# Copyright (C) 2026 LotteWS. GNU GPL v3; see LICENSE.
from __future__ import annotations

import copy
from pathlib import Path
from urllib.parse import quote

from .common import ToolError, canonical, now, read_json, safe_file, sha, write_json
from .storage import atoms_of, reference_fingerprint


def backup(storage, out, selected=None, versions=None):
    containers, pages = storage.list_containers()
    if selected is not None:
        if not isinstance(selected, list) or not selected or any(not isinstance(n, str) for n in selected) or len(set(selected)) != len(selected):
            raise ToolError('Select at least one save container')
        if not set(selected) <= {c['fileName'] for c in containers}:
            raise ToolError('A selected cloud slot is missing')
        containers = [c for c in containers if c['fileName'] in selected]
    out = Path(out).resolve()
    # mkdir without exist_ok deliberately refuses any existing destination.
    out.mkdir(parents=True, exist_ok=False)
    target = copy.deepcopy(storage.target)
    target["xuid"] = storage.identity.xuid
    write_json(out / "title_metadata.json", target)
    write_json(out / "container-index.json", pages)
    inventory = {}
    def save(relative, data):
        path = safe_file(out, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as f:
            f.write(data)
        inventory[relative] = {"size": len(data), "sha256": sha(data)}
    records = []
    for container in containers:
        filename = container["fileName"]
        manifest, response = storage.manifest(filename)
        if versions is not None:
            expected = versions.get(filename)
            etag = response.headers.get('etag') or container.get('etag')
            if not expected or canonical(manifest) != canonical(expected['manifest']) or (expected.get('etag') and etag != expected['etag']):
                raise ToolError('Cloud save changed since download')
        prefix = "containers/" + quote(filename, safe=",._-")
        manifest_path = prefix + "/manifest.raw.json"
        save(manifest_path, response.content)
        record = {"container": container, "manifest_path": manifest_path,
                  "etag": response.headers.get("etag") or container.get("etag"),
                  "manifest_fingerprint": reference_fingerprint(manifest), "atoms": []}
        for ai, atom in enumerate(atoms_of(manifest)):
            data = storage.download(atom["atom"])
            if "size" in atom and atom["size"] != len(data):
                raise ToolError("Atom download size differs from manifest; backup incomplete")
            relative = f"{prefix}/atoms/{ai:04d}.bin"
            save(relative, data)
            record["atoms"].append({**atom, "path": relative, "size": len(data), "sha256": sha(data)})
        # Don't certify a mixture of old/new objects if the game synced during backup.
        again, rr = storage.manifest(filename)
        if canonical(again) != canonical(manifest) or (record["etag"] and rr.headers.get("etag") and record["etag"] != rr.headers["etag"]):
            raise ToolError("Container changed while downloading; backup incomplete, retry to a new directory")
        records.append(record)
    latest, _ = storage.list_containers()
    if selected is not None:
        latest = [c for c in latest if c['fileName'] in selected]
    if canonical(latest) != canonical(containers):
        raise ToolError("Container index changed during backup; backup incomplete")
    for name in ("title_metadata.json", "container-index.json"):
        raw = (out / name).read_bytes()
        inventory[name] = {"size": len(raw), "sha256": sha(raw)}
    result = {"schema": 1, "complete": True, "created_utc": now(), "target": target,
              "environment": storage.http.audit.environment, "containers": records, "files": inventory}
    if selected is not None:
        result['scope'] = {'kind': 'selected', 'containers': [c['fileName'] for c in containers]}
    write_json(out / "backup.json", result, exclusive=True)
    verify(out)
    return result


def verify(root):
    root = Path(root).resolve()
    result = read_json(root / "backup.json")
    if result.get("schema") != 1 or result.get("complete") is not True or not isinstance(result.get("files"), dict):
        raise ToolError("Backup is incomplete or has an unsupported schema")
    for relative, item in result["files"].items():
        path = safe_file(root, relative)
        raw = path.read_bytes()
        if len(raw) != item["size"] or sha(raw) != item["sha256"]:
            raise ToolError("Backup integrity mismatch: " + relative)
    if read_json(root / "title_metadata.json") != result["target"]:
        raise ToolError("Backup target metadata mismatch")
    names = set()
    for c in result["containers"]:
        name = c["container"]["fileName"]
        if name in names or c["manifest_path"] not in result["files"]:
            raise ToolError("Invalid backup container inventory")
        names.add(name)
        manifest = read_json(safe_file(root, c["manifest_path"]))
        atoms = atoms_of(manifest)
        if c["manifest_fingerprint"] != reference_fingerprint(manifest) or len(atoms) != len(c["atoms"]):
            raise ToolError("Backup manifest/reference mismatch")
        for a, saved in zip(atoms, c["atoms"]):
            if a["name"] != saved["name"] or a["atom"] != saved["atom"]:
                raise ToolError("Backup Atom reference mismatch")
            info = result["files"].get(saved["path"])
            if info != {"size": saved["size"], "sha256": saved["sha256"]}:
                raise ToolError("Backup Atom inventory mismatch")
            if "size" in a and a["size"] != saved["size"]:
                raise ToolError("Backup Atom size mismatch")
    scope = result.get('scope')
    if scope is not None and (scope.get('kind') != 'selected' or len(scope.get('containers', [])) != len(names) or set(scope['containers']) != names):
        raise ToolError('Backup scope differs from its container inventory')
    return result


def select_container(backup_data, filename):
    matches = [c for c in backup_data["containers"] if c["container"]["fileName"] == filename]
    if len(matches) != 1:
        raise ToolError("Select one exact container fileName from the backup index")
    return matches[0]
