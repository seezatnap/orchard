FROM python:3.12-slim
WORKDIR /srv
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock && useradd -u 10001 orchard && mkdir /data && chown orchard /data
COPY memory_watch.py AGENT.md projects.py orchard_agent.py orchard.py transfers.py agent_bundle.py diagnostics.py docs.css QUICKSTART.md COORDINATOR.md ACCESS.md JOBS.md R2.md OPERATIONS.md HTTP.md control.py docs.html docs.js storage.py icon.svg landscape.svg server.py upgrade.py releases.py ui.js index.html style.css ./
COPY worker.py restricted.py journal.py telemetry.py ./
COPY linux/build.py linux/runner.py linux/install.sh linux/orchard-worker.service ./linux/
RUN python linux/build.py
USER orchard
ENV ORCHARD_DB=/data/orchard.db
CMD ["python","-m","uvicorn","server:app","--host","0.0.0.0","--port","8787"]
