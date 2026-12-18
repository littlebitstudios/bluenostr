FROM python:3.13-slim

WORKDIR /app

# Copy and install the package
COPY . .
RUN pip install --no-cache-dir .

ENV BLUENOSTR_USE_ENV=1
ENV PYTHONUNBUFFERED=1

CMD ["bluenostr"]