# SPDX-License-Identifier: Apache-2.0

# The gateway's TLS Secrets, made here instead of by the chart's certgen Job
# (which keeps no CA key), so the client certificate the test user connects
# with is an operator's (OU=operator) and keeps full access while the gateway
# also signs users in with OIDC. certgen skips Secrets that exist and adds
# only its JWT signing key.

openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out ca.key
openssl req -x509 -new -key ca.key -out ca.crt -days 3650 \
  -subj '/O=openshell/CN=openshell-ca' \
  -addext 'basicConstraints=critical,CA:TRUE' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign'

leaf() {
  name=$1 subject=$2 ext=$3
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$name.key"
  openssl req -new -key "$name.key" -subj "$subject" -out "$name.csr"
  printf '%s\n' "$ext" 'basicConstraints=critical,CA:FALSE' 'keyUsage=critical,digitalSignature' > "$name.ext"
  openssl x509 -req -in "$name.csr" -CA ca.crt -CAkey ca.key -set_serial "0x$(openssl rand -hex 16)" \
    -days 3650 -extfile "$name.ext" -out "$name.crt"
}

# The chart's default server names (openshell.defaultServerDnsNames) and
# 127.0.0.1.
leaf server '/O=openshell/CN=openshell-server' \
  'subjectAltName=DNS:openshell,DNS:openshell.openshell.svc,DNS:openshell.openshell.svc.cluster.local,DNS:localhost,DNS:openshell.localhost,DNS:*.openshell.localhost,DNS:host.docker.internal,DNS:host.containers.internal,IP:127.0.0.1
extendedKeyUsage=serverAuth'
leaf client '/O=openshell/OU=operator/CN=openshell-test-operator' 'extendedKeyUsage=clientAuth'

secret() {
  printf -- '---\napiVersion: v1\nkind: Secret\nmetadata:\n  name: %s\n  namespace: openshell\ntype: kubernetes.io/tls\ndata:\n' "$1"
  printf '  tls.crt: %s\n  tls.key: %s\n  ca.crt: %s\n' \
    "$(base64 -w0 < "$2.crt")" "$(base64 -w0 < "$2.key")" "$(base64 -w0 < ca.crt)"
}

mkdir -p "$out"
{
  secret openshell-server-tls server
  secret openshell-client-tls client
} > "$out/tls-secrets.yaml"
