#!/usr/bin/env python3
"""Pick the SR that Packer's xenserver-iso plugin uploads ISOs to (sr_iso_name); see lib/README.md.

Copied from Vagrantin/setupxcpvm lib/xcp_iso_sr.py; keep both copies in step.
"""

import argparse
import json
import math
import os
import ssl
import sys
import urllib.parse
import urllib.request

DEFAULT_ISO_SR_NAME = "XCP-HL ISO library"
ISO_LIBRARY_DIR = "/var/opt/xen/xcp-hl-iso"
GIB = 1024 ** 3


class IsoSrError(Exception):
    """The ISO SR exists but cannot take the upload."""


def sr_free_bytes(record):
    """Free bytes of an SR record, or None when XAPI reports an unknown size (-1)."""
    size, used = record.get("physical_size"), record.get("physical_utilisation")
    try:
        size, used = int(size), int(used)
    except (TypeError, ValueError):
        return None
    if size < 0 or used < 0:
        return None
    return max(size - used, 0)


def find_iso_library(srs, pbds, name, fallback):
    """Returns (sr_ref, free) for the ISO SR, or None to fall back. Raises IsoSrError."""
    if not name:
        return None
    named = [(ref, rec) for ref, rec in srs.items() if rec.get("name_label") == name]
    if not named:
        return None
    if len(named) > 1:
        raise IsoSrError(
            f"{len(named)} SRs are named {name!r}; Packer needs a unique ISO SR name. "
            "Rename the extra ones or set SR_ISO_NAME"
        )
    ref, rec = named[0]
    attached = any(pbds.get(p, {}).get("currently_attached") is True for p in rec.get("PBDs", []))
    if not attached:
        raise IsoSrError(
            f"SR {name!r} exists but is not attached (no plugged PBD), so the ISO cannot be "
            f"uploaded there. The build does not fall back to {fallback!r} for an SR that "
            f"exists. Plug it with `xe pbd-plug uuid=<PBD uuid>` (see `xe pbd-list "
            f"sr-name-label=\"{name}\"`) and run again"
        )
    return ref, sr_free_bytes(rec)


def require_iso_room(name, free, iso_bytes):
    """Raises IsoSrError when the SR is known to lack room; an unknown size passes."""
    if free is None or iso_bytes is None or free >= iso_bytes:
        return
    raise IsoSrError(
        f"SR {name!r} has {math.floor(free / GIB * 10) / 10:.1f} GB free but the ISO needs "
        f"{math.ceil(iso_bytes / GIB * 10) / 10:.1f} GB ({iso_bytes} bytes). The build does "
        "not fall back to another SR when the ISO SR exists. Free space by deleting ISOs you "
        f"no longer need: `xe vdi-list sr-name-label=\"{name}\" params=uuid,name-label,"
        "virtual-size`, then `xe vdi-destroy uuid=<uuid>` (on the built-in library the files "
        f"are in {ISO_LIBRARY_DIR}; run `xe sr-scan` after removing one by hand), then run again"
    )


def library_mount(rec, pbds):
    """(host ref, directory) of an attached built-in library PBD, else None."""
    for p in rec.get("PBDs", []):
        pbd = pbds.get(p, {})
        location = (pbd.get("device_config") or {}).get("location", "")
        managed = (rec.get("other_config") or {}).get("xcp-hl-managed") == "iso-store"
        if pbd.get("currently_attached") is True and (managed or location == ISO_LIBRARY_DIR):
            return pbd.get("host"), location or ISO_LIBRARY_DIR
    return None


def mountpoints(lsblk):
    """Every non-empty mountpoint in the lsblk.py plugin reply, children included."""
    found, todo = set(), list(json.loads(lsblk).get("blockdevices", []))
    while todo:
        dev = todo.pop()
        if dev.get("mountpoint"):
            found.add(dev["mountpoint"])
        todo.extend(dev.get("children") or [])
    return found


def require_mounted(name, directory, mounts):
    """Raises IsoSrError when the library's partition is not mounted on its directory."""
    if directory in mounts:
        return
    raise IsoSrError(
        f"SR {name!r} is attached but no partition is mounted on {directory}, so an upload "
        "would fill the dom0 root filesystem. The build does not fall back to another SR "
        f"when the ISO SR exists. On the host run `mount {directory}` (it is in /etc/fstab), "
        f"then `xe sr-scan uuid=$(xe sr-list name-label=\"{name}\" --minimal)`, and run again"
    )


