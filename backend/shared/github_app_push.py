"""Repository-scoped App credentials for a single factory Git push."""

import base64
import json
import os
import re
import shlex
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def push_environment(worktree, repo):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise RuntimeError("GitHub App push requires an identified repository")
    urls = subprocess.check_output(
        ["git", "-C", worktree, "remote", "get-url", "--push", "--all", "origin"],
        text=True,
        timeout=15,
    ).splitlines()
    allowed = {
        f"{prefix}{repo}{suffix}"
        for prefix in (
            "https://github.com/",
            "git@github.com:",
            "ssh://git@github.com/",
        )
        for suffix in ("", ".git")
    }
    if len(urls) != 1 or urls[0] not in allowed:
        raise RuntimeError("GitHub App push origin does not match the issue repository")
    url = f"https://github.com/{repo}.git"
    helper = "!" + shlex.join([sys.executable, os.path.abspath(__file__), repo])
    config = [
        ("http.extraHeader", ""),
        (f"http.{url}.extraHeader", ""),
        ("credential.helper", ""),
        (f"credential.{url}.helper", ""),
        (f"credential.{url}.helper", helper),
        (f"credential.{url}.useHttpPath", "true"),
    ]
    if urls[0] != url:
        config.append((f"url.{url}.insteadOf", urls[0]))
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_CONFIG_")
    }
    env.update(
        GIT_CONFIG_COUNT=str(len(config)),
        GIT_TERMINAL_PROMPT="0",
        GIT_ASKPASS="/bin/false",
        GIT_TRACE="0",
        GIT_TRACE_CURL="0",
        GIT_CURL_VERBOSE="0",
    )
    for index, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def app_jwt():
    app_id = os.environ.get("GITHUB_APP_ID", "")
    key = os.environ.get("GITHUB_APP_PRIVATE_KEY", "")
    if not app_id.isdigit() or not key:
        raise RuntimeError("GitHub App ID or private key is not configured")

    def segment(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    now = int(time.time())
    payload = json.dumps({"iat": now - 45, "exp": now + 120, "iss": app_id}).encode()
    message = segment(b'{"alg":"RS256","typ":"JWT"}') + b"." + segment(payload)
    with os.fdopen(os.memfd_create("app-signing-key"), "w+b") as handle:
        handle.write(key.replace("\\n", "\n").encode())
        handle.seek(0)
        signed = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", f"/proc/self/fd/{handle.fileno()}"],
            input=message,
            capture_output=True,
            pass_fds=(handle.fileno(),),
            timeout=10,
            check=False,
        )
    if signed.returncode or not signed.stdout:
        raise RuntimeError("could not sign GitHub App authentication request")
    return (message + b"." + segment(signed.stdout)).decode("ascii")


def github_api(path, jwt, data=None):
    request = Request(
        f"https://api.github.com/{path}",
        data=json.dumps(data).encode() if data is not None else None,
        headers={
            "Authorization": f"Bearer {jwt}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urlopen(request, timeout=15) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"GitHub {path}: HTTP {error.code}") from None
    except (URLError, ValueError, TimeoutError) as error:
        raise RuntimeError(f"GitHub {path}: {type(error).__name__}") from None


def installation_token(repo):
    jwt = app_jwt()
    installation = github_api(f"repos/{repo}/installation", jwt)
    permissions = {"contents": "write", "workflows": "write"}
    if any(
        installation.get("permissions", {}).get(key) != value
        for key, value in permissions.items()
    ):
        raise RuntimeError(
            f"GitHub App installation lacks contents/workflows write on {repo}"
        )
    installation_id = installation.get("id")
    if type(installation_id) is not int or installation_id <= 0:
        raise RuntimeError(f"GitHub returned no App installation ID for {repo}")
    response = github_api(
        f"app/installations/{installation_id}/access_tokens",
        jwt,
        {"repositories": [repo.split("/", 1)[1]], "permissions": permissions},
    )
    token = response.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_]+", token):
        raise RuntimeError(
            f"GitHub returned no usable App installation token for {repo}"
        )
    return token


def credential_helper(repo, action):
    if action != "get":
        return 0
    request = dict(
        line.split("=", 1) for line in sys.stdin.read().splitlines() if "=" in line
    )
    if (
        request.get("protocol") != "https"
        or request.get("host") != "github.com"
        or request.get("path") != f"{repo}.git"
    ):
        print(
            "GitHub App push refused unexpected credential destination", file=sys.stderr
        )
        return 1
    try:
        token = installation_token(repo)
    except RuntimeError as error:
        print(f"GitHub App push: {error}", file=sys.stderr)
        return 1
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(
            f"GitHub App push could not mint credentials: {type(error).__name__}",
            file=sys.stderr,
        )
        return 1
    print(f"username=x-access-token\npassword={token}\n")
    return 0


if __name__ == "__main__":
    sys.exit(credential_helper(*sys.argv[1:]))
