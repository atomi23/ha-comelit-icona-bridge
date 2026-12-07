ARG BUILD_FROM
FROM ${BUILD_FROM}

# ICONA → RTSP bridge (adapted from mnestrud/comelit-man, Apache-2.0)
ENV LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /opt/icona_bridge

RUN apk add --no-cache \
        python3 \
        py3-pip \
        ffmpeg \
        libstdc++ \
    && pip3 install --no-cache-dir --break-system-packages \
        "aiohttp>=3.9,<4"

# PyAV + Pillow decode the doorbell H.264 into JPEG frames (rtp_receiver.py);
# without them the log says "PyAV (av) not installed — cannot decode video".
# Binary wheels only (no compiler in this image), pinned to versions that have
# musllinux wheels for all three arches: av 17.1.0 is the newest PyAV with a
# musllinux armv7l wheel on PyPI; Pillow publishes none for armv7, so pip also
# looks in Home Assistant's own musllinux wheel index (it has 11.1.0 cp312).
RUN pip3 install --no-cache-dir --break-system-packages \
        --only-binary=av,pillow \
        --extra-index-url https://wheels.home-assistant.io/musllinux-index/ \
        "av==17.1.0" \
        "pillow==11.1.0" \
    && python3 -c "import av, PIL; print('PyAV', av.__version__, 'Pillow', PIL.__version__)"

COPY rootfs/opt/icona_bridge/ /opt/icona_bridge/
COPY run.sh /run.sh
RUN chmod a+x /run.sh \
    && python3 -m compileall -q /opt/icona_bridge || true

CMD ["/run.sh"]
