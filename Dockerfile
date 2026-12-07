# syntax=docker/dockerfile:1.7

FROM node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a AS frontend
WORKDIR /app/web
ENV PNPM_HOME=/pnpm
ENV PATH=${PNPM_HOME}:${PATH}
RUN corepack enable && pnpm config set store-dir /pnpm/store
COPY web/package.json web/pnpm-lock.yaml* ./
COPY web/pnpm-workspace.yaml* ./
RUN --mount=type=cache,target=/pnpm/store pnpm install --frozen-lockfile
COPY web/ ./
RUN pnpm build

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS models
WORKDIR /app
COPY src/stt_vault/processing/diarization/models.py /tmp/models.py
RUN python -c 'import importlib.util, pathlib, sys; spec = importlib.util.spec_from_file_location("models", "/tmp/models.py"); mod = importlib.util.module_from_spec(spec); sys.modules["models"] = mod; spec.loader.exec_module(mod); mod.ensure_models(pathlib.Path("/app/models"))'

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS ffmpeg-builder
ARG FFMPEG_VERSION=7.1.6
ARG FFMPEG_SHA256=d1406dea139dba8b99409d78222272fe25fe30cc5dad7e11c70874f45e4ed17f
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        binutils \
        ca-certificates \
        curl \
        gcc \
        libdav1d-dev \
        make \
        nasm \
        pkg-config \
        xz-utils \
        zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /tmp/ffmpeg-src
