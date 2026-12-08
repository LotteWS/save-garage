# Copyright (C) 2026 LotteWS. GNU GPL v3; see LICENSE.
from __future__ import annotations

import copy
import json
import re
import uuid
from urllib.parse import quote, urlencode, urlsplit, parse_qsl, urlunsplit

from .common import ToolError, canonical, require_gta6, sha


def _build_headers(*, url, xsts_token, pfn, contract_version, accept_language, signer):
    headers = {'Authorization':xsts_token.authorization_header(),
               'x-xbl-contract-version':contract_version,'Accept':'application/json, */*',
               'Accept-Language':accept_language}
    if pfn:headers['x-xbl-pfn']=pfn
    return headers

BASE = "https://titlestorage.xboxlive.com"


def atoms_of(manifest):
    raw = manifest.get("atoms", manifest.get("Atoms"))
    result = []
    if isinstance(raw, dict):
        result = [{"name": n, "atom": a} for n, a in raw.items()]
    elif isinstance(raw, list):
        for item in raw:
            x = copy.deepcopy(item)
            x["name"] = x.get("name", x.get("Name"))
            x["atom"] = x.get("atom", x.get("Atom"))
            if "Size" in x and "size" not in x:
                x["size"] = x["Size"]
            result.append(x)
    else:
        raise ToolError("Unknown manifest atoms shape")
    names = set()
    for a in result:
        if not isinstance(a.get("name"), str) or not a["name"] or a["name"] in names:
            raise ToolError("Missing or duplicate Atom names")
        names.add(a["name"])
        if not isinstance(a.get("atom"), str) or not re.fullmatch(r"[0-9A-Fa-f-]{36}(?:,binary)?", a["atom"]):
            raise ToolError("Invalid Atom identifier")
        try:
            uuid.UUID(a["atom"].split(",")[0])
        except ValueError as exc:
            raise ToolError("Invalid Atom UUID") from exc
        if "size" in a and (not isinstance(a["size"], int) or a["size"] < 0):
            raise ToolError("Invalid Atom size")
    return result


def reference_fingerprint(manifest):
    return sha(canonical(sorted([(x["name"], x["atom"]) for x in atoms_of(manifest)])))


def rebuild_manifest(manifest, replacements):
    """Keep the wire shape and all unknown/version fields, changing only targeted refs/sizes."""
    result = copy.deepcopy(manifest)
    key = "atoms" if "atoms" in result else "Atoms"
    raw = result[key]
    if isinstance(raw, dict):
        for name, change in replacements.items():
            if name not in raw:
                raise ToolError("Replacement would add an unbacked object")
            raw[name] = change["atom"]
    else:
        found = set()
        for item in raw:
            name = item.get("name", item.get("Name"))
            if name in replacements:
                change = replacements[name]
                item["atom" if "atom" in item else "Atom"] = change["atom"]
                item["size" if "Size" not in item else "Size"] = change["size"]
                found.add(name)
        if found != set(replacements):
            raise ToolError("Replacement would add an unbacked object")
    atoms_of(result)
    return result


