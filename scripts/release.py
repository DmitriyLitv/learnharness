"""Локальный деплой production одной командой: python scripts/release.py release main.

Схема как в WordLearning, но в обход GitHub Actions: образ собирается локально
(docker build из текущего рабочего дерева), публикуется в GHCR как
ghcr.io/<owner>/<repo>:sha-<SHA>, после чего доверенный deploy-клиент из main
доставляет его в Coolify (см. scripts/deploy.py). Настройки — в
scripts/local-env.ps1 (см. configure и scripts/local-env.ps1.example).

Чтобы тег sha-<SHA> честно соответствовал содержимому образа, release требует:
HEAD == origin/<branch> и чистое рабочее дерево (git status --porcelain).
"""
import argparse
from urllib.parse import urlsplit
from urllib.request import getproxies
import getpass
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from deploy import app_origin, https_origin

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_KEYS = ("APP_URL", "COOLIFY_URL", "COOLIFY_APPLICATION_UUID", "COOLIFY_TOKEN")


def saved_settings(path):
    if not path.exists():
        return {}
    values = {}
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"""\$env:(\w+)\s*=\s*(?:'((?:[^']|'')*)'|"([^"$`]*?)")\s*(?:#.*)?""", line, re.I)
        if not match or match[1].upper() not in DEPLOY_KEYS:
            raise RuntimeError(f"Expected a quoted deployment variable in {path}, line {number}")
        values[match[1].upper()] = match[2].replace("''", "'") if match[2] is not None else match[3]
    return values


def deployment_settings(path):
    # Select the complete configuration from one source so a foreign host can
    # never be paired with this project's token or application UUID.
    source = saved_settings(path) if path.is_file() else os.environ
    return {key: source.get(key, "").strip() for key in DEPLOY_KEYS}


def configure(path):
    values = deployment_settings(path)
    for key in DEPLOY_KEYS:
        if not values[key]:
            prompt = f"{key}: "
            values[key] = (getpass.getpass(prompt) if key == "COOLIFY_TOKEN" else input(prompt)).strip()
            if not values[key]:
                raise RuntimeError(f"Missing {key}. Run configure again.")
    # Replace atomically so an interrupted update preserves the previous configuration.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            for key, value in values.items():
                quoted = value.replace("'", "''")
                stream.write(f"$env:{key} = '{quoted}'\n")
            stream.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
    print(f"Saved deployment settings: {path}")


def output(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def branch_sha(branch):
    ref = "refs/heads/" + branch
    subprocess.run(["git", "fetch", "--no-tags", "origin", ref], cwd=ROOT, check=True)
    return output("git", "rev-parse", "FETCH_HEAD^{commit}")


def parse_repository(remote_url):
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?",
                         remote_url, re.I)
    return match[1].lower() if match else None


def repository():
    found = parse_repository(output("git", "remote", "get-url", "origin"))
    if not found:
        raise ValueError("Expected a GitHub origin without credentials in its URL")
    return found


def image(repo, sha):
    return f"ghcr.io/{repo}:sha-{sha}"


def verify_tree_matches(sha):
    head = output("git", "rev-parse", "HEAD")
    if head != sha:
        raise RuntimeError(f"HEAD ({head}) does not match origin ({sha}). "
                           "Push the branch or check out the published commit before releasing.")
    dirty = output("git", "status", "--porcelain", "--untracked-files=no")
    if dirty:
        raise RuntimeError("Working tree has uncommitted changes; the sha-<SHA> tag would not match "
                           "the image content. Commit or stash them first.\n" + dirty)


def build_and_push(repo, sha):
    target = image(repo, sha)
    subprocess.run(["docker", "build", "--pull", "-t", target, "."], cwd=ROOT, check=True)
    subprocess.run(["docker", "push", target], cwd=ROOT, check=True)
    print(f"Image published: {target}", flush=True)


