#!/bin/zsh
set -eu
umask 077
cd "${0:A:h}/.."
rotate=0
if [[ "${1:-}" == "--rotate" ]]; then
  rotate=1
  shift
fi
device=${1:?Pass the unlocked iPhone device ID}
bundle_id=${WALK_IOS_BUNDLE_ID:-org.walkbridge.app}
port=${WALK_MAC_PORT:-18770}
root="$HOME/Library/Application Support/WalkLocal"
mkdir -p "$root"
host="$(scutil --get LocalHostName).local"
if [[ ! -s "$root/password" || "$rotate" == 1 ]]; then
  openssl rand -hex 32 > "$root/password"
fi
need_cert=0
if [[ ! -s "$root/phone.crt" || ! -s "$root/phone.key" || "$rotate" == 1 ]]; then
  need_cert=1
elif ! openssl x509 -in "$root/phone.crt" -noout -checkend 86400 >/dev/null 2>&1; then
  need_cert=1
elif ! openssl x509 -in "$root/phone.crt" -noout -ext subjectAltName 2>/dev/null | grep -Fq "DNS:$host"; then
  need_cert=1
fi
if [[ "$need_cert" == 1 ]]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 365 \
    -subj "/CN=$host" -addext "subjectAltName=DNS:$host" -addext 'extendedKeyUsage=serverAuth' \
    -keyout "$root/phone.key" -out "$root/phone.crt"
fi
tmp="$(mktemp -d)"
trap 'rm -r "$tmp"' EXIT
python3 - "$root" "$host" "$tmp" "$port" <<'PY'
import json, ssl, sys, base64
from pathlib import Path
root,host,tmp,port=sys.argv[1:]
port = int(port)
if not 1 <= port <= 65535:
    raise SystemExit("WALK_MAC_PORT must be between 1 and 65535.")
cert=ssl.PEM_cert_to_DER_cert((Path(root)/"phone.crt").read_text())
(Path(tmp)/"WalkPair.json").write_text(json.dumps(dict(
    url=f"https://{host}:{port}", certificate=base64.b64encode(cert).decode(),
    password=(Path(root)/"password").read_text().strip())))
PY
xcrun devicectl device copy to --device "$device" --domain-type appDataContainer \
  --domain-identifier "$bundle_id" --source "$tmp/WalkPair.json" --destination tmp/WalkPair.json
