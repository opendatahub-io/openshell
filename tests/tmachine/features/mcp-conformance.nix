# SPDX-License-Identifier: Apache-2.0

# The MCP conformance image in k3s and the upstream runner on the host, for
# the mcp-conformance suite.
{ ... }:
{
  bases = [ "ubuntu-k3s" ];
  setup = {
    playbooks = [ "ansible/playbooks/mcp-conformance.yaml" ];
    inputs = {
      mcp_conformance_image = "../../artifacts/images/openshell-e2e-mcp-conformance-dev.tar";
      mcp_conformance_runner = "../../artifacts/test-fixtures/mcp-conformance-runner.tar.gz";
    };
  };
}
