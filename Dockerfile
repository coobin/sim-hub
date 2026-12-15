FROM python:3.12-slim
WORKDIR /opt/simhub
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && mkdir data && chown 10001:10001 data
COPY tools/install_yakphone.py tools/
RUN python tools/install_yakphone.py
COPY lines.py test_lines.py yakphone.py test_yakphone.py cellular.py test_cellular.py channels.py voice.py hub.py server.py migrate.py test_hub.py test_voice.py LICENSE THIRD_PARTY.md ./
COPY tools ./tools
COPY static ./static
USER 10001:10001
EXPOSE 8080
CMD ["uvicorn","server:app","--host","0.0.0.0","--port","8080","--no-access-log","--ws-ping-interval","240"]
