#!/bin/sh
# Generic Tapis ZIP-runtime launcher for Galaxy-authored job wrappers.
#
# Tapis runs this on the exec host (LS6) as the job's dynamic user. It receives
# the absolute path to the Galaxy-staged wrapper as the first appArg, then execs
# it. Galaxy owns the command line and container resolution; this launcher is
# deliberately generic so one registered app serves every tool.
#
# ACCEPT-vs-SIGN DECISION (design doc: "The launcher access model"):
#   Enforcement is keyed on the presence of a baked-in public key.
#   * NO public key in the app dir (and no GALAXY_TAPIS_PUBKEY) -> ACCEPT mode:
#     exec the wrapper unverified. This is the documented MVP posture -- the
#     launcher grants nothing beyond the LS6 shell access the user already has,
#     contingent on TACC confirming CWIC users hold ordinary shell/allocation
#     access.
#   * Public key present -> SIGN mode: a valid ed25519 signature over the
#     wrapper's sha256 is REQUIRED and we FAIL CLOSED. A missing signature file,
#     a bad signature, or no available verifier all REFUSE the exec. Rationale:
#     once an operator bakes in a key they have opted into enforcement; silently
#     skipping the check because a tool is missing would defeat the whole point.
#
# The signed value is the wrapper's lowercase sha256 hex string, matching
# galaxy.jobs.runners.util.tapis.signing.sign_wrapper. Signature is base64 in a sidecar file next
# to the wrapper (<wrapper>.sig), staged as the user alongside the wrapper.
set -eu

log() { echo "tapisjob_app: $*" >&2; }
die() { log "$*"; exit "${2:-1}"; }

exec_wrapper() {
    # Honor the wrapper's shebang (Galaxy's write_executable_script writes one).
    chmod +x "$WRAPPER" 2>/dev/null || true
    log "exec $WRAPPER"
    exec "$WRAPPER"
}

compute_sha256() {
    # Emit the lowercase hex digest only, matching signing.sha256_file_hex.
    _f=$1
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$_f" | cut -d' ' -f1
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$_f" | cut -d' ' -f1
    elif command -v openssl >/dev/null 2>&1; then
        openssl dgst -sha256 "$_f" | sed 's/^.*= *//'
    else
        return 1
    fi
}

# Verify the signature over $1 (the hex digest). Returns 0 verified, 1 invalid,
# 2 no usable verifier (fail closed in SIGN mode).
verify_sig() {
    _hex=$1
    # 1) python3 + cryptography -- byte-for-byte the same check as signing.verify.
    if command -v python3 >/dev/null 2>&1; then
        if python3 - "$PUBKEY" "$_hex" "$SIG_B64" <<'PY'
import sys, base64
try:
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.exceptions import InvalidSignature
except Exception:
    sys.exit(75)  # cryptography absent -> tell the shell to try the next verifier
pub_path, hexdigest, sig_b64 = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(pub_path, "rb") as fh:
        pub = load_pem_public_key(fh.read())
    if not isinstance(pub, Ed25519PublicKey):
        sys.exit(1)
    pub.verify(base64.b64decode(sig_b64), hexdigest.encode("ascii"))
except InvalidSignature:
    sys.exit(1)
except Exception:
    sys.exit(1)
sys.exit(0)
PY
        then
            return 0
        else
            _rc=$?
            [ "$_rc" = 75 ] || return 1  # python ran and rejected the signature
            # _rc==75: cryptography unavailable -> fall through to openssl.
        fi
    fi
    # 2) openssl pkeyutl (Ed25519 one-shot). -rawin is openssl 3.x; older 1.1.1
    #    takes the message via -in without -rawin, so try both.
    if command -v openssl >/dev/null 2>&1; then
        _tmp=$(mktemp -d)
        printf '%s' "$_hex" > "$_tmp/msg"
        if ! printf '%s' "$SIG_B64" | openssl base64 -d -A > "$_tmp/sig" 2>/dev/null; then
            rm -rf "$_tmp"
            return 1
        fi
        if openssl pkeyutl -verify -pubin -inkey "$PUBKEY" -rawin -in "$_tmp/msg" -sigfile "$_tmp/sig" >/dev/null 2>&1 \
            || openssl pkeyutl -verify -pubin -inkey "$PUBKEY" -in "$_tmp/msg" -sigfile "$_tmp/sig" >/dev/null 2>&1; then
            rm -rf "$_tmp"
            return 0
        fi
        rm -rf "$_tmp"
        return 1
    fi
    # 3) No verifier at all -> fail closed; enforcement was requested.
    return 2
}

