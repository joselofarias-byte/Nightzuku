#!/usr/bin/env bash
set -euo pipefail
umask 022

usage() {
    cat >&2 <<'USAGE'
Uso: bash publish-update-manifest.sh RUTA_APK_FIRMADA URL_HTTPS_APK [NOTAS_VERSION] [RUTA_SALIDA] [--ed25519-key RUTA_PEM] [--key-id ID] [--expires-days DIAS]

Verifica criptográficamente la APK con el certificado permanente de JolufaSoft Remote,
extrae versionName, versionCode, minSdk y SHA-256, y genera el manifiesto oficial
/var/lib/jremote-login/updates/latest.json (o RUTA_SALIDA) de forma atómica.
Si se proporciona --ed25519-key, firma el payload canónico con Ed25519 e incluye keyId y expiresAt.
USAGE
}

if (( $# < 2 )); then
    usage
    exit 2
fi

apk=$1
apk_url=$2
shift 2

notes="Actualización oficial verificada de JolufaSoft Remote."
out="/var/lib/jremote-login/updates/latest.json"
ed25519_key=""
key_id="jremote-ed25519-2026"
expires_days="30"

pos_idx=0
while (( $# > 0 )); do
    case "$1" in
        --ed25519-key)
            ed25519_key="${2:?Falta ruta de clave privada Ed25519}"
            shift 2
            ;;
        --key-id)
            key_id="${2:?Falta key-id}"
            shift 2
            ;;
        --expires-days)
            expires_days="${2:?Falta expires-days}"
            shift 2
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            if (( pos_idx == 0 )); then
                notes=$1
            elif (( pos_idx == 1 )); then
                out=$1
            else
                usage
                exit 2
            fi
            pos_idx=$((pos_idx + 1))
            shift
            ;;
    esac
done

src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

[[ -f "$apk" ]] || { printf 'No existe la APK: %s\n' "$apk" >&2; exit 2; }
[[ "$apk_url" == https://* ]] || { printf 'La URL debe usar HTTPS: %s\n' "$apk_url" >&2; exit 2; }
[[ "$expires_days" =~ ^[0-9]+$ && "$expires_days" -ge 1 && "$expires_days" -le 365 ]] || {
    printf 'expires-days inválido: %s\n' "$expires_days" >&2
    exit 2
}

bash "$src/verify-release-signature.sh" "$apk"

sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
aapt_bin=""
if [[ -n "$sdk" && -x "$sdk/build-tools/36.0.0/aapt" ]] && "$sdk/build-tools/36.0.0/aapt" version >/dev/null 2>&1; then
    aapt_bin="$sdk/build-tools/36.0.0/aapt"
elif command -v aapt2 >/dev/null 2>&1; then
    aapt_bin="$(command -v aapt2)"
elif [[ -x /data/data/com.termux/files/usr/bin/aapt2 ]]; then
    aapt_bin="/data/data/com.termux/files/usr/bin/aapt2"
else
    printf 'No se encontró aapt ni aapt2 ejecutable.\n' >&2
    exit 1
fi

badging=$("$aapt_bin" dump badging "$apk")
version=$(sed -nE "s/^package: .*versionName='([^']+)'.*/\1/p" <<<"$badging")
version_code=$(sed -nE "s/^package: .*versionCode='([0-9]+)'.*/\1/p" <<<"$badging")
min_sdk=$(sed -nE "s/^sdkVersion:'([0-9]+)'/\1/p" <<<"$badging")
min_sdk=${min_sdk:-26}
sha256=$(sha256sum "$apk" | awk '{print $1}')

[[ -n "$version" && "$version_code" =~ ^[0-9]+$ ]] || {
    printf 'No se pudieron extraer versionName/versionCode de %s\n' "$apk" >&2
    exit 1
}

mkdir -p "$(dirname -- "$out")"
tmp=$(mktemp "$(dirname -- "$out")/.latest.json.XXXXXXXX")
payload_tmp=$(mktemp)
sig_tmp=$(mktemp)
trap 'rm -f -- "$tmp" "$payload_tmp" "$sig_tmp"' EXIT

now_epoch=$(date -u +%s)
expires_epoch=$((now_epoch + expires_days * 86400))
cert_sha="2543ca33493683c767852a2bd82f5dd9a53a4950ec5eed2b4727da080faaefa4"
canonical="${version}|${version_code}|${min_sdk}|${sha256}|${cert_sha}|${apk_url}|${key_id}|${expires_epoch}"
signature=""
signature_alg=""

if [[ -n "$ed25519_key" ]]; then
    [[ -f "$ed25519_key" ]] || { printf 'No existe la clave Ed25519: %s\n' "$ed25519_key" >&2; exit 2; }
    printf '%s' "$canonical" > "$payload_tmp"
    openssl pkeyutl -sign -inkey "$ed25519_key" -rawin -in "$payload_tmp" -out "$sig_tmp"
    signature=$(base64 -w 0 "$sig_tmp" 2>/dev/null || base64 "$sig_tmp" | tr -d '\n')
    signature_alg="Ed25519"
fi

python3 - "$version" "$version_code" "$min_sdk" "$sha256" "$apk_url" "$notes" "$key_id" "$expires_epoch" "$signature_alg" "$signature" "$tmp" <<'PY'
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

version, code, min_sdk, sha256, url, notes, key_id, expires_epoch, sig_alg, sig, out = sys.argv[1:]
manifest = {
    "version": version,
    "versionCode": int(code),
    "minSdk": int(min_sdk),
    "sha256": sha256.lower(),
    "apkUrl": url,
    "certSha256": "2543ca33493683c767852a2bd82f5dd9a53a4950ec5eed2b4727da080faaefa4",
    "keyId": key_id,
    "expiresAt": int(expires_epoch),
    "releaseNotes": notes,
    "publishedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
if sig_alg and sig:
    manifest["signatureAlg"] = sig_alg
    manifest["signature"] = sig
Path(out).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY

chmod 0644 "$tmp"
mv -f -- "$tmp" "$out"
rm -f -- "$payload_tmp" "$sig_tmp"
trap - EXIT
printf 'Manifiesto de actualización publicado: %s (v%s, versionCode=%s, firma=%s)\n' "$out" "$version" "$version_code" "${signature_alg:-ninguna}"
