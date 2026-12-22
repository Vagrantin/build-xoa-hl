# shellcheck shell=bash
# Sourced by scripts/setup-xoa-builder.sh: picks the SR Packer uploads the ISO to (sr_iso_name).
# Copied from Vagrantin/setupxcpvm lib/iso-sr.sh. Rule and options: lib/README.md.

ISO_SR_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SR_ISO_NAME="${SR_ISO_NAME-XCP-HL ISO library}"

# resolve_iso_sr <fallback SR> <ISO URL or path>: prints the SR, or fails with the fix.
resolve_iso_sr() {
    if [ "${VALIDATE_ONLY:-false}" = true ]; then
        echo "VALIDATE_ONLY=true: ISO SR not checked on the host" >&2
        echo "${SR_ISO_NAME:-$1}"
        return 0
    fi
    XCPNG_PASSWORD="${XCPNG_PASSWORD:-}" python3 -I "${ISO_SR_LIB}/xcp_iso_sr.py" \
        --host "${XCPNG_IP}" --user "${XCPNG_USER:-root}" \
        --iso-sr "${SR_ISO_NAME}" --fallback "$1" --iso "$2"
}
