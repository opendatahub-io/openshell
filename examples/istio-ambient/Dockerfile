# SPDX-License-Identifier: Apache-2.0
FROM gcr.io/distroless/base-nossl-debian13@sha256:f21fdfe4ede467d9ea8a6caaec1f8381ea4502243a3e8bb1c43df80c6fbaaeae
COPY --chmod=0555 examples/istio-ambient/.build/istio-ambient /istio-ambient
USER 10001:10001
ENTRYPOINT ["/istio-ambient"]
