#!/usr/bin/env bash
set -euo pipefail
umask 022

if (( $# < 2 || $# > 4 )); then
    cat >&2 <<'USAGE'
Uso: bash publish-update-manifest.sh RUTA_APK_FIRMADA URL_HTTPS_APK [NOTAS_VERSION] [RUTA_SALIDA]

Verifica criptográficamente la APK con el certificado permanente de JolufaSoft Remote,
extrae versionName, versionCode, minSdk y SHA-256, y genera el manifiesto oficial
/var/lib/jremote-login/updates/latest.json (o RUTA_SALIDA) de forma atómica.
USAGE
    exit 2
fi

apk=$1
apk_url=$2
notes=${3:-"Actualización oficial verificada de JolufaSoft Remote."}
out=${4:-/var/lib/jremote-login/updates/latest.json}
src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

[[ -f "$apk" ]] || { printf 'No existe la APK: %s\n' "$apk" >&2; exit 2; }
[[ "$apk_url" == https://* ]] || { printf 'La URL debe usar HTTPS: %s\n' "$apk_url" >&2; exit 2; }

bash "$src/verify-release-signature.sh" "$apk"

sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
: "${sdk:?Configura ANDROID_HOME con Build Tools 36.0.0}"
badging=$("$sdk/build-tools/36.0.0/aapt" dump badging "$apk")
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
trap 'rm -f -- "$tmp"' EXIT

python3 - "$version" "$version_code" "$min_sdk" "$sha256" "$apk_url" "$notes" "$tmp" <<'PY'
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

version, code, min_sdk, sha256, url, notes, out = sys.argv[1:]
manifest = {
    "version": version,
    "versionCode": int(code),
    "minSdk": int(min_sdk),
    "sha256": sha256.lower(),
    "apkUrl": url,
    "certSha256": "2543ca33493683c767852a2bd82f5dd9a53a4950ec5eed2b4727da080faaefa4",
    "releaseNotes": notes,
    "publishedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
Path(out).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY

chmod 0644 "$tmp"
mv -f -- "$tmp" "$out"
trap - EXIT
printf 'Manifiesto de actualización publicado: %s (v%s, versionCode=%s)\n' "$out" "$version" "$version_code"
