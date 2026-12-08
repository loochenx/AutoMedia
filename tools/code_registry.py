"""Fetch immutable code payloads over HTTPS from the configured release repository."""
from contextlib import contextmanager
import io
import json
from pathlib import Path
import re
import tarfile

import httpx

from code_package import LIMIT, sha, validate
from release_catalog import Catalog, DOCKER_HUB_REPOSITORY, REPOSITORY, catalog_source, release_repository, runtime_catalog_tag

REGISTRIES = {
    REPOSITORY: ("ghcr.io", "ghcr.io", "https://ghcr.io/token", "ghcr.io"),
    DOCKER_HUB_REPOSITORY: ("registry-1.docker.io", "registry.docker.io", "https://auth.docker.io/token", "https://index.docker.io/v1/"),
}
ACCEPT = ", ".join(("application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.list.v2+json", "application/vnd.docker.distribution.manifest.v2+json"))


CONFIG = Path("/registry/config.json")


class Registry:
    def __init__(self, client, repository, auths):
        self.client = client
        self.repository = repository
        self.host, service, token_url, auth_key = REGISTRIES[repository]
        package = repository.split("/", 1)[1]
        auth = auths.get(auth_key, {}).get("auth")
        self.api = f"https://{self.host}/v2/{package}"
        params = {"service": service, "scope": f"repository:{package}:pull"}
        response = client.get(token_url, params=params,
                              headers={"Authorization": "Basic " + auth} if auth else {})
        if auth and response.status_code in (401, 403):
            # A public package remains readable after an old token expires.
            response = client.get(token_url, params=params, headers={})
        response.raise_for_status()
        self.token = response.json()["token"]

    def get(self, endpoint, *, limit, digest=None):
        url = self.api + "/" + endpoint
        headers = {"Accept": ACCEPT, "Authorization": "Bearer " + self.token}
        for _ in range(4):
            with self.client.stream("GET", url, headers=headers) as response:
                if response.is_redirect:
                    next_url = response.url.join(response.headers["location"])
                    if next_url.scheme != "https" or next_url.username or next_url.password:
                        raise ValueError("invalid_registry_redirect")
                    if next_url.netloc != self.host.encode():
                        headers = {}
                    url = str(next_url)
                    continue
                response.raise_for_status()
                data = bytearray()
                for part in response.iter_bytes(chunk_size=65536):
                    data.extend(part)
                    if len(data) > limit:
                        raise ValueError("code_registry_size_limit")
                if digest is not None and "sha256:" + sha(data) != digest:
                    raise ValueError("code_registry_digest")
                return bytes(data)
        raise ValueError("code_registry_redirect_limit")

    def blob(self, descriptor, limit):
        digest = descriptor["digest"]
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest) or not 0 < descriptor["size"] <= limit:
            raise ValueError("invalid_code_blob")
        return self.get("blobs/" + digest, digest=digest, limit=limit)

    def file(self, descriptor, name, limit):
        raw = self.blob(descriptor, limit + 65536)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r|*") as archive:
            for member in archive:
                if member.name.removeprefix("./") == name and member.isfile() and member.size <= limit:
                    return archive.extractfile(member).read()
        raise ValueError("catalog_code_file_missing")

    def catalog_layers(self, tag, *, optional=False):
        try:
            raw = self.get("manifests/" + tag, limit=262144)
        except httpx.HTTPStatusError as error:
            if optional and error.response.status_code == 404:
                return None
            raise
        manifest = json.loads(raw)
        if "manifests" in manifest:
            (platform,) = [m for m in manifest["manifests"] if m.get("platform", {}).get("os") == "linux"
                           and m["platform"].get("architecture") == "amd64"]
            digest = platform["digest"]
            if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                raise ValueError("invalid_catalog_digest")
            manifest = json.loads(self.get("manifests/" + digest, limit=262144, digest=digest))
        config = json.loads(self.blob(manifest["config"], 262144))
        labels = config["config"]["Labels"]
        if labels["io.automedia.role"] != "catalog" or len(manifest["layers"]) != 3:
            raise ValueError("catalog_without_code")
        return labels["org.opencontainers.image.revision"], manifest["layers"]

    def candidate(self, channel, *, runtime=None):
        tag = runtime_catalog_tag(channel, runtime) if runtime is not None else catalog_source(channel).split(":")[-1]
        layers = self.catalog_layers(tag, optional=runtime is not None)
        if layers is None:
            return None
        revision, (release_set, payload, metadata) = layers
        catalog = Catalog.parse(self.file(release_set, "release-set.json", 65536), repository=self.repository)
        record = validate(json.loads(self.file(metadata, "code-release.json", 4096)))
        if revision != catalog.revision or revision != record["revision"]:
            raise ValueError("code_catalog_revision")
        if runtime is not None and runtime != record["runtime"]:
            raise ValueError("code_catalog_runtime")
        return record, payload


@contextmanager
def open_registry(timeout, *, channel="stable"):
    try:
        config = json.loads(CONFIG.read_bytes())
    except FileNotFoundError:
        config = {}
    proxy = config.get("proxies", {}).get("default", {}).get("httpsProxy")
    repository = release_repository(channel)
    with httpx.Client(timeout=timeout, proxy=proxy) as client:
        yield Registry(client, repository, config.get("auths", {}))


def discover(channel):
    with open_registry(30, channel=channel) as registry:
        return registry.candidate(channel)


def discover_compatible(channel, runtime):
    with open_registry(30, channel=channel) as registry:
        return registry.candidate(channel, runtime=runtime)


def download(descriptor, path, *, channel):
    with open_registry(60, channel=channel) as registry:
        path.write_bytes(registry.file(descriptor, "app-code.zip", LIMIT))
