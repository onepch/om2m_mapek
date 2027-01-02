FROM eclipse-temurin:8-jre-jammy AS java8
FROM python:3.10-slim-bookworm
COPY --from=java8 /opt/java/openjdk /opt/java/openjdk
ENV JAVA_HOME=/opt/java/openjdk PATH="/opt/java/openjdk/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MPLBACKEND=Agg \
    HOME=/tmp MPLCONFIGDIR=/tmp/matplotlib
WORKDIR /app
COPY requirements-ml.txt ./
RUN java -version && python -m pip install --no-cache-dir -r requirements-ml.txt matplotlib==3.9.4 \
    && python -c "import sklearn, pandas, matplotlib.pyplot"
RUN --mount=type=bind,source=docker,target=/build python /build/prepare.py om2m
COPY core/*.py ./core/
COPY reporting/*.py ./reporting/
COPY *.py ./
COPY templates/ ./templates/
COPY shadow/*.py ./shadow/
COPY docker/entrypoint.sh /app/docker/entrypoint.sh
RUN sed -i 's/\r$//' /app/docker/entrypoint.sh
USER 1000:1000
ENTRYPOINT ["sh", "/app/docker/entrypoint.sh"]
CMD ["mapek-qos", "--seed", "1"]
