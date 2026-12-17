# Creating an environment

[config.nix](config.nix) defines the machines, environments and installers.
Core CI uses k3s. Choose the smallest change that supplies the missing setup.

## Add a base

For a different machine or cluster setup, copy `ubuntu-k3s` under `bases`.
For a new distro, define its image in [images.nix](images.nix) and register
its `name` and `base_image` under `machines` in [config.nix](config.nix).
Set the base's `machine` to that name, list setup playbooks in order and declare the files they read in
`inputs`. Changes to these inputs invalidate the cached setup disk.

## Extend a base

For extra setup on an existing base, follow [ipv6.nix](features/ipv6.nix).
Name the file `features/<feature>.nix`, select supported `bases` and list
setup playbooks and inputs. This creates `<base>-<feature>` for each base,
for example `ubuntu-k3s-ipv6`. Stage new files with `git add` so Nix sees them.
Services must start again when the cached disk boots.

## Add an installer

For a non-k3s installer, follow `binaries` in [config.nix](config.nix) and
its playbooks for artifact inputs and gateway registration. For k3s:

1. Add a `k3sInstaller` variant in [config.nix](config.nix), such as `k3s-otlp`.
   List fixture playbooks, Helm values in application order and exported variables.
2. Stage new charts, manifests and images in [k3s.yaml](ansible/playbooks/k3s.yaml).
   CI caches setup but rebuilds installers offline on every run.
3. Check that [openshell-k3s.yaml](ansible/playbooks/openshell-k3s.yaml) registers
   `openshell`. Publish [service settings](../support/README.md#environment-contract)
   in `/etc/openshell-test/env.d/<service>.env`, one literal
   `OPENSHELL_TEST_<NAME>=<value>` per line.

Try the new combination [without the matrix](../runner/README.md#run-without-the-matrix).

## Docker and Podman environments

For `binaries`, put a gateway with the Docker and Podman drivers compiled in,
such as `openshelld` from [desktop](https://github.com/ai-openshell/desktop),
at `artifacts/binaries/<target>/openshell-gateway`.
For gateway drop-ins, use the `gateway_overrides` role as in
[config-push.yaml](ansible/playbooks/config-push.yaml). k3s ignores these overrides.
