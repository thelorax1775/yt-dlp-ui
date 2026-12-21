#!/bin/sh
if [ "${YTDLP_AUTO_UPDATE:-1}" = "1" ]; then
    echo "Checking for yt-dlp updates..."
    if ! pip install --no-cache-dir --quiet --upgrade "yt-dlp[default]"; then
        echo "yt-dlp update failed; continuing with the installed version"
    fi
    yt-dlp --version || true
fi

exec "$@"
