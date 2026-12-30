FROM python:3.12-slim
RUN useradd -m -u 1000 user && install -d -o user -g user /data
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .
USER user
ENV PYTHONUNBUFFERED=1
EXPOSE 8765
# init keeps an existing board; exec lets SIGTERM reach Python for a clean stop
CMD ["sh", "-c", "msgboard init --data-dir /data && exec msgboard serve --data-dir /data --host 0.0.0.0"]
