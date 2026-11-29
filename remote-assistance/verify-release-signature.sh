#!/usr/bin/env bash
set -euo pipefail

if (( $# != 1 )); then
    printf 'Uso: bash %s archivo.apk | --keystore\n' "$0" >&2
    exit 2
fi

expected=d47757640fd2c3252b6b3f5c5e9824f285316ef337227c9a44f048b1bbfb539d

if [[ "$1" == --keystore ]]; then
    : "${SCRCPY_KEYSTORE:?Configura el almacén de claves de publicación}"
    : "${SCRCPY_KEYSTORE_PASSWORD:?Configura la contraseña del almacén de publicación}"
    : "${SCRCPY_KEY_ALIAS:?Configura el alias de la clave de publicación}"
    : "${SCRCPY_KEY_PASSWORD:?Configura la contraseña de la clave de publicación}"

    fingerprint=$(keytool -exportcert -keystore "$SCRCPY_KEYSTORE" -alias "$SCRCPY_KEY_ALIAS" \
        -storepass:env SCRCPY_KEYSTORE_PASSWORD | sha256sum)
    actual=${fingerprint%% *}
    if [[ "$actual" != "$expected" ]]; then
        printf 'Almacén rechazado. La huella SHA-256 del alias es %s. Se esperaba %s.\n' "$actual" "$expected" >&2
        exit 1
    fi

    # A certificate alone can match. Signing a discarded CSR verifies that the private key is usable.
    keytool -certreq -keystore "$SCRCPY_KEYSTORE" -alias "$SCRCPY_KEY_ALIAS" \
        -storepass:env SCRCPY_KEYSTORE_PASSWORD -keypass:env SCRCPY_KEY_PASSWORD -file /dev/null
    printf 'Certificado permanente y acceso a la clave privada verificados.\n'
    exit 0
fi

sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
: "${sdk:?Configura ANDROID_HOME con Build Tools 36.0.0}"

certificates=$(LC_ALL=C "$sdk/build-tools/36.0.0/apksigner" verify --print-certs "$1")
actual=$(awk '/^Signer #[0-9]+ certificate SHA-256 digest:/ { print $NF }' <<<"$certificates")
if [[ "$actual" != "$expected" ]]; then
    printf 'APK rechazado. Se esperaba un único firmante SHA-256 %s.\n' "$expected" >&2
    printf 'Firmantes detectados: %s\n' "${actual:-ninguno}" >&2
    exit 1
fi
printf 'Firma de publicación verificada: %s\n' "$actual"
