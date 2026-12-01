FROM python:3.12-slim

# Use a PyPI mirror when the NAS has slow access to pypi.org:
#   docker compose build --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG APP_VERSION=dev
ARG APP_BUILD=

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    APP_VERSION=$APP_VERSION \
    APP_BUILD=$APP_BUILD

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir --index-url "$PIP_INDEX_URL" -r requirements.txt

# p115client 0.0.9.7.8.3 has a circular import between its `const` and `type`
# modules (const imports DirNode from type, type imports SSOENT_TO_APP from
# const).  Importing in an unlucky order raises "partially initialized module
# 'p115client.type'".  Break the cycle by importing the constant lazily.
RUN python - <<'PY'
from pathlib import Path
import glob

matches = glob.glob("/usr/local/lib/python*/site-packages/p115client/type.py")
if len(matches) != 1:
    raise SystemExit(f"cannot locate p115client.type: {matches}")
path = Path(matches[0])
source = path.read_text(encoding="utf-8")
needle = "from .const import SSOENT_TO_APP\n"
marker = "    def __init__(self, uid: str, /):\n"
if needle not in source or marker not in source:
    raise SystemExit("cannot patch p115client.type: unexpected source layout")
source = source.replace(needle, "", 1)
source = source.replace(
    marker, marker + "        from .const import SSOENT_TO_APP\n", 1
)
path.write_text(source, encoding="utf-8")
print("patched p115client.type circular import")
PY

COPY app ./app

RUN mkdir -p /data/downloads /data/state

EXPOSE 8099

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8099/health', timeout=3)"]

CMD ["python", "-m", "app"]
