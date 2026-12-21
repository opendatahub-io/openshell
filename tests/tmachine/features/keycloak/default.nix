# SPDX-License-Identifier: Apache-2.0

# Keycloak, for the keycloak-provider-refresh suite and, with the oidc
# feature, the oidc-auth suite. On Docker and Podman it serves plain HTTP on
# the VM's loopback. On k3s it runs in the cluster over HTTPS, with a CA the
# VM and the gateway trust.
{ pkgs, tmachineLib, ... }:
let
  realm = "/etc/openshell-test/keycloak/realm.json";
  image = tmachineLib.image {
    name = "quay.io/keycloak/keycloak";
    tag = "24.0";
    digest = "sha256:f8ade94c1d0ad2f2fa7734a455fee5392764f402c43ca35e9af6bf63a2541dc9";
    hash = {
      aarch64 = "sha256-Fmkj/HYrubOTvavja3zoUWx1qkNO/XPJhK6Rcy74b5Q=";
      x86_64 = "sha256-dUWtdXUREfz3Jf88TplNH8hvoxJ4eJbxjhcJ9yJhg/A=";
    };
  };
  testEnv = {
    OPENSHELL_TEST_KEYCLOAK_CLIENT_ID = "openshell-cli";
    OPENSHELL_TEST_KEYCLOAK_USERNAME = "admin@test";
    OPENSHELL_TEST_KEYCLOAK_PASSWORD = "admin";
  };
  local = {
    container = {
      name = "openshell-keycloak";
      inherit image;
      ports = [ "127.0.0.1:8180:8080" ];
      env = {
        KEYCLOAK_ADMIN = "admin";
        KEYCLOAK_ADMIN_PASSWORD = "admin";
      };
      volumes = [ "${realm}:/opt/keycloak/data/import/realm.json:ro" ];
      args = [
        "start-dev"
        "--import-realm"
      ];
      # Succeeds once Keycloak has imported the realm.
      ready = "curl -fsS -o /dev/null --retry 120 --retry-delay 1 --retry-all-errors http://127.0.0.1:8180/realms/openshell/.well-known/openid-configuration";
    };
    files = [
      (
        {
          path = "etc/openshell-test/keycloak/realm.json";
          src = "${../../../../scripts/keycloak-realm.json}";
        }
        // tmachineLib.containerFile
      )
      (tmachineLib.testEnvFile "keycloak" (
        testEnv // { OPENSHELL_TEST_KEYCLOAK_ISSUER = "http://127.0.0.1:8180/realms/openshell"; }
      ))
    ];
  };

  # In k3s: Keycloak's Service gets a fixed ClusterIP, in the range
  # Kubernetes keeps for static addresses, which the node resolves its name
  # to without cluster DNS (k3s-setup.sh).
  host = "keycloak.keycloak.svc.cluster.local";
  address = "10.43.15.80";
  tls = pkgs.runCommand "openshell-test-keycloak-tls" {
    nativeBuildInputs = [ pkgs.openssl ];
  } (builtins.readFile ./generate-tls.sh);
  k3s = {
    files = [
      {
        path = "etc/openshell-test/keycloak/realm.json";
        src = "${../../../../scripts/keycloak-realm.json}";
        mode = "0644";
      }
      {
        path = "etc/openshell-test/keycloak/tls/tls.crt";
        src = "${tls}/tls.crt";
        mode = "0644";
      }
      # Keycloak runs as uid 1000.
      {
        path = "etc/openshell-test/keycloak/tls/tls.key";
        src = "${tls}/tls.key";
        mode = "0600";
        uid = 1000;
        gid = 1000;
      }
      {
        path = "etc/openshell-test/keycloak/ca/ca.crt";
        src = "${tls}/ca.pem";
        mode = "0644";
      }
      # k3s-setup.sh adds it to the node's trust store.
      {
        path = "usr/local/share/ca-certificates/openshell-test-keycloak.crt";
        src = "${tls}/ca.pem";
        mode = "0644";
      }
      (tmachineLib.testEnvFile "keycloak" (
        testEnv // { OPENSHELL_TEST_KEYCLOAK_ISSUER = "https://${host}/realms/openshell"; }
      ))
    ];
    namespace = "keycloak";
    manifests = [
      (pkgs.replaceVars ./k3s.yaml {
        inherit address host;
        image = image.ref;
      })
    ];
    airgapImages = [ image ];
    ready = [ "deployment/keycloak" ];
    setup = pkgs.replaceVars ./k3s-setup.sh { inherit address host; };
    # The gateway trusts only the Keycloak CA for its own outbound TLS,
    # which covers OIDC discovery and the provider refresh token endpoint.
    helmValues.server = {
      extraEnv = [
        {
          name = "SSL_CERT_FILE";
          value = "/etc/openshell-test-keycloak/ca.crt";
        }
      ];
      extraVolumes = [
        {
          name = "openshell-test-keycloak-ca";
          hostPath = {
            path = "/etc/openshell-test/keycloak/ca";
            type = "Directory";
          };
        }
      ];
      extraVolumeMounts = [
        {
          name = "openshell-test-keycloak-ca";
          mountPath = "/etc/openshell-test-keycloak";
          readOnly = true;
        }
      ];
    };
  };
in
{
  name = "keycloak";
  docker = local;
  podman = local;
  inherit k3s;
}
