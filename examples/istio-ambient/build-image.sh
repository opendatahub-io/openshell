#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
cd "$ROOT"
case "$(uname -m)" in
  arm64|aarch64) ambient_target=aarch64-unknown-linux-gnu ;;
  x86_64) ambient_target=x86_64-unknown-linux-gnu ;;
  *) echo 'unsupported host architecture' >&2; exit 1 ;;
esac
CARGO_TARGET_DIR="$ROOT/target" cargo zigbuild --manifest-path examples/istio-ambient/Cargo.toml \
  --target "${ambient_target}.2.28" --release
mkdir -p examples/istio-ambient/.build
cp "target/$ambient_target/release/openshell-istio-ambient" examples/istio-ambient/.build/istio-ambient
docker build -f examples/istio-ambient/Dockerfile -t "${ISTIO_AMBIENT_IMAGE:-openshell/istio-ambient:dev}" .
