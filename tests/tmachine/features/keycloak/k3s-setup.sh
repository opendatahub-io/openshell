#!/bin/sh
# SPDX-License-Identifier: Apache-2.0

# Let the node reach Keycloak by its Service name and trust its CA, then
# check the realm answers over HTTPS. default.nix fills in the Service name
# and its fixed address.
set -eu
host=@host@
grep -q " $host\$" /etc/hosts || echo "@address@ $host" >> /etc/hosts
/usr/sbin/update-ca-certificates
curl -fsS -o /dev/null --retry 60 --retry-delay 2 --retry-all-errors \
  "https://$host/realms/openshell/.well-known/openid-configuration"