RUN curl -fsSL "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" -o ffmpeg.tar.xz \
    && echo "${FFMPEG_SHA256}  ffmpeg.tar.xz" | sha256sum -c - \
    && tar -xf ffmpeg.tar.xz --strip-components=1 \
    && rm ffmpeg.tar.xz \
    && ./configure \
        --prefix=/opt/ffmpeg \
        --enable-shared \
        --disable-static \
        --disable-debug \
        --disable-doc \
        --disable-htmlpages \
        --disable-manpages \
        --disable-podpages \
        --disable-txtpages \
        --disable-ffplay \
        --disable-autodetect \
        --disable-network \
        --disable-everything \
        --enable-ffmpeg \
        --enable-ffprobe \
        --enable-avcodec \
        --enable-avformat \
        --enable-avutil \
        --enable-swresample \
        --enable-swscale \
        --enable-avfilter \
        --enable-protocol=file,pipe \
        --enable-zlib \
        --enable-libdav1d \
        --enable-demuxer=mov,matroska,wav,mp3,ogg,flac,aac,mpegts,avi,flv,asf,amr,caf,aiff,m4v,h264,hevc,image2 \
        --enable-muxer=wav,mp4,ipod,mov,rawvideo,image2,mjpeg \
        --enable-decoder=aac,aac_latm,mp3,mp3float,mp2,flac,opus,vorbis,alac,ac3,eac3,wmav1,wmav2,amrnb,amrwb,speex,dca,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s24be,pcm_s32le,pcm_s32be,pcm_u8,pcm_f32le,pcm_f64le,pcm_alaw,pcm_mulaw,adpcm_ms,adpcm_ima_wav,h264,hevc,vp8,vp9,libdav1d,mpeg4,mpeg2video,mjpeg,png,webp,rawvideo \
        --enable-encoder=aac,pcm_s16le,mjpeg,rawvideo \
        --enable-parser=aac,aac_latm,h264,hevc,vp8,vp9,av1,mpegaudio,opus,vorbis,flac,ac3,mjpeg,mpeg4video,mpegvideo \
        --enable-bsf=aac_adtstoasc,h264_mp4toannexb,hevc_mp4toannexb,extract_extradata,null \
        --enable-filter=abuffer,abuffersink,buffer,buffersink,aresample,aformat,anull,amix,scale,fps,pad,format,null,copy,acopy,trim,atrim,setpts,asetpts,anullsrc,fifo,afifo \
        --extra-cflags="-O2" \
        --extra-ldflags="-Wl,-rpath,/usr/local/lib" \
    && make -j"$(nproc)" \
    && make install \
    && cp -a /usr/lib/x86_64-linux-gnu/libdav1d.so.* /opt/ffmpeg/lib/ \
    && rm -rf /opt/ffmpeg/include /opt/ffmpeg/share /opt/ffmpeg/lib/pkgconfig \
    && find /opt/ffmpeg -type f \( -name '*.so*' -o -path '/opt/ffmpeg/bin/*' \) -exec strip --strip-unneeded {} + \
    && LD_LIBRARY_PATH=/opt/ffmpeg/lib /opt/ffmpeg/bin/ffmpeg -version \
    && LD_LIBRARY_PATH=/opt/ffmpeg/lib /opt/ffmpeg/bin/ffprobe -version \
    && rm -rf /tmp/ffmpeg-src

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS diarizer-builder
ENV UV_CACHE_DIR=/var/cache/uv
COPY --from=ghcr.io/astral-sh/uv@sha256:eb2843a1e56fd9e30c7276ce1a52cba86e64c7b385f5e3279a0e08e02dd058fc /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends binutils g++ make \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /tmp/build
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/var/cache/uv \
    uv export --locked --no-dev --extra cpu --no-emit-project -o requirements-cpu.txt \
    && python -c 'import pathlib, re; txt = pathlib.Path("requirements-cpu.txt").read_text(); m = re.search(r"^onnxruntime==[^\n]*(?:\n[ \t]+[^\n]*)*", txt, re.M); assert m, "onnxruntime missing from lock"; pathlib.Path("requirements-ort.txt").write_text(m.group(0) + "\n")' \
    && uv pip install --no-deps --target /tmp/ort-pkg -r requirements-ort.txt \
    && mkdir -p /opt/diarizer/bin /opt/diarizer/lib \
    && REAL_ORT="$(find /tmp/ort-pkg/onnxruntime/capi -maxdepth 1 -type f -name 'libonnxruntime.so.*' | head -n 1)" \
    && test -n "$REAL_ORT" \
    && ORT_BASE="$(basename "$REAL_ORT")" \
    && SONAME="$(readelf -d "$REAL_ORT" | sed -n 's/.*Library soname: \[\(.*\)\]/\1/p' | head -n 1)" \
    && SONAME="${SONAME:-libonnxruntime.so.1}" \
    && cp -a "$REAL_ORT" "/opt/diarizer/lib/$ORT_BASE" \
    && strip --strip-unneeded "/opt/diarizer/lib/$ORT_BASE" \
    && ln -sf "$ORT_BASE" "/opt/diarizer/lib/$SONAME" \
    && ln -sf "$SONAME" /opt/diarizer/lib/libonnxruntime.so \
    && rm -rf /tmp/ort-pkg requirements-cpu.txt requirements-ort.txt
COPY native ./native
RUN make -C native clean all ORT_LIB_DIR=/opt/diarizer/lib \
    && install -m 0755 native/stt-diarize /opt/diarizer/bin/stt-diarize \
    && strip --strip-unneeded /opt/diarizer/bin/stt-diarize \
    && ldd /opt/diarizer/bin/stt-diarize \
    && LD_LIBRARY_PATH=/opt/diarizer/lib /opt/diarizer/bin/stt-diarize --help 2>&1 || true \
    && rm -rf native

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS backend-deps-cpu
ENV UV_CACHE_DIR=/var/cache/uv
COPY --from=ghcr.io/astral-sh/uv@sha256:eb2843a1e56fd9e30c7276ce1a52cba86e64c7b385f5e3279a0e08e02dd058fc /uv /usr/local/bin/uv
WORKDIR /tmp/deps
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/var/cache/uv \
    uv export --locked --no-dev --no-emit-project -o requirements.txt \
    && uv pip install --target /opt/site-packages -r requirements.txt \
    && rm -rf /opt/site-packages/bin \
    && find /opt/site-packages -depth \( \
        \( -type d -a \( -name '__pycache__' -o -name 'test' -o -name 'tests' \) \) \
        -o \( -type f -a \( -name '*.pyc' -o -name '*.pyo' -o -name '*.pyi' \) \) \
    \) -exec rm -rf '{}' + \
    && PYTHONPATH=/opt/site-packages python -c 'import fastapi, uvicorn, pydantic_settings, httpx, jwt, multipart; print("deps ok")'

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS runtime-base
RUN python - <<'PY'
import os
import pathlib
import shutil
import subprocess

