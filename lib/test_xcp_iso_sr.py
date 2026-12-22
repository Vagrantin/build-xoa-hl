"""Unit tests for xcp_iso_sr: python3 -m unittest discover -s lib"""

import contextlib
import io
import json
import os
import tempfile
import unittest

import xcp_iso_sr as m

LIB = m.DEFAULT_ISO_SR_NAME
GIB = m.GIB
ALMA_ISO = 2985295872  # AlmaLinux-9-latest-x86_64-minimal.iso on 2026-12-22


def host_records(library=True, attached=True, used=2121728):
    """SR and PBD records shaped like the Dev host's JSON-RPC replies (2026-12-22)."""
    srs = {
        "OpaqueRef:local": {"name_label": "Local storage", "physical_size": 437908725760,
                            "physical_utilisation": 105851158528, "PBDs": ["OpaqueRef:p-local"]},
        "OpaqueRef:tools": {"name_label": "XCP-ng Tools", "physical_size": -1,
                            "physical_utilisation": -1, "PBDs": ["OpaqueRef:p-tools"]},
    }
    if library:
        srs["OpaqueRef:lib"] = {"name_label": LIB, "physical_size": 20957446144,
                                "physical_utilisation": used, "PBDs": ["OpaqueRef:p-lib"],
                                "other_config": {"xcp-hl-managed": "iso-store"}}
    pbds = {
        "OpaqueRef:p-local": {"currently_attached": True},
        "OpaqueRef:p-tools": {"currently_attached": True},
        "OpaqueRef:p-lib": {"currently_attached": attached, "host": "OpaqueRef:host",
                            "device_config": {"location": m.ISO_LIBRARY_DIR,
                                              "legacy_mode": "true"}},
    }
    return srs, pbds


def lsblk(library_mounted=True):
    """lsblk.py list_block_devices reply, shaped like the Dev host's (2026-12-22)."""
    parts = [{"kname": "sda1", "mountpoint": "/", "type": "part"},
             {"kname": "sda7", "mountpoint": m.ISO_LIBRARY_DIR if library_mounted else "",
              "type": "part"}]
    return json.dumps({"blockdevices": [{"kname": "sr0", "mountpoint": "", "type": "rom"},
                                        {"kname": "sda", "mountpoint": "", "type": "disk",
                                         "children": parts}]})


class FakeXapi:
    def __init__(self, srs, pbds, plugin=None):
        self.srs, self.pbds, self.calls = srs, pbds, []
        self.plugin = lsblk() if plugin is None else plugin

    def call(self, method, *params):
        self.calls.append(method)
        if method == "host.call_plugin":
            if isinstance(self.plugin, Exception):
                raise self.plugin
            return self.plugin
        return {
            "SR.get_all_records": lambda: self.srs,
            "PBD.get_all_records": lambda: self.pbds,
            "SR.scan": lambda: "",
            "SR.get_record": lambda: self.srs[params[0]],
        }[method]()


def quiet(fn, *args):
    with contextlib.redirect_stderr(io.StringIO()) as err:
        return fn(*args), err.getvalue()


class FindIsoLibrary(unittest.TestCase):
    def test_attached_library_is_chosen_with_its_free_space(self):
        srs, pbds = host_records()
        self.assertEqual(m.find_iso_library(srs, pbds, LIB, "Local storage"),
                         ("OpaqueRef:lib", 20957446144 - 2121728))

    def test_missing_library_falls_back(self):
        srs, pbds = host_records(library=False)
        self.assertIsNone(m.find_iso_library(srs, pbds, LIB, "Local storage"))
        self.assertIsNone(m.find_iso_library(srs, pbds, "", "Local storage"))

    def test_unattached_library_is_an_error_not_a_fallback(self):
        srs, pbds = host_records(attached=False)
        with self.assertRaises(m.IsoSrError) as e:
            m.find_iso_library(srs, pbds, LIB, "Local storage")
        self.assertIn("'XCP-HL ISO library' exists but is not attached", str(e.exception))
        self.assertIn("does not fall back to 'Local storage'", str(e.exception))
        self.assertIn("xe pbd-plug", str(e.exception))

    def test_duplicate_names_are_an_error(self):
        srs, pbds = host_records()
        srs["OpaqueRef:lib2"] = dict(srs["OpaqueRef:lib"])
        with self.assertRaisesRegex(m.IsoSrError, "2 SRs are named"):
            m.find_iso_library(srs, pbds, LIB, "Local storage")

    def test_unknown_size_reads_as_unknown(self):
        srs, _ = host_records()
        self.assertIsNone(m.sr_free_bytes(srs["OpaqueRef:tools"]))


