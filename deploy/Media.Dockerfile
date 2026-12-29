ARG NEXTCLOUD_IMAGE
FROM ${NEXTCLOUD_IMAGE}

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg libvips-tools libimage-exiftool-perl dcraw \
    && rm -rf /var/lib/apt/lists/*
