# Locked Python 3.11 rendering & Drive->YouTube upload runtime
# Strictly Python only (NO Node.js, Java, C++ app toolchain, Remotion, LaTeX, or faster-whisper)
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1

# System libraries, FFmpeg (5.1+), and Noto Sans / Noto Sans Devanagari fonts
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libcairo2-dev \
    pkg-config \
    libpango-1.0-0 \
    libpango1.0-dev \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-2.0-0 \
    libffi-dev \
    fontconfig \
    fonts-noto-core \
    fonts-noto-extra \
    gcc \
    && ffmpeg -version | head -n 1 \
    && fc-cache -fv \
    && fc-list :lang=hi | tee /tmp/hi_fonts.txt \
    && grep -qi "Noto Sans Devanagari" /tmp/hi_fonts.txt \
    && rm -f /tmp/hi_fonts.txt \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY docker-requirements.txt /app/docker-requirements.txt
RUN pip install --upgrade pip \
    && pip install -r /app/docker-requirements.txt \
    && python -c "import cairo, PIL, numpy, weasyprint, manim; print('Locked imports OK:', cairo.version, PIL.__version__, numpy.__version__, weasyprint.__version__, manim.__version__)"

COPY orchestrator.py /app/orchestrator.py

ENTRYPOINT ["python", "/app/orchestrator.py"]
