# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Keycloak plus a gateway that signs users in with it, for the oidc-auth
# suite. testkit connects as an mTLS operator. On Docker the gateway's
# systemd user unit serves mTLS and an ExecStartPre makes its client
# certificate an operator's. On k3s the installer must serve mTLS with no
# unauthenticated users (k3s-tls), and the chart uses the TLS Secrets
# k3s-tls-secrets.sh makes.
args@{ pkgs, tmachineLib, ... }:
let
  plainUsers = tmachineLib.testEnvFile "oidc" {
    OPENSHELL_TEST_KEYCLOAK_USER_USERNAME = "user@test";
    OPENSHELL_TEST_KEYCLOAK_USER_PASSWORD = "user";
    OPENSHELL_TEST_KEYCLOAK_USER_B_USERNAME = "user-b@test";
    OPENSHELL_TEST_KEYCLOAK_USER_B_PASSWORD = "user-b";
  };
  tlsSecrets = pkgs.runCommand "openshell-test-oidc-tls-secrets" {
    nativeBuildInputs = [
      pkgs.openssl
      pkgs.coreutils
    ];
  } (builtins.readFile ./k3s-tls-secrets.sh);
in
[
  (import ../keycloak args)
  {
    name = "oidc";
    docker = {
      dirs = tmachineLib.homeDirs "home/tmachine/.config/systemd/user/openshell-gateway.service.d";
      files = [
        {
          path = "usr/local/libexec/openshell-test/operator-client-cert";
          src = "${../../fixtures/operator-client-cert.sh}";
          mode = "0755";
        }
        {
          path = "home/tmachine/.config/systemd/user/openshell-gateway.service.d/oidc-operator.conf";
          content = "[Service]\nExecStartPre=/usr/local/libexec/openshell-test/operator-client-cert\n";
          uid = 1000;
          gid = 1000;
        }
        (tmachineLib.gatewayOverrideFile "oidc" (builtins.readFile ./gateway.toml))
        plainUsers
      ];
    };
    k3s = {
      files = [ plainUsers ];
      namespace = "openshell";
      manifests = [ "${tlsSecrets}/tls-secrets.yaml" ];
      helmValues.gatewayConfig = {
        "openshell.gateway.oidc" = {
          issuer = "https://keycloak.keycloak.svc.cluster.local/realms/openshell";
          audience = "openshell-cli";
          jwks_ttl_secs = 60;
          roles_claim = "realm_access.roles";
          admin_role = "openshell-admin";
          user_role = "openshell-user";
          scopes_claim = "scope";
        };
        "openshell.gateway.mtls_auth".operator_enabled = true;
      };
    };
  }
]
