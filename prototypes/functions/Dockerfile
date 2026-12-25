# The prototype of Baseveo/baseveo-docs#112. Never published.
FROM golang:1.27 AS build
WORKDIR /source
COPY supervisor .
RUN CGO_ENABLED=0 go build -trimpath -o /supervisor .

FROM debian:12-slim AS runtimes
ARG TARGETARCH
ARG GVISOR=20261225.0
ARG DENO=v2.9.10
RUN apt-get update -qq && apt-get install -qq -y --no-install-recommends bzip2 ca-certificates curl unzip >/dev/null
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) arch=x86_64; \
        gvisor=62c1c7910492298b960f37fe2a7e4528de4a815c8ff86e675708bbaf55891f6da0777d1e8258324497fbe1c8a51d7f655be03876328e111c03f903f64eeb439b; \
        deno=8e107a598f66d9d48f1999265db7a6e9fc4f3454c30a1a0fe5e02b7ea46f2cd4 ;; \
      arm64) arch=aarch64; \
        gvisor=7dbfea4010d7ff4603968b6af93dd13e0d244ca261090adf18d076518c73ed240ec45f045cb7ba9073c4813669eee4fa0c869453c71ecb6e30081c955eec194a; \
        deno=7db6b9499516daa42aab31c1ae5fefe95f091721b1fd664a89b8917ae25fb9a4 ;; \
    esac; \
    curl -fsSLo /g "https://storage.googleapis.com/gvisor/releases/release/$GVISOR/$arch/gvisor.tar.bz2"; \
    echo "$gvisor  /g" | sha512sum --check --quiet; \
    curl -fsSLo /d "https://dl.deno.land/release/$DENO/deno-$arch-unknown-linux-gnu.zip"; \
    echo "$deno  /d" | sha256sum --check --quiet; \
    mkdir -p /gvisor /rootfs/bin /rootfs/proc /rootfs/dev /rootfs/tmp /rootfs/etc /rootfs/run/call /rootfs/function /rootfs/platform; \
    tar xjf /g -C /gvisor; unzip -q /d -d /rootfs/bin; \
    ldd /rootfs/bin/deno | grep -o '/[^ ]*' | while read -r lib; do mkdir -p "/rootfs$(dirname "$lib")"; cp -L "$lib" "/rootfs$lib"; done; \
    cp /etc/ssl/certs/ca-certificates.crt /rootfs/etc/; touch /rootfs/etc/hosts
COPY sandbox /rootfs/platform
COPY --from=build /supervisor /rootfs/platform/supervisor

FROM debian:12-slim
RUN apt-get update -qq && apt-get install -qq -y --no-install-recommends ca-certificates tini >/dev/null && useradd --uid 65532 functions
COPY --from=runtimes /gvisor /gvisor
COPY --from=runtimes /rootfs /rootfs
COPY --from=build /supervisor /supervisor
COPY functions /functions
# Starts as root only to give the cgroup to the user below, then drops everything.
ENTRYPOINT ["/supervisor", "serve"]