class RequireIsoRoom(unittest.TestCase):
    def test_full_library_fails_with_sizes_and_the_fix(self):
        with self.assertRaises(m.IsoSrError) as e:
            m.require_iso_room(LIB, 2 * GIB, ALMA_ISO)
        msg = str(e.exception)
        self.assertIn("SR 'XCP-HL ISO library' has 2.0 GB free", msg)
        self.assertIn("the ISO needs 2.8 GB (2985295872 bytes)", msg)
        self.assertIn("xe vdi-destroy uuid=<uuid>", msg)
        self.assertIn("/var/opt/xen/xcp-hl-iso", msg)

    def test_enough_or_unknown_passes(self):
        m.require_iso_room(LIB, ALMA_ISO, ALMA_ISO)
        m.require_iso_room(LIB, None, ALMA_ISO)
        m.require_iso_room(LIB, 2 * GIB, None)


class Resolve(unittest.TestCase):
    def test_library_with_room(self):
        xapi = FakeXapi(*host_records())
        with tempfile.NamedTemporaryFile(suffix=".iso") as iso:
            iso.truncate(1024)
            iso.flush()
            chosen, _ = quiet(m.resolve, xapi, LIB, "Local storage", iso.name)
        self.assertEqual(chosen, LIB)
        self.assertIn("SR.scan", xapi.calls)

    def test_missing_library_falls_back_with_a_warning(self):
        xapi = FakeXapi(*host_records(library=False))
        chosen, err = quiet(m.resolve, xapi, LIB, "Local storage", "")
        self.assertEqual(chosen, "Local storage")
        self.assertIn("no SR named 'XCP-HL ISO library'", err)

    def test_full_library_fails(self):
        xapi = FakeXapi(*host_records(used=20957446144 - 1024))
        with tempfile.NamedTemporaryFile(suffix=".iso") as iso:
            iso.truncate(4096)
            iso.flush()
            with self.assertRaises(m.IsoSrError), contextlib.redirect_stderr(io.StringIO()):
                m.resolve(xapi, LIB, "Local storage", iso.name)

    def test_unmounted_library_fails_with_the_fix(self):
        xapi = FakeXapi(*host_records(), plugin=lsblk(library_mounted=False))
        with self.assertRaises(m.IsoSrError) as e, contextlib.redirect_stderr(io.StringIO()):
            m.resolve(xapi, LIB, "Local storage", "")
        msg = str(e.exception)
        self.assertIn("no partition is mounted on /var/opt/xen/xcp-hl-iso", msg)
        self.assertIn("mount /var/opt/xen/xcp-hl-iso", msg)
        self.assertNotIn("SR.scan", xapi.calls)

    def test_missing_plugin_skips_the_mount_check_with_a_warning(self):
        xapi = FakeXapi(*host_records(), plugin=RuntimeError("UNKNOWN_XENAPI_PLUGIN_FUNCTION"))
        chosen, err = quiet(m.resolve, xapi, LIB, "Local storage", "")
        self.assertEqual(chosen, LIB)
        self.assertIn("mount check of 'XCP-HL ISO library' skipped", err)

    def test_user_iso_sr_elsewhere_is_not_mount_checked(self):
        srs, pbds = host_records()
        del srs["OpaqueRef:lib"]["other_config"]
        pbds["OpaqueRef:p-lib"]["device_config"]["location"] = "/srv/isos"
        xapi = FakeXapi(srs, pbds, plugin=lsblk(library_mounted=False))
        chosen, _ = quiet(m.resolve, xapi, LIB, "Local storage", "")
        self.assertEqual(chosen, LIB)
        self.assertNotIn("host.call_plugin", xapi.calls)

    def test_empty_name_opts_out_silently(self):
        xapi = FakeXapi(*host_records())
        chosen, err = quiet(m.resolve, xapi, "", "Local storage", "")
        self.assertEqual((chosen, err), ("Local storage", ""))


class IsoSize(unittest.TestCase):
    def test_local_path_and_file_url(self):
        with tempfile.NamedTemporaryFile(suffix=".iso") as iso:
            iso.truncate(12345)
            iso.flush()
            self.assertEqual(m.iso_size(iso.name), 12345)
            self.assertEqual(m.iso_size("file://" + iso.name), 12345)
        self.assertIsNone(m.iso_size(os.path.join(tempfile.gettempdir(), "absent-xyz.iso")))
        self.assertIsNone(m.iso_size("ftp://example.invalid/x.iso"))

    def test_redirected_head_stays_head(self):
        handler = m._KeepHeadOnRedirect()
        req = m.urllib.request.Request("https://a.example/x.iso", method="HEAD")
        new = handler.redirect_request(req, None, 302, "Found", {}, "https://b.example/x.iso")
        self.assertEqual(new.get_method(), "HEAD")


class Builder(unittest.TestCase):
    """The setup script sources the helper and names the upload SR."""

    def test_setup_script_sets_sr_iso_name(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "scripts", "setup-xoa-builder.sh"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('lib/iso-sr.sh"', text)
        self.assertIn('"sr_iso_name": "${ISO_UPLOAD_SR}"', text)
        self.assertIn('"sr_name": "${SR_NAME}"', text)
        self.assertIn("ISO_UPLOAD_SR=$(resolve_iso_sr ", text)


if __name__ == "__main__":
    unittest.main()
