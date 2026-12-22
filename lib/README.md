# ISO upload SR helper

Copied from Vagrantin/setupxcpvm `lib/`; keep both copies in step.

## ISO upload SR (`iso-sr.sh`, `xcp_iso_sr.py`)

Every XCP-HL host has a built-in ISO SR, `XCP-HL ISO library`: type `iso`,
directory `/var/opt/xen/xcp-hl-iso` on its own 20 GB partition, tagged
`other-config:xcp-hl-managed=iso-store`. `scripts/setup-xoa-builder.sh` uploads the
AlmaLinux ISO there, so ISOs stop piling up on `Local storage`.

The setup script sources `iso-sr.sh` and, before it writes the Packer
template, runs `resolve_iso_sr <VM disk SR> <ISO URL or path>`. The answer goes
into the xenserver-iso option `sr_iso_name`:

| On the target host | Result |
|---|---|
| `SR_ISO_NAME` exists, is attached and has room for the ISO | ISOs go there |
| No SR has that name (an older host, or another XCP-ng) | ISOs go to the VM disk SR (`SR_NAME`, default `Local storage`), with a warning |
| It exists but has less free space than the ISO | The build stops and prints the free space, the ISO size and how to free space |
| It exists but is not attached (PBD unplugged), or two SRs share the name | The build stops; plug the PBD or rename the SR |
| The built-in library is attached but its partition is not mounted on `/var/opt/xen/xcp-hl-iso` | The build stops: the upload would fill the dom0 root filesystem. Mount it and run `xe sr-scan` |

Details:

- `SR_ISO_NAME` defaults to `XCP-HL ISO library`. Set it in
  build.config to use another ISO SR, or to `""` to send ISOs to the VM disk SR.
- The ISO size comes from a `HEAD` request (redirects followed, still `HEAD`)
  or from the local file. The free space is read after an `SR.scan`. If either
  is unknown, the check is skipped with a warning.
- The helper reads the SRs over XAPI JSON-RPC with build.config's
  `XCPNG_IP`, `XCPNG_USER` and `XCPNG_PASSWORD`, the same access Packer uses.
  The password is passed in the environment, not on the command line.
- The mount check uses the stock XCP-ng `lsblk.py` XAPI plugin on the SR's
  host. It applies only to the built-in library (`other_config
  xcp-hl-managed=iso-store`, or the directory `/var/opt/xen/xcp-hl-iso`). On a
  host without the plugin it is skipped with a warning.
- With `VALIDATE_ONLY=true` the host is not contacted and the template gets
  `SR_ISO_NAME` as it is.
- The plugin puts every disk it uploads on `sr_iso_name`: the ISO, a
  `cd_files` CD or a `floppy_files` floppy. Upload, CD
  attach and floppy attach from the library were checked on the Dev host
  (2026-12-22). The VM disks stay on the VM disk SR.

Tests: `python3 -m unittest discover -s lib` (also run by `ci/check.sh`).