class _KeepHeadOnRedirect(urllib.request.HTTPRedirectHandler):
    # urllib turns a redirected HEAD into a GET, which would download the ISO.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.method = req.get_method()
        return new


def iso_size(iso):
    """Size of a local ISO or a URL (HEAD Content-Length), or None when unknown."""
    parsed = urllib.parse.urlparse(iso)
    if parsed.scheme in ("", "file"):
        path = urllib.parse.unquote(parsed.path) if parsed.scheme == "file" else iso
        try:
            return os.path.getsize(path)
        except OSError:
            return None
    if parsed.scheme not in ("http", "https"):
        return None
    opener = urllib.request.build_opener(_KeepHeadOnRedirect())
    try:
        with opener.open(urllib.request.Request(iso, method="HEAD"), timeout=30) as res:
            length = res.headers.get("Content-Length")
            return int(length) if length and length.isdigit() else None
    except (OSError, ValueError):
        return None


class Xapi:
    """Minimal XAPI JSON-RPC client; hosts use self-signed certificates, as Packer accepts."""

    def __init__(self, host):
        self.url = f"https://{host}/jsonrpc"
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.session = None

    def call(self, method, *params):
        args = [self.session, *params] if self.session else list(params)
        body = json.dumps({"jsonrpc": "2.0", "method": method, "params": args, "id": 1})
        req = urllib.request.Request(
            self.url, body.encode(), {"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, context=self.ctx, timeout=60) as res:
            reply = json.load(res)
        if reply.get("error"):
            raise RuntimeError(f"XAPI {method} failed: {reply['error']}")
        return reply.get("result")


def resolve(xapi, name, fallback, iso):
    """The SR name to put in sr_iso_name. Raises IsoSrError when the ISO SR cannot take it."""
    srs = xapi.call("SR.get_all_records")
    pbds = xapi.call("PBD.get_all_records")
    found = find_iso_library(srs, pbds, name, fallback)
    if found is None:
        if name:
            print(f"WARNING: no SR named {name!r} on this host: ISOs go to {fallback!r}",
                  file=sys.stderr)
        return fallback
    ref, free = found
    mount = library_mount(srs[ref], pbds)
    if mount:
        try:
            reply = xapi.call("host.call_plugin", mount[0], "lsblk.py", "list_block_devices", {})
            mounts = mountpoints(reply)
        except (OSError, RuntimeError, ValueError, AttributeError) as e:
            print(f"WARNING: mount check of {name!r} skipped, lsblk.py plugin failed: {e}",
                  file=sys.stderr)
        else:
            require_mounted(name, mount[1], mounts)
    try:
        xapi.call("SR.scan", ref)  # XAPI only updates physical_utilisation on a scan
        free = sr_free_bytes(xapi.call("SR.get_record", ref))
    except (OSError, RuntimeError) as e:
        print(f"WARNING: SR.scan of {name!r} failed, using its last known size: {e}",
              file=sys.stderr)
    size = iso_size(iso) if iso else None
    if free is None or size is None:
        print(f"WARNING: free space check of {name!r} skipped (ISO size {size}, SR free {free})",
              file=sys.stderr)
    require_iso_room(name, free, size)
    return name


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", required=True)
    p.add_argument("--user", default="root")
    p.add_argument("--password-env", default="XCPNG_PASSWORD")
    p.add_argument("--iso-sr", default=DEFAULT_ISO_SR_NAME, help='"" sends ISOs to --fallback')
    p.add_argument("--fallback", required=True, help="the builder's sr_name")
    p.add_argument("--iso", default="", help="ISO URL or local path, for the free space check")
    a = p.parse_args(argv)

    xapi = Xapi(a.host)
    try:
        xapi.session = xapi.call("session.login_with_password", a.user,
                                 os.environ.get(a.password_env, ""), "1.0", "build-xoa-hl")
        chosen = resolve(xapi, a.iso_sr, a.fallback, a.iso)
    except IsoSrError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError) as e:
        print(f"ERROR: cannot read the SRs of {a.host} over XAPI: {e}", file=sys.stderr)
        return 1
    finally:
        if xapi.session:
            try:
                xapi.call("session.logout")
            except (OSError, RuntimeError):
                pass
    print(f"ISO uploads on {a.host} go to SR {chosen!r}", file=sys.stderr)
    print(chosen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
