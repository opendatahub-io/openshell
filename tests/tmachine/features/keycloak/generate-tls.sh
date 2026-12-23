# SPDX-License-Identifier: Apache-2.0

# A CA and Keycloak's serving certificate for its k3s Service name.
host=keycloak.keycloak.svc.cluster.local
mkdir -p "$out"
cd "$out"
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca-key.pem -out ca.pem -days 3650 \
  -subj '/CN=OpenShell test Keycloak CA' \
  -addext 'basicConstraints=critical,CA:TRUE' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign'
openssl req -new -newkey rsa:2048 -nodes -keyout tls.key -out tls.csr -subj "/CN=$host"
printf '%s\n' "subjectAltName=DNS:$host" 'basicConstraints=critical,CA:FALSE' \
  'keyUsage=critical,digitalSignature,keyEncipherment' 'extendedKeyUsage=serverAuth' > server.ext
openssl x509 -req -in tls.csr -CA ca.pem -CAkey ca-key.pem -set_serial 1 -days 3650 \
  -extfile server.ext -out tls.crt
rm -f ca-key.pem tls.csr server.ext