class Storage:
    def __init__(self, transport, identity, target, *, base=BASE, contract="107", update_method="PUT"):
        self.http, self.identity, self.target = transport, identity, target
        self.base, self.contract, self.update_method = base.rstrip("/"), contract, update_method
        if self.base != BASE:
            raise ToolError("Live service base must be Microsoft's title storage endpoint")
        require_gta6(target)
        identity.validate()
        if target.get("xuid") and target["xuid"] != identity.xuid:
            raise ToolError("Metadata belongs to another Xbox account")
        self.root = f"{self.base}/connectedstorage/users/xuid({identity.xuid})/scids/{target['scid']}"
        self.lock_ext = None
        transport.audit.emit(stage="TargetContext", xuid=identity.xuid, scid=target["scid"], pfn=target["pfn"],
                             contract=contract, sandbox=identity.sandbox, relying_party=identity.relying_party,
                             device_present=identity.device_present, signed=identity.signer is not None or getattr(identity, 'native_signing', False),
                             update_method=update_method)

    def call(self, method, suffix="", *, stage, body=None, expected=(200,), retry=False, extra=None, response_limit=None):
        self.identity.validate()
        url = self.root + suffix
        payload = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
        auth = self.identity.token.authorization_header()
        headers = _build_headers(url=url, xsts_token=self.identity.token, pfn=self.target["pfn"],
                                 contract_version=self.contract, accept_language="en-US", signer=None)
        headers.update({"Accept-Encoding": "identity", "MS-CV": self.correlation()})
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self.lock_ext:
            headers["x-xbl-lock-ext"] = self.lock_ext
        headers.update(extra or {})
        if self.identity.signer:
            headers["Signature"] = self.identity.signer.sign_request(method=method, url=url,
                                        body=payload or b"", authorization=auth)
        options = {'response_limit': response_limit} if response_limit is not None else {}
        return self.http.request(method, url, stage=stage, headers=headers, data=payload,
                                 expected=expected, retry=retry, **options)

    @staticmethod
    def correlation():
        import base64
        return base64.b64encode(uuid.uuid4().bytes).decode().rstrip("=") + ".0"

    def list_containers(self):
        pages, containers, seen = [], [], set()
        token = None
        for _ in range(1000):
            query = {"maxItems": "100"}
            if token:
                query["continuationToken"] = token
            r = self.call("GET", "?" + urlencode(query), stage="ListContainers", retry=True)
            p = r.json()
            pages.append({"payload": p, "raw_body_hex": r.content.hex()})
            batch = p.get("blobs")
            if not isinstance(batch, list):
                raise ToolError("Container index lacks blobs array")
            for c in batch:
                name = c.get("fileName")
                if not name or name in seen:
                    raise ToolError("Missing/duplicate container filename")
                seen.add(name)
                containers.append(c)
            token = (p.get("pagingInfo") or {}).get("continuationToken")
            if not token:
                return containers, pages
            if token in seen:
                raise ToolError("Repeated continuation token")
            seen.add(token)
        raise ToolError("Too many index pages")

    def manifest(self, filename):
        r = self.call("GET", "/" + quote(filename, safe=",._-"), stage="ReadManifest", retry=True)
        p = r.json()
        atoms_of(p)
        return p, r

    def download(self, atom):
        identifier = atom if "," in atom else atom + ",binary"
        return self.call("GET", "/" + quote(identifier, safe=",-"), stage="DownloadAtom", retry=True).content

    def preview(self, atom, size, partial=False):
        if not isinstance(size, int) or not 0 < size <= 4096:
            raise ToolError('Invalid preview size')
        identifier = atom if ',' in atom else atom + ',binary'
        extra = {'Range': f'bytes=0-{size - 1}'} if partial else None
        r = self.call('GET', '/' + quote(identifier, safe=',-'), stage='PreviewHeader',
                      expected=(200, 206, 400, 405, 416, 501), retry=True,
                      extra=extra, response_limit=size)
        if partial:
            if r.status_code != 206:
                return None
            match = re.fullmatch(r'bytes 0-(\d+)/(\d+)', r.headers.get('content-range', ''))
            if not match or int(match[1]) != size - 1 or int(match[2]) < size:
                return None
        elif r.status_code != 200:
            raise ToolError('Save header could not be read')
        if len(r.content) != size:
            raise ToolError('Invalid save preview length')
        return r.content

    def get_uri(self, atom, size):
        r = self.call("POST", "/atoms/" + atom, stage="GetBlobUri", body={"size": size}, expected=(200, 201))
        p = r.json()
        uri = p.get("blobUri", p.get("BlobUri"))
        if not uri:
            raise ToolError("GetBlobUri succeeded without an upload URL")
        from .transport import check_url
        try:
            allowed = isinstance(uri, str) and check_url(uri) == "blob"
        except ToolError:
            allowed = False
        if not allowed:
            raise ToolError("Untrusted BlobUri host; no data sent")
        return uri

    def acquire_lock(self):
        import base64
        self.lock_ext = base64.b64encode(uuid.uuid4().bytes).decode()
        try:
            return self.call("PUT", "/lock?" + urlencode({"friendlyName": "Xbox Save Transfer"}),
                             stage="AcquireLock", extra={"x-xbl-lock-ver": "1"}, expected=(200, 201)).json()
        except Exception:
            self.lock_ext = None
            raise

    def release_lock(self, uploaded=False):
        try:
            self.call("DELETE", "/lock?newSavesUploaded=" + str(uploaded).lower(),
                      stage="ReleaseLock", expected=(200, 204))
        finally:
            self.lock_ext = None

    def upload_atom(self, atom, data, progress, *, block_size=4 * 1024 * 1024):
        import base64
        import struct
        uri = self.get_uri(atom, len(data))
        progress("GetBlobUri", atom)
        ids = []
        for index, offset in enumerate(range(0, len(data), block_size)):
            block_id = base64.b64encode(struct.pack("<I", index)).decode()
            ids.append(block_id)
            u = urlsplit(uri)
            # Preserve SAS string byte-for-byte, appending only the block query parameters.
            query = u.query + ("&" if u.query else "") + urlencode({"comp": "block", "blockid": block_id})
            block_url = urlunsplit((u.scheme, u.netloc, u.path, query, ""))
            self.http.request("PUT", block_url, stage="UploadBlocks", data=data[offset:offset + block_size],
                              headers={"Content-Type": "application/octet-stream", "x-ms-blob-type": "BlockBlob"},
                              expected=(200, 201), retry=True)
            progress("UploadBlocks", atom, block=index)
        self.call("POST", f"/atoms/{atom}?commit=true", stage="CommitAtom",
                  body={"blockIds": ids, "size": len(data)}, expected=(200, 201, 204))
        progress("CommitAtom", atom)

    def update(self, container, manifest, etag):
        from .common import now
        name = container["fileName"]
        if not name.lower().endswith(",savedgame"):
            raise ToolError("Unknown savedGame filename suffix; refuse to guess update path")
        name = name[:-len(",savedGame")]
        query = urlencode({"clientFileTime": now(), "displayName": container.get("displayName", name)})
        # GET is often a name->GUID map, while both reviewed upload implementations use a list.
        # Archive keeps the original representation/metadata; wire update uses all named references.
        # The download address carries a ',binary' resource suffix; the update
        # schema takes the bare UUID, as does allocation/commit of an Atom.
        wire = {"atoms": [{"name": a["name"], "atom": a["atom"].split(",")[0]} for a in atoms_of(manifest)]}
        return self.call(self.update_method, "/savedgames/" + quote(name, safe="") + "?" + query,
                         stage="UpdateSavedGame", body=wire,
                         extra={"If-Match": etag}, expected=(200, 201, 204))
