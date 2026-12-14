# Apchi's image as a Forgejo Actions runner whose jobs run on it directly, standing in for the
# platform's GitLab runner in the validation namespace: a job runs `python -m app.validate`.
FROM code.forgejo.org/forgejo/runner:11.3.1 AS runner

FROM localhost/apchi:e2e
USER root
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=runner /bin/forgejo-runner /usr/local/bin/forgejo-runner
USER 10001