WRAPPER=${1:-}
[ -n "$WRAPPER" ] || die "no wrapper path supplied as appArg" 2
[ -f "$WRAPPER" ] || die "wrapper not found: $WRAPPER" 2

# Tapis creates only execSystemExecDir / InputDir / OutputDir / archiveSystemDir.
# Galaxy's wrapper assumes its whole job-directory layout already exists (it does
# `cd working`, writes outputs/tool_stdout, etc.), so build the rest here.
# _tapisExecSystemOutputDir is the job/ tree -- the only thing that gets archived.
JOB_DIR=${_tapisExecSystemOutputDir:-}
if [ -n "$JOB_DIR" ]; then
    for _d in working outputs metadata; do
        mkdir -p "$JOB_DIR/$_d" || die "cannot create $JOB_DIR/$_d" 2
    done
    log "prepared job subdirs under $JOB_DIR"

    # Pre-create declared outputs. Galaxy creates zero-length output files
    # locally before a job runs and some tools depend on that (append mode, or
    # tools that only write on non-empty results); a missing file also makes
    # output collection fail for a reason that has nothing to do with the tool.
    # The runner stages this list at seal time -- one job-dir-relative path per
    # line. It lives in the INPUT dir, not here, so it is not archived back.
    # Absent list => nothing to pre-create, which is fine.
    _touch_list="${_tapisExecSystemInputDir:-}/galaxy_declared_outputs.txt"
    if [ -f "$_touch_list" ]; then
        while IFS= read -r _rel; do
            [ -n "$_rel" ] || continue
            case "$_rel" in /*|*..*) log "skipping unsafe output path: $_rel"; continue ;; esac
            mkdir -p "$(dirname -- "$JOB_DIR/$_rel")" 2>/dev/null || true
            : > "$JOB_DIR/$_rel" 2>/dev/null || log "could not pre-create $_rel"
        done < "$_touch_list"
        log "pre-created declared outputs from $_touch_list"
    fi
fi

# shellcheck disable=SC1007  # CDPATH= is a deliberate one-shot env assignment for cd
APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PUBKEY=${GALAXY_TAPIS_PUBKEY:-"$APP_DIR/galaxy_wrapper_pub.pem"}
SIGFILE=${GALAXY_TAPIS_WRAPPER_SIG:-"${WRAPPER}.sig"}

if [ ! -f "$PUBKEY" ]; then
    # ACCEPT mode -- signing not enabled by the operator.
    exec_wrapper
fi

# SIGN mode -- fail closed from here.
[ -f "$SIGFILE" ] || die "signing enabled (pubkey present) but no signature at $SIGFILE" 3
SIG_B64=$(tr -d ' \t\r\n' < "$SIGFILE") || die "cannot read signature file $SIGFILE" 3
[ -n "$SIG_B64" ] || die "empty signature file $SIGFILE" 3

HEX=$(compute_sha256 "$WRAPPER") || die "cannot compute wrapper sha256 (no sha256sum/shasum/openssl)" 3
[ -n "$HEX" ] || die "empty sha256 for wrapper $WRAPPER" 3

if verify_sig "$HEX"; then
    log "wrapper signature verified"
    exec_wrapper
else
    _rc=$?
    if [ "$_rc" = 2 ]; then
        die "signing enabled but no verifier (python3+cryptography or openssl) available -- refusing" 3
    fi
    die "REFUSING to exec -- wrapper signature verification failed for $WRAPPER" 3
fi