rootfs = pathlib.Path("/rootfs")
for d in [
    "usr/bin",
    "usr/sbin",
    "usr/lib",
    "usr/lib/x86_64-linux-gnu",
    "usr/lib64",
    "usr/local/bin",
    "usr/local/lib/python3.12/site-packages",
    "etc/ssl/certs",
    "app",
    "data",
]:
    (rootfs / d).mkdir(parents=True, exist_ok=True)

for tmp_dir in ["tmp", "var/tmp"]:
    p = rootfs / tmp_dir
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o1777)

for link_name, target in [
    ("bin", "usr/bin"),
    ("sbin", "usr/sbin"),
    ("lib", "usr/lib"),
    ("lib64", "usr/lib64"),
]:
    dst = rootfs / link_name
    if not dst.exists() and not dst.is_symlink():
        dst.symlink_to(target)


def copy_entry_and_links(src_path: pathlib.Path) -> None:
    cur = src_path
    seen = set()
    while True:
        key = str(cur)
        if key in seen:
            break
        seen.add(key)
        rel = key.lstrip("/")
        dst = rootfs / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if cur.is_symlink():
            link_target = os.readlink(cur)
            if not dst.exists() and not dst.is_symlink():
                dst.symlink_to(link_target)
            if os.path.isabs(link_target):
                cur = pathlib.Path(link_target)
            else:
                cur = pathlib.Path(os.path.normpath(str(cur.parent / link_target)))
        elif cur.exists():
            if not dst.exists():
                shutil.copy2(cur, dst)
            break
        else:
            break


for p in [
    "/usr/local/bin/python",
    "/usr/local/bin/python3",
    "/usr/local/bin/python3.12",
    "/usr/local/lib/libpython3.so",
    "/usr/bin/dash",
]:
    copy_entry_and_links(pathlib.Path(p))

for libp in pathlib.Path("/usr/local/lib").glob("libpython3.12.so*"):
    copy_entry_and_links(libp)

sh_link = rootfs / "usr/bin/sh"
if not sh_link.exists() and not sh_link.is_symlink():
    sh_link.symlink_to("dash")

skip_dirs = {
    "site-packages",
    "ensurepip",
    "idlelib",
    "pydoc_data",
    "lib2to3",
    "tkinter",
    "unittest",
    "test",
    "turtledemo",
    "config-3.12-x86_64-linux-gnu",
    "__pycache__",
}
skip_dynload_prefixes = (
    "_tkinter",
    "_curses",
    "readline",
    "_dbm",
    "_gdbm",
    "nis",
    "ossaudiodev",
    "_xxtestfuzz",
    "_test",
)
py_src = pathlib.Path("/usr/local/lib/python3.12")
for root, dirs, files in os.walk(py_src):
    dirs[:] = [d for d in dirs if d not in skip_dirs]
    rpath = pathlib.Path(root)
    is_dynload = rpath.name == "lib-dynload"
    for fn in files:
        if fn.endswith((".pyc", ".pyo", ".a")) or fn == "turtle.py":
            continue
        if is_dynload and fn.startswith(skip_dynload_prefixes):
            continue
        copy_entry_and_links(rpath / fn)

trace_bins = [
    pathlib.Path("/usr/local/bin/python3.12"),
    pathlib.Path("/usr/bin/dash"),
    *sorted((rootfs / "usr/local/lib/python3.12/lib-dynload").glob("*.so")),
]
for b in trace_bins:
    real_b = pathlib.Path("/") / b.relative_to(rootfs) if str(b).startswith(str(rootfs)) else b
    out = subprocess.check_output(["ldd", str(real_b)], text=True)
    for line in out.splitlines():
        for tok in line.split():
            if tok.startswith("/") and os.path.exists(tok):
                copy_entry_and_links(pathlib.Path(tok))

