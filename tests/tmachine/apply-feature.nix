# SPDX-License-Identifier: Apache-2.0

{
  pkgs,
  mkLayer,
  fixtures,
  # Renders a k3s implementation's cluster fields (runtimes/k3s-fixture.nix).
  k3sFixture,
}:
let
  lib = pkgs.lib;
  commonFields = [
    "files"
    "dirs"
    "symlinks"
    "units"
    "nativeBuildInputs"
    "extraBuild"
    "images"
    "install"
  ];
  containerFields = [
    "name"
    "image"
    "ready"
    "ports"
    "env"
    "volumes"
    "args"
  ];
  engines = builtins.attrNames fixtures;
  runtimes = engines ++ [ "k3s" ];
  engineFields = commonFields ++ [
    "container"
    "driverSettings"
  ];
  # What a k3s implementation adds to the common fields; all of it relies on
  # k3s (its auto-apply directory, Helm controller and airgap images).
  clusterFields = [
    "namespace"
    "manifests"
    "helmChart"
    "ready"
    "setup"
    "airgapImages"
    "helmValues"
  ];
  runtimeFields = lib.genAttrs engines (_: engineFields) // {
    k3s = commonFields ++ clusterFields;
  };
  # Fields whose own fields are checked too.
  nestedFields.container = containerFields;

in
declaration: target:
let
  name = declaration.name or (throw "tmachine: a feature has no name");
  fail = msg: throw "tmachine: feature ${name}: ${msg}";
  body = removeAttrs declaration [ "name" ];
  fields = builtins.attrNames body;
  implementations = lib.intersectLists runtimes fields;
  runtimeSpecific = implementations != [ ];
  unexpected = lib.subtractLists runtimes fields;
  runtimeName =
    if target.runtime == null then "a base without a container runtime" else target.runtime;

  # Check field names without building any unselected implementation.
  validate =
    runtime: impl:
    let
      allowed = if runtime == null then commonFields else runtimeFields.${runtime};
      unknown = lib.subtractLists allowed (builtins.attrNames impl);
      prefix = if runtime == null then "" else "${runtime}.";
      nested = lib.filter (field: impl ? ${field}) (builtins.attrNames nestedFields);
      checkNested =
        field:
        let
          unknownNested = lib.subtractLists nestedFields.${field} (builtins.attrNames impl.${field});
        in
        if !builtins.isAttrs impl.${field} then
          fail "${prefix}${field} must be an attribute set"
        else if unknownNested != [ ] then
          fail "unknown ${field} field ${prefix}${field}.${builtins.head unknownNested}"
        else
          true;
    in
    if !builtins.isAttrs impl then
      fail "${runtime} must be an implementation attribute set"
    else if runtime == null && (impl ? container || impl ? driverSettings) then
      fail "put container and driverSettings inside a docker or podman implementation"
    else if unknown != [ ] then
      fail "unknown field ${prefix}${builtins.head unknown}"
    else if impl ? driverSettings && builtins.match "[a-z0-9][a-z0-9-]*" name == null then
      fail "${prefix}driverSettings requires a feature name matching ^[a-z0-9][a-z0-9-]*$"
    else if !builtins.all checkNested nested then
      false
    else if impl ? manifests && impl ? helmChart then
      fail "${prefix}manifests and ${prefix}helmChart both given; give one"
    else if !(impl ? namespace) && (impl ? helmChart || impl ? ready) then
      fail "${prefix}namespace is needed for a helmChart or ready workloads"
    else
      true;

  feature = if runtimeSpecific then body.${target.runtime} else body;
  container = feature.container or null;
  driverSettings = feature.driverSettings or null;

  containerSpec =
    if container == null then
      { }
    else
      fixtures.${target.runtime} {
        inherit container;
        inherit (target) rootless;
        archive = "${name}.tar";
      };

  driverFile = lib.optional (driverSettings != null) {
    path = "etc/openshell-test/gateway-overrides.d/${name}.toml";
    src = "${(pkgs.formats.toml { }).generate "${name}-gateway.toml" {
      openshell = {
        version = 2;
        drivers.${target.runtime} = driverSettings;
      };
    }}";
    mode = "0644";
  };

  clusterSpec = lib.optionalAttrs (target.runtime == "k3s") (k3sFixture {
    inherit name;
    cluster = lib.getAttrs (lib.intersectLists clusterFields (builtins.attrNames feature)) feature;
  });

  files =
    feature.files or [ ] ++ containerSpec.files or [ ] ++ clusterSpec.files or [ ] ++ driverFile;
  dirs = feature.dirs or [ ] ++ containerSpec.dirs or [ ];
  symlinks = feature.symlinks or [ ];
  units = feature.units or [ ] ++ containerSpec.units or [ ] ++ clusterSpec.units or [ ];
  empty = files == [ ] && dirs == [ ] && symlinks == [ ] && units == [ ];
in
if runtimeSpecific && unexpected != [ ] then
  fail "only runtime implementations may appear beside name; unexpected ${lib.concatStringsSep ", " unexpected}"
else if runtimeSpecific && !builtins.elem target.runtime implementations then
  fail "runs on ${lib.concatStringsSep " or " implementations}, not ${runtimeName}"
else
  assert
    if runtimeSpecific then
      builtins.all (rt: validate rt body.${rt}) implementations
    else
      validate null body;
  {
    inherit name;
    layers = lib.optional (!empty) (mkLayer {
      name =
        "feature-${name}"
        + lib.optionalString runtimeSpecific "-${target.runtime}${lib.optionalString target.rootless "-rootless"}";
      inherit
        files
        dirs
        symlinks
        units
        ;
      nativeBuildInputs = feature.nativeBuildInputs or [ ];
      extraBuild = feature.extraBuild or "";
    });
    images =
      feature.images or [ ]
      ++ lib.optional (container != null) {
        path = "${name}.tar";
        src = container.image;
      }
      ++ clusterSpec.images or [ ];
    install = feature.install or null;
    # OpenShell chart values, which mkEnvironment checks don't collide with
    # another feature's.
    helmValues = clusterSpec.helmValues or { };
  }
