"""Coolify Docker Image deployment: pin the image tag before queuing deployment.

Адаптация подхода WordLearning (scripts/deploy.py) под приложение Coolify с
build pack "Docker Image": вместо git_commit_sha фиксируется
docker_registry_image_name + docker_registry_image_tag (ghcr.io/<owner>/<repo>:sha-<SHA>).

Only stdlib is required. Tokens are read from environment and never printed.
"""
import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


class CoolifyConnectionError(RuntimeError):
    """A request had no usable response; mutations must not be retried automatically."""


def validate_sha(sha):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Provide the full lower-case 40-character Git SHA")


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing environment variable: {name}")
    return value


def https_origin(value):
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Expected a plain HTTPS origin without credentials or path")
    return value.rstrip("/")


def app_origin(value):
    # APP_URL is only the post-deployment public health check; the Coolify API
    # (bearer token) still requires https_origin above. Plain HTTP leaves the
    # app's own traffic — including BYOK keys entered in its UI — unencrypted.
    parsed = urlparse(value)
    if parsed.scheme not in ("https", "http") or not parsed.netloc or parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Expected a plain HTTP(S) origin without credentials or path")
    if parsed.scheme == "http":
        print("WARNING: APP_URL is plain HTTP; the health check is unauthenticated, "
              "but app traffic (incl. API keys entered in the UI) is unencrypted. Enable HTTPS in Coolify.")
    return value.rstrip("/")


def api(base, token, method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = Request(base + "/api/v1" + path, data=data, method=method,
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        # Refuse redirects: bearer credentials must never be forwarded to another origin.
        with no_redirect_open(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as error:
        if method == "GET" and error.code in (429, 502, 503, 504):
            raise CoolifyConnectionError(f"Coolify status request: HTTP {error.code}; response body omitted") from None
        raise RuntimeError(f"Coolify {method} {path}: HTTP {error.code}; response body omitted to protect secrets") from None
    except (URLError, TimeoutError):
        raise CoolifyConnectionError("Coolify request failed or timed out; check connectivity and TLS. Inspect in-flight changes before retrying mutations.") from None


def no_redirect_open(request, timeout):
    from urllib.request import HTTPRedirectHandler, build_opener

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    return build_opener(NoRedirect()).open(request, timeout=timeout)


def wait_public(origin, timeout=180):
    # В отличие от WordLearning у learnharness нет публичного build-info endpoint:
    # проверяем только, что приложение отвечает по HTTPS. Версию подтверждает
    # статус деплоя и зафиксированный тег образа, не эта проверка.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urlopen(origin + "/", timeout=10) as response:
                html = response.read().decode(errors="replace")
            if response.status == 200 and "<html" in html:
                print(f"HTTPS check passed: {origin}")
                return
        except (HTTPError, URLError, TimeoutError, ValueError):
            pass
        time.sleep(5)
    raise RuntimeError("Public HTTPS verification timed out. Inspect Coolify; no automatic rollback was attempted.")


def deploy(sha):
    validate_sha(sha)
    base = https_origin(required("COOLIFY_URL"))
    origin = app_origin(required("APP_URL"))
    token = required("COOLIFY_TOKEN")
    uuid = required("COOLIFY_APPLICATION_UUID")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", uuid):
        raise ValueError("Invalid Coolify application UUID")
    repository = required("GHCR_REPOSITORY").lower()
    if not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", repository):
        raise ValueError("GHCR_REPOSITORY must be owner/repository")
    image = f"ghcr.io/{repository}"
    tag = f"sha-{sha}"
    path = f"/applications/{uuid}"
    app = api(base, token, "GET", path)
    if app.get("build_pack") != "dockerimage":
        raise RuntimeError("Expected a Docker Image Application, not a Git-based application or Service")
    api(base, token, "PATCH", path, {"docker_registry_image_name": image,
                                     "docker_registry_image_tag": tag,
                                     "is_auto_deploy_enabled": False,
                                     "is_preview_deployments_enabled": False,
                                     "instant_deploy": False})
    saved = api(base, token, "GET", path)
    if saved.get("docker_registry_image_name") != image or saved.get("docker_registry_image_tag") != tag:
        raise RuntimeError("Coolify did not retain the requested image tag; deployment not started")
    result = api(base, token, "POST", "/deploy", {"uuid": uuid, "force": False})
    deployments = result.get("deployments", [])
    if len(deployments) != 1 or not deployments[0].get("deployment_uuid"):
        raise RuntimeError("Coolify did not return exactly one deployment UUID")
    deployment_id = deployments[0]["deployment_uuid"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", deployment_id):
        raise RuntimeError("Invalid deployment UUID in Coolify response")
    print(f"Coolify deployment queued: {deployment_id}; image {image}:{tag}")
    wait_deployment(base, token, origin, deployment_id)


def wait_deployment(base, token, origin, deployment_id, timeout=1800):
    deadline = time.monotonic() + timeout
    polling_error = False
    while time.monotonic() < deadline:
        try:
            deployment = api(base, token, "GET", f"/deployments/{deployment_id}")
        except CoolifyConnectionError:
            if not polling_error:
                print("Coolify status check unavailable; retrying the existing deployment.")
            polling_error = True
        else:
            if polling_error:
                print("Coolify status connection restored.")
                polling_error = False
            status = deployment.get("status", "unknown")
            if status == "finished":
                wait_public(origin)
                return
            if status in ("failed", "cancelled", "canceled", "cancelled-by-user"):
                raise RuntimeError(f"Coolify deployment {status}. Inspect deployment logs before retrying.")
        time.sleep(10)
    raise RuntimeError("Coolify deployment timed out. It may still be running; use --resume with its UUID to continue status checks.")


def resume(sha, deployment_id):
    validate_sha(sha)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", deployment_id):
        raise ValueError("Invalid deployment UUID")
    base = https_origin(required("COOLIFY_URL"))
    origin = app_origin(required("APP_URL"))
    token = required("COOLIFY_TOKEN")
    print(f"Resuming status checks: {deployment_id}; build {sha}")
    wait_deployment(base, token, origin, deployment_id)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 2:
            deploy(sys.argv[1])
        elif len(sys.argv) == 4 and sys.argv[1] == "--resume":
            resume(sys.argv[3], sys.argv[2])
        else:
            raise ValueError("Usage: python scripts/deploy.py <sha> | --resume <deployment-uuid> <sha>")
    except (ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