for dl_name in [
    "libstdc++.so.6",
    "libgcc_s.so.1",
    "libnss_files.so.2",
    "libnss_dns.so.2",
    "libresolv.so.2",
]:
    for base_dir in ["/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu"]:
        cand = pathlib.Path(base_dir) / dl_name
        if cand.exists():
            copy_entry_and_links(cand)

for etc_file in [
    "/etc/passwd",
    "/etc/group",
    "/etc/nsswitch.conf",
    "/etc/services",
    "/etc/protocols",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ssl/openssl.cnf",
]:
    if os.path.exists(etc_file):
        copy_entry_and_links(pathlib.Path(etc_file))

ld_conf_d = pathlib.Path("/etc/ld.so.conf.d")
if ld_conf_d.is_dir():
    for f in ld_conf_d.rglob("*"):
        if f.is_file():
            copy_entry_and_links(f)

zi = pathlib.Path("/usr/share/zoneinfo")
if zi.is_dir():
    shutil.copytree(zi, rootfs / "usr/share/zoneinfo", symlinks=True, dirs_exist_ok=True)
PY
RUN chroot /rootfs /usr/local/bin/python -c 'import ctypes, multiprocessing, concurrent.futures, sqlite3, ssl, urllib.request, zoneinfo; print("runtime-base ok")'

FROM scratch AS cpu
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PATH=/usr/local/bin:/usr/bin:/bin \
    LD_LIBRARY_PATH=/usr/local/lib \
    XDG_CACHE_HOME=/data/cache \
    HOME=/data \
    DIARIZATION_MODELS_DIR=/app/models \
    DIARIZATION_BIN=/usr/local/bin/stt-diarize
WORKDIR /app
COPY --from=runtime-base /rootfs/ /
COPY --from=models /app/models /app/models
COPY --from=ffmpeg-builder /opt/ffmpeg/ /usr/local/
COPY --from=diarizer-builder /opt/diarizer/ /usr/local/
COPY --from=backend-deps-cpu /opt/site-packages /usr/local/lib/python3.12/site-packages
COPY README.md /app/README.md
COPY src /app/src
COPY --from=frontend /app/web/build /app/src/stt_vault/static
EXPOSE 8080
CMD ["python", "-m", "stt_vault.core.app"]

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS backend-deps-gpu
ENV UV_CACHE_DIR=/var/cache/uv
COPY --from=ghcr.io/astral-sh/uv@sha256:eb2843a1e56fd9e30c7276ce1a52cba86e64c7b385f5e3279a0e08e02dd058fc /uv /usr/local/bin/uv
WORKDIR /tmp/deps
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/var/cache/uv \
    uv export --locked --no-dev --extra gpu --no-emit-project -o requirements.txt \
    && uv pip install --target /opt/site-packages -r requirements.txt \
    && find /opt/site-packages -depth \( \
        \( -type d -a \( -name '__pycache__' -o -name 'test' -o -name 'tests' \) \) \
        -o \( -type f -a \( -name '*.pyc' -o -name '*.pyo' -o -name '*.pyi' \) \) \
    \) -exec rm -rf '{}' +

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS gpu
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    LD_LIBRARY_PATH=/usr/local/lib \
    XDG_CACHE_HOME=/data/cache \
    HOME=/data \
    DIARIZATION_MODELS_DIR=/app/models
WORKDIR /app
COPY --from=models /app/models /app/models
COPY --from=ffmpeg-builder /opt/ffmpeg/ /usr/local/
COPY --from=backend-deps-gpu /opt/site-packages /usr/local/lib/python3.12/site-packages
COPY README.md /app/README.md
COPY src /app/src
COPY --from=frontend /app/web/build /app/src/stt_vault/static
EXPOSE 8080
CMD ["python", "-m", "stt_vault.core.app"]

FROM cpu AS default
