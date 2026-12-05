#!/usr/bin/env bash
# Write the test CA, certificates, and credentials to $TUYA2MQTT_INTEGRATION_DIR.
set -euo pipefail

work=${TUYA2MQTT_INTEGRATION_DIR:?set TUYA2MQTT_INTEGRATION_DIR to an empty directory}
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$work"
cd "$work"

key() {
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$1"
}

sign() {
  local name=$1 subject=$2 usage=$3
  key "$name.key"
  openssl req -new -key "$name.key" -subj "$subject" -out "$name.csr"
  openssl x509 -req -in "$name.csr" -CA ca.pem -CAkey ca.key -days 1 \
    -set_serial "0x$(openssl rand -hex 16)" -out "$name.pem" -extfile <(
      printf '%s\n' basicConstraints=critical,CA:FALSE authorityKeyIdentifier=keyid \
        subjectKeyIdentifier=hash "$usage"
    )
  rm "$name.csr"
}

key ca.key
openssl req -x509 -new -key ca.key -subj /CN=tuya2mqtt-test-ca -days 1 \
  -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign -out ca.pem
sign server /CN=localhost 'extendedKeyUsage=serverAuth
subjectAltName=DNS:localhost,IP:127.0.0.1'
sign client /CN=tuya2mqtt extendedKeyUsage=clientAuth

openssl rand -hex 24 >bridge.password
openssl rand -hex 24 >observer.password
openssl rand -hex 32 >jwt.secret
bridge_password=$(cat bridge.password)
observer_password=$(cat observer.password)

printf 'user_id,password,is_superuser\ntuya2mqtt,%s,false\nobserver,%s,false\n' \
  "$bridge_password" "$observer_password" >emqx-users.csv

cat >emqx-secrets.conf <<EOF
node.cookie = "$(openssl rand -hex 16)"
listeners.tcp.jwt.authentication = [
  {
    mechanism = jwt
    from = password
    use_jwks = false
    algorithm = hmac-based
    secret = "$(cat jwt.secret)"
    secret_base64_encoded = false
    verify_claims {username = "\${username}"}
  }
]
EOF

passwd() {
  docker compose -f "$here/compose.yaml" run --rm --no-deps -v "$work:/out" \
    --user "$(id -u):$(id -g)" --entrypoint mosquitto_passwd mosquitto "$@"
}
passwd -b -c /out/passwd tuya2mqtt "$bridge_password"
passwd -b /out/passwd observer "$observer_password"

# The broker containers run as other users, so they need read access.
chmod 0755 "$work"
chmod 0644 "$work"/*