def verify_image_published(repo, sha):
    target = image(repo, sha)
    check = subprocess.run(["docker", "buildx", "imagetools", "inspect", target],
                           capture_output=True, text=True)
    if check.returncode != 0:
        detail = (check.stderr or "").lower()
        if any(marker in detail for marker in ("unauthorized", "denied", "forbidden")):
            raise RuntimeError("GHCR refused access to the image. Run: docker login ghcr.io -u <github-login> "
                               "(token scope: read:packages)")
        raise RuntimeError(f"Image not found in GHCR: {target}. Run: python scripts/release.py release main")


def deployment_environment(repo, settings, direct):
    env = {**os.environ, **settings, "GHCR_REPOSITORY": repo}
    if direct:
        # Setting NO_PROXY alone hides the Windows registry proxy settings from urllib.
        proxies = getproxies()
        for scheme in ("http", "https"):
            if proxies.get(scheme):
                env[scheme.upper() + "_PROXY"] = proxies[scheme]
        hosts = [urlsplit(settings[key]).hostname for key in ("COOLIFY_URL", "APP_URL")]
        if not all(hosts):
            raise RuntimeError("Expected hosts in COOLIFY_URL and APP_URL")
        env["NO_PROXY"] = ",".join(filter(None, [proxies.get("no"), *hosts]))
    return env


def deploy_pinned(repo, sha, settings, *, direct=False):
    env = deployment_environment(repo, settings, direct)
    main_sha = branch_sha("main")
    with tempfile.TemporaryDirectory() as directory:
        # Run the trusted deploy client from main, not the working-tree copy.
        content = subprocess.check_output(["git", "show", main_sha + ":scripts/deploy.py"], cwd=ROOT)
        client = Path(directory) / "deploy.py"
        client.write_bytes(content)
        subprocess.run([sys.executable, str(client), sha], check=True, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("configure", help="save deployment settings for this repository")
    for action in ("build", "deploy", "release"):
        command = sub.add_parser(action, help={
            "build": "build and publish the GHCR image of origin/<branch> without deploying",
            "deploy": "deliver an already published GHCR image of origin/<branch>",
            "release": "build, publish and deploy origin/<branch>",
        }[action])
        command.add_argument("branch", choices=("main",))
        command.add_argument("--sha", help="use this exact full 40-character SHA instead of resolving origin/<branch>")
        command.add_argument("--direct", action="store_true",
                             help="connect to the Coolify and public application hosts without an HTTP proxy")
    args = parser.parse_args()
    repo = repository()
    config_path = ROOT / "scripts" / "local-env.ps1"
    if args.action == "configure":
        configure(config_path)
        return
    settings = deployment_settings(config_path)
    missing = [key for key, value in settings.items() if not value]
    if missing:
        parser.error("Missing " + ", ".join(missing) + ". Run python scripts/release.py configure "
                     + f"or edit {config_path}")
    base = https_origin(settings["COOLIFY_URL"])
    origin = app_origin(settings["APP_URL"])
    if not re.fullmatch(r"[A-Za-z0-9_-]+", settings["COOLIFY_APPLICATION_UUID"]):
        parser.error("Invalid COOLIFY_APPLICATION_UUID")
    source = config_path if config_path.is_file() else "process environment"
    print(f"Deployment settings: {source} | Coolify: {base} | Site: {origin}", flush=True)
    if getattr(args, "sha", None):
        if not re.fullmatch(r"[0-9a-f]{40}", args.sha):
            parser.error("--sha must be a full lower-case 40-character Git SHA")
        sha = args.sha
    else:
        sha = branch_sha(args.branch)
    print(f"{args.action}: {repo} @ {sha}", flush=True)
    if args.action in ("build", "release"):
        verify_tree_matches(sha)
        build_and_push(repo, sha)
    else:
        verify_image_published(repo, sha)
    if args.action in ("deploy", "release"):
        deploy_pinned(repo, sha, settings, direct=args.direct)
    print("Completed successfully.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
