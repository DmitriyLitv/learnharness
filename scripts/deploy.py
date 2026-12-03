"""Локальный деплой learnharness в Coolify одной командой, без CI.

Переменные окружения (задаются в терминале перед запуском):
    COOLIFY_URL               панель Coolify, https (обязательно)
    COOLIFY_TOKEN             API token Coolify, права read/write/deploy (обязательно)
    COOLIFY_APPLICATION_UUID  UUID приложения типа Docker Image (обязательно)
    APP_URL                   публичный адрес приложения; если задан — проверим ответ после деплоя
    DEPLOY_IMAGE              образ (по умолчанию ghcr.io/dmitriylitv/learnharness)
    DEPLOY_TAG                тег (по умолчанию latest)

    python scripts/deploy.py              собрать образ, запушить и задеплоить
    python scripts/deploy.py --no-build   только задеплоить уже запушенный образ

Перед первым запуском: docker login ghcr.io (push), логин GHCR на сервере Coolify
или публичная видимость пакета (pull).

ВАЖНО: в env приложения в Coolify должен быть LH_ALLOWED_HOSTS с доменом сайта
(например lh.example.com). Без него веб-гейт src/server/desktop-access.ts режет
все /api/* с 403 для не-localhost имён (DNS-rebinding защита) и UI падает в
"This page couldn't load" сразу после загрузки. Env переживает передеплои.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

ROOT = Path(__file__).resolve().parents[1]
IMAGE = os.environ.get("DEPLOY_IMAGE", "ghcr.io/dmitriylitv/learnharness").strip()
TAG = os.environ.get("DEPLOY_TAG", "latest").strip()


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing environment variable: {name}")
    return value


def origin(value, allow_http=False):
    parsed = urlparse(value)
    schemes = ("https", "http") if allow_http else ("https",)
    if parsed.scheme not in schemes or not parsed.netloc or parsed.username or parsed.password \
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise SystemExit(f"Expected a plain {'HTTP(S)' if allow_http else 'HTTPS'} origin without credentials or path: {value!r}")
    return value.rstrip("/")


def api(base, token, method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = Request(base + "/api/v1" + path, data=data, method=method,
                      headers={"Authorization": "Bearer " + token,
                               "Content-Type": "application/json", "Accept": "application/json"})

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None  # bearer token must never be forwarded to another origin

    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as error:
        raise SystemExit(f"Coolify {method} {path}: HTTP {error.code}; response body omitted to protect secrets")
    except (URLError, TimeoutError):
        raise SystemExit(f"Coolify {method} {path}: connection failed or timed out")


def wait_deployment(base, token, deployment_id, timeout=1800):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = api(base, token, "GET", f"/deployments/{deployment_id}").get("status", "unknown")
        if status == "finished":
            return
        if status in ("failed", "cancelled", "canceled", "cancelled-by-user"):
            raise SystemExit(f"Deployment {status}; inspect the logs in Coolify")
        time.sleep(10)
    raise SystemExit("Deployment status check timed out; it may still be running in Coolify")


def wait_public(app_url, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urlopen(app_url + "/", timeout=10) as response:
                if response.status == 200 and b"<html" in response.read():
                    print(f"OK: {app_url} responds")
                    return
        except (HTTPError, URLError, TimeoutError, ValueError):
            pass
        time.sleep(5)
    raise SystemExit(f"Public check timed out: {app_url}")


def main():
    no_build = "--no-build" in sys.argv
    base = origin(required("COOLIFY_URL"))
    token = required("COOLIFY_TOKEN")
    uuid = required("COOLIFY_APPLICATION_UUID")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", uuid):
        raise SystemExit("Invalid COOLIFY_APPLICATION_UUID")
    app_url = origin(required("APP_URL"), allow_http=True) if os.environ.get("APP_URL", "").strip() else None
    target = f"{IMAGE}:{TAG}"
    if not no_build:
        subprocess.run(["docker", "build", "-t", target, "."], cwd=ROOT, check=True)
        subprocess.run(["docker", "push", target], check=True)
    app = api(base, token, "GET", f"/applications/{uuid}")
    if app.get("build_pack") != "dockerimage":
        raise SystemExit(f"Coolify application {uuid} has build pack {app.get('build_pack')!r}; "
                         "create it as Application → Docker Image")
    api(base, token, "PATCH", f"/applications/{uuid}",
        {"docker_registry_image_name": IMAGE, "docker_registry_image_tag": TAG})
    result = api(base, token, "POST", "/deploy", {"uuid": uuid, "force": True})
    deployments = result.get("deployments", [])
    if len(deployments) != 1 or not deployments[0].get("deployment_uuid"):
        raise SystemExit("Coolify did not return exactly one deployment UUID")
    deployment_id = deployments[0]["deployment_uuid"]
    print(f"Deploying {target} (deployment {deployment_id})…")
    wait_deployment(base, token, deployment_id)
    if app_url:
        wait_public(app_url)
    print("Done.")


if __name__ == "__main__":
    main()
