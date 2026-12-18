"""loading the hydra configuration and computing artifact versions"""
import hashlib
import json
import os
import subprocess
from pathlib import Path

from hydra import compose, initialize_config_dir
from hydra.core.global_hydra import GlobalHydra
from omegaconf import DictConfig, OmegaConf

ROOT = Path(__file__).resolve().parents[1]


def root_dir():
    env = os.environ.get("NIMBUS_ROOT")
    if env:
        return Path(env)
    return ROOT


def load_config(preset=None, overrides=None):
    conf_dir = (root_dir() / "conf").resolve()
    ov = list(overrides or [])
    if preset:
        ov.append(f"preset={preset}")
    GlobalHydra.instance().clear()
    with initialize_config_dir(config_dir=str(conf_dir), version_base=None):
        cfg = compose(config_name="config", overrides=ov)
    OmegaConf.resolve(cfg)
    return cfg


def sha_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def sha_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def dir_sha(path, pattern="*.md"):
    parts = []
    for f in sorted(path.glob(pattern)):
        parts.append(f.name + ":" + sha_file(f))
    return sha_text("|".join(parts))


def code_version():
    from nimbus import __version__

    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root_dir()),
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except Exception:
        sha = ""
    return f"{__version__}+{sha}" if sha else __version__


def versions(cfg, tool_schema_version=""):
    root = Path(cfg.paths.root)
    base = {
        "code": code_version(),
        "config": f"{cfg.config_version}/{cfg.preset_name}",
        "config_sha": sha_text(OmegaConf.to_yaml(cfg)),
        "prompts": f"prompts-{dir_sha(root / 'prompts')}",
        "corpus": f"corpus-{sha_file(Path(cfg.data.knowledge_file))}",
        "tool_schema": tool_schema_version or "tool-schema-unknown",
    }
    return base


def parse_tokens(raw):
    """returns token to user_id map, tokens stay out of traces"""
    out = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError("NIMBUS_TOKENS must look like user=token,user=token")
        user, token = item.split("=", 1)
        out[token.strip()] = user.strip()
    return out


def dump_versions(ver):
    return json.dumps(ver, ensure_ascii=False, sort_keys=True)
