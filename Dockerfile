# iot-bot v2 image for the Raspberry Pi (Ubuntu 16.04 armhf host, Docker 20.10.7).
# Build and run with deploy/docker.sh; see README "Docker on the Pi".
# Works with the legacy builder (no BuildKit features) because that is what Docker 20.10 uses by default.

# A minimal ffmpeg for the rain animation (Phase 11): only raw RGB in, the x264 encoder and the MP4
# writer. Telegram shrinks uploaded GIFs to ~320 px, so the bot sends its own H.264 MP4. Debian's
# ffmpeg package would add ~280-435 MB; this is a few MB plus libx264. Release tarball pinned by
# sha256 (signature checked 2026-12-05 against FFmpeg's release key FCF986EA15E6E293A5644F10B4322F04D67658D8).
FROM python:3.13-slim AS ffmpeg
ARG FFMPEG_VERSION=7.1.1
ARG FFMPEG_SHA256=733984395e0dbbe5c046abda2dc49a5544e7e0e1e2366bba849222ae9e3a03b1
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev make pkg-config libx264-dev curl ca-certificates xz-utils \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /ff
RUN curl -fsSLo ffmpeg.tar.xz "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" \
    && echo "${FFMPEG_SHA256}  ffmpeg.tar.xz" | sha256sum -c - \
    && tar xf ffmpeg.tar.xz --strip-components=1 && rm ffmpeg.tar.xz \
    && ./configure --prefix=/opt/ffmpeg --disable-everything --disable-autodetect --disable-doc \
        --disable-network --disable-ffplay --disable-ffprobe --disable-debug --enable-small --disable-x86asm \
        --enable-gpl --enable-libx264 --enable-encoder=libx264 --enable-demuxer=rawvideo --enable-decoder=rawvideo \
        --enable-muxer=mp4 --enable-protocol=file,pipe,fd \
        --enable-filter=buffer,buffersink,format,pad,scale,null \
    && make -j"$(nproc)" && make install && strip /opt/ffmpeg/bin/ffmpeg \
    && /opt/ffmpeg/bin/ffmpeg -hide_banner -encoders | grep -q libx264

FROM python:3.13-slim AS build
# cffi has no armv7 wheel and compiles here; cryptography ships one (needs glibc >= 2.31, the image has 2.41)
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev libffi-dev \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir uv==0.10.2
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Dependencies first so code changes do not rebuild cffi
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md LICENSE ./
COPY iotbot ./iotbot
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.13-slim
# Runtime libraries of the piwheels numpy / Pillow builds (the radar GIF, Phase 11). Pillow's AVIF
# stack is left out: only its optional _avif module needs it, and the bot never reads AVIF.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libopenblas0-pthread libgfortran5 \
        libjpeg62-turbo libopenjp2-7 libtiff6 zlib1g libxcb1 libfreetype6 liblcms2-2 \
        libwebp7 libwebpdemux2 libwebpmux3 \
        libx264-164 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ffmpeg /opt/ffmpeg/bin/ffmpeg /usr/local/bin/ffmpeg
RUN ffmpeg -hide_banner -encoders | grep -q libx264
# uid 1001 = the Pi user that owns data/, so files written to the mounted /data stay owned by that user
RUN useradd --uid 1001 --no-create-home --shell /usr/sbin/nologin iotbot
COPY --from=build /app/.venv /app/.venv
COPY commands.json /app/commands.json
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    COMMANDS_PATH=/app/commands.json
# Last, so a new revision does not invalidate the cached layers above: logged at startup
ARG REV=dev
ENV IOTBOT_REV=$REV
USER 1001
WORKDIR /data
ENTRYPOINT ["iotbot", "--env-file", "/data/.env"]
