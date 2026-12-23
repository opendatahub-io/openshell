# SPDX-License-Identifier: Apache-2.0

# A gateway trusting an additional destination CA whose key the tests read,
# for the additional-ca suites and the Docker driver suite in
# ai-openshell/desktop.
{ pkgs, tmachineLib, ... }:
let
  configMap = "openshell-test-additional-ca";
  ca = pkgs.runCommand "openshell-test-additional-ca" {
    inherit configMap;
    nativeBuildInputs = [
      pkgs.openssl
      pkgs.jq
    ];
  } (builtins.readFile ./generate-ca.sh);
  caFile = {
    path = "etc/openshell-test/additional-ca/ca.pem";
    src = "${ca}/ca.pem";
    mode = "0644";
  };
  keyFile = {
    path = "etc/openshell-test/additional-ca/ca-key.pem";
    src = "${ca}/ca-key.pem";
    mode = "0600";
    uid = 1000;
    gid = 1000;
  };
  caEnv = tmachineLib.testEnvFile "additional-ca" {
    OPENSHELL_TEST_ADDITIONAL_CA_CERT = "/${caFile.path}";
    OPENSHELL_TEST_ADDITIONAL_CA_KEY = "/${keyFile.path}";
  };
  local.files = [
    caFile
    keyFile
    (tmachineLib.gatewayOverrideFile "additional-ca" ''
      [openshell.supervisor.network]
      additional_ca_bundle = "/${caFile.path}"
    '')
    caEnv
  ];
in
{
  name = "additional-ca";
  docker = local;
  podman = local;
  # Supervisors get the CA from a ConfigMap, and the gateway trusts it too,
  # for token endpoints tests serve on the node (provider-refresh).
  k3s = {
    files = [
      caFile
      keyFile
      caEnv
    ];
    namespace = "openshell";
    manifests = [ "${ca}/configmap.json" ];
    helmValues = {
      supervisor.network.additionalCaConfigMapName = configMap;
      # The gateway trusts only this CA for its own outbound TLS.
      server = {
        extraEnv = [
          {
            name = "SSL_CERT_FILE";
            value = "/etc/openshell-test-additional-ca/ca.crt";
          }
        ];
        extraVolumes = [
          {
            name = "openshell-test-additional-ca";
            configMap.name = configMap;
          }
        ];
        extraVolumeMounts = [
          {
            name = "openshell-test-additional-ca";
            mountPath = "/etc/openshell-test-additional-ca";
            readOnly = true;
          }
        ];
      };
    };
  };
}
