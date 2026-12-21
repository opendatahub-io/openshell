# SPDX-License-Identifier: Apache-2.0

# The CA, and a ConfigMap holding it for k3s (default.nix).
mkdir "$out"
cd "$out"
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out ca-key.pem
openssl req -x509 -new -key ca-key.pem -out ca.pem -days 3650 \
  -subj '/CN=OpenShell test additional CA' \
  -addext 'basicConstraints=critical,CA:TRUE' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign'
jq --null-input --rawfile ca ca.pem --arg name "$configMap" '{
  apiVersion: "v1",
  kind: "ConfigMap",
  metadata: {$name, namespace: "openshell"},
  data: {"ca.crt": $ca}
}' > configmap.json
