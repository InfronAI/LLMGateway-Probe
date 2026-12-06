"""Fetch machine-readable API descriptions and extract SDK type files."""

import shutil
import tarfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent


def download(url, dest):
    with urlopen(url, timeout=120) as response, dest.open("wb") as output:
        shutil.copyfileobj(response, output)


def fetch():
    with TemporaryDirectory(dir=ROOT) as tmp:
        work = Path(tmp)
        for name, url in (
            (
                "openai.yaml",
                "https://raw.githubusercontent.com/openai/openai-openapi/manual_spec/openapi.yaml",
            ),
            (
                "gemini.json",
                "https://generativelanguage.googleapis.com/$discovery/rest?version=v1beta",
            ),
        ):
            download(url, work / name)
        for api, repo in (
            ("anthropic", "anthropics/anthropic-sdk-python"),
            ("openai", "openai/openai-python"),
        ):
            archive = work / (api + ".tar.gz")
            download(
                "https://codeload.github.com/" + repo + "/tar.gz/refs/heads/main",
                archive,
            )
            dest = work / (api + "-sdk-types")
            dest.mkdir()
            with tarfile.open(archive) as files:
                for member in files:
                    path = PurePosixPath(member.name)
                    parts = path.parts
                    if (
                        not member.isfile()
                        or len(parts) < 5
                        or parts[1:4] != ("src", api, "types")
                        or path.suffix != ".py"
                        or ".." in parts
                    ):
                        continue
                    if (
                        api == "openai"
                        and len(parts) > 5
                        and parts[4] not in ("shared_params", "responses", "chat")
                    ):
                        continue
                    outfile = dest.joinpath(*parts[4:])
                    outfile.parent.mkdir(parents=True, exist_ok=True)
                    with (
                        files.extractfile(member) as source,
                        outfile.open("wb") as output,
                    ):
                        shutil.copyfileobj(source, output)
            if not any(dest.rglob("*.py")):
                raise ValueError("No SDK types found in " + repo)
        for n in (
            "openai.yaml",
            "gemini.json",
            "anthropic-sdk-types",
            "openai-sdk-types",
        ):
            target = ROOT / n
            if target.is_dir():
                target.rename(work / (n + ".previous"))
            (work / n).replace(target)
            print(target)


if __name__ == "__main__":
    fetch()
