# syntax=docker/dockerfile:1
# Same pinned base for every bot => base layers are stored and pulled once.
ARG BASE=python:3.15-slim-trixie@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d

# ---- build toolchain (never shipped) ----------------------------------------
FROM ${BASE} AS toolchain
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential cmake git pkg-config nasm curl ca-certificates xz-utils libopus-dev \
 && rm -rf /var/lib/apt/lists/*

# ---- static, audio-only ffmpeg (decode common audio/video containers, encode opus/wav)
FROM toolchain AS ffmpeg
ARG FFMPEG_VERSION=9.1
WORKDIR /src
RUN curl -fsSL https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz | tar -xJ --strip-components=1 \
 && ./configure --disable-everything --disable-autodetect --disable-network \
      --disable-doc --disable-debug --disable-ffplay --disable-ffprobe --disable-avdevice \
      --enable-small --enable-libopus --pkg-config-flags=--static --extra-ldflags=-static \
      --enable-protocol=file,pipe \
      --enable-demuxer=aac,aiff,amr,asf,flac,matroska,mov,mp3,ogg,pcm_f32le,wav \
      --enable-decoder=aac,aac_latm,alac,amrnb,amrwb,flac,mp3float,opus,pcm_alaw,pcm_f32le,pcm_mulaw,pcm_s16be,pcm_s16le,pcm_s24le,pcm_s32le,pcm_u8,vorbis,wmav2 \
      --enable-parser=aac,aac_latm,flac,mpegaudio,opus,vorbis \
      --enable-encoder=libopus,pcm_s16le --enable-muxer=ogg,wav \
      --enable-filter=aformat,anull,aresample \
 && make -j"$(nproc)" ffmpeg && strip ffmpeg

# ---- static whisper.cpp CLI (x86-64-v3: AVX2/FMA/F16C, no OpenMP => no runtime libs)
FROM toolchain AS whisper
ARG WHISPER_CPP_VERSION=v1.9.6
RUN git clone --depth 1 --branch ${WHISPER_CPP_VERSION} https://github.com/ggml-org/whisper.cpp /src \
 && cmake -S /src -B /build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
      -DGGML_NATIVE=OFF -DGGML_AVX=ON -DGGML_AVX2=ON -DGGML_FMA=ON -DGGML_F16C=ON -DGGML_BMI2=ON \
      -DGGML_OPENMP=OFF -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_SERVER=OFF -DWHISPER_SDL2=OFF \
      -DCMAKE_EXE_LINKER_FLAGS=-static \
 && cmake --build /build -j"$(nproc)" --target whisper-cli \
 && strip /build/bin/whisper-cli

# ---- python deps into a venv (uv: fast, no pip or cache left behind; bytecode precompiled = less RAM, faster start)
FROM ${BASE} AS venv
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv
COPY requirements.txt /tmp/
RUN uv venv --python /usr/local/bin/python3 /opt/venv \
 && VIRTUAL_ENV=/opt/venv uv pip install --no-cache -r /tmp/requirements.txt \
 && python -m compileall -q -j0 --invalidation-mode unchecked-hash /opt/venv/lib/python3.12/site-packages

# ---- runtime -----------------------------------------------------------------
FROM ${BASE}
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# python:slim ships no stdlib bytecode: compile it once here (a layer all bots share)
RUN python -m compileall -q -j0 --invalidation-mode unchecked-hash -x /site-packages/ /usr/local/lib/python3.12
WORKDIR /app
COPY --from=ffmpeg /src/ffmpeg /usr/local/bin/ffmpeg
COPY --from=whisper /build/bin/whisper-cli /usr/local/bin/whisper-cli
COPY --from=venv /opt/venv /opt/venv
ENV WHISPER_MODEL_DIR=/app/models
COPY main.py bot_core.py whisper_cpp.py ./
CMD ["python", "main.py"]
