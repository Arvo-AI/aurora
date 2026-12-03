"""What Aurora asks a laptop to run of gcloud and az: reads, decided by shape.

Neither CLI can be listed command by command, so two things are fixed:

- the words that name the command come first and next to each other, are names
  of things from a list (never of actions), and end in one reading verb.
  ``gcloud compute instances delete list`` is refused because ``delete`` is not
  the name of a thing;
- gcloud: a flag is written ``--name=value`` or stands alone, and every flag is
  on the list, so no flag can take the next word as its value.
  az: a command has no bare operands at all, a flag is never shortened, and no
  value is read from a file (``@file``).

The lists are in clouds.json, a copy of cli/src/clouds.json that a test keeps
identical. The laptop holds the same rules (cli/src/cloudrules.js) and decides
again for itself; both run the cases in cli/test/vectors.json.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

CLOUDS: Dict[str, Any] = json.loads(Path(__file__).with_name("clouds.json").read_text(encoding="utf-8"))

_CREDENTIAL = frozenset(CLOUDS["credential_words"])
_PHRASES = tuple(CLOUDS["credential_phrases"])
_WORD = re.compile(r"[a-z][a-z0-9-]*")
_CREDENTIAL_REASON = "it returns a credential, key, secret or token"


def _names_credential(word: str) -> bool:
    return any(part in _CREDENTIAL for part in word.split("-")) or any(p in word for p in _PHRASES)


# ---------------------------------------------------------------- gcloud

_G = CLOUDS["gcloud"]
_G_GROUPS = frozenset(_G["groups"])
_G_VERBS = frozenset(_G["verbs"])
_G_VALUE = frozenset(_G["value_flags"])
_G_SWITCH = frozenset(_G["switches"])
_G_NAMED = frozenset(_G["named"])
_G_NAMED_VERBS = frozenset(name.split(" ")[-1] for name in _G["named"])


def gcloud_command(args: List[str]) -> Dict[str, Any]:
    """``{"problem": why}`` or the command's groups, verb, operands and flags."""
    first = next((i for i, token in enumerate(args) if token.startswith("-")), -1)
    words = args if first < 0 else args[:first]
    rest = [] if first < 0 else args[first:]
    bare = next((token for token in rest if not token.startswith("--")), None)
    if bare is not None:
        if bare.startswith("-"):
            return {"problem": "write %s as a full --flag: one-letter flags are refused" % bare[:12]}
        return {"problem": "'%s' comes after a flag: put the command and what it names first, "
                           "and write each flag as --name=value" % bare[:40]}
    path = words[1:] if words and words[0] in _G["tracks"] else words
    end = next((i for i, word in enumerate(path) if word in _G_VERBS or word in _G_NAMED_VERBS), -1)
    if end < 0:
        return {"problem": "gcloud reads end in %s (or one of: %s)" % (
            " or ".join(_G["verbs"]), "; ".join(_G["named"]))}
    groups, verb, operands = path[:end], path[end], path[end + 1:]
    for group in groups:
        if not _WORD.fullmatch(group):
            return {"problem": "'%s' is not a gcloud command group" % group[:40]}
        if _names_credential(group):
            return {"problem": _CREDENTIAL_REASON}
        if group not in _G_GROUPS:
            return {"problem": "'%s' is not a gcloud group a laptop reads" % group[:40]}
    if not groups:
        return {"problem": "name what to read, for example: gcloud compute instances list"}
    if verb not in _G_VERBS and " ".join(groups + [verb]) not in _G_NAMED:
        return {"problem": "'%s' is not a gcloud read a laptop runs" % " ".join(groups + [verb])[:60]}
    if len(operands) > _G["max_operands"]:
        return {"problem": "too many names after the command"}
    flags = []
    for token in rest:
        name, joined, value = token.partition("=")
        if name in _G["refused_flags"]:
            return {"problem": "%s is refused: %s" % (name, _G["refused_flags"][name])}
        if name in _G_VALUE:
            if not joined:
                return {"problem": "write %s=VALUE as one word" % name}
            flags.append((name, value))
        elif name in _G_SWITCH:
            if joined:
                return {"problem": "%s takes no value" % name}
            flags.append((name, None))
        else:
            return {"problem": "%s is not a flag a laptop passes to gcloud" % name[:40]}
    seen = [name for name, _ in flags]
    twice = next((name for i, name in enumerate(seen) if seen.index(name) != i), None)
    if twice:
        return {"problem": "%s is given twice" % twice}
    return {"groups": groups, "verb": verb, "operands": operands, "flags": flags}


def gcloud_rejection(args: List[str]) -> str:
    return gcloud_command(args).get("problem", "")


def gcloud_project(args: List[str]) -> Optional[str]:
    """The project a gcloud command names with --project, or None."""
    for name, value in gcloud_command(args).get("flags") or []:
        if name == "--project":
            return value
    return None


# ---------------------------------------------------------------- az

_A = CLOUDS["az"]
_A_GROUPS = frozenset(_A["groups"])
_A_VERB = re.compile(_A["verbs"])
_A_NAMED = frozenset(_A["named"])
_A_PIN = _A["pin"]["flag"]
_NEGATIVE_NUMBER = re.compile(r"-\d")


def az_command(args: List[str]) -> Dict[str, Any]:
    """``{"problem": why}`` or the command's path and everything after it."""
    first = next((i for i, token in enumerate(args) if token.startswith("-")), -1)
    path = args if first < 0 else args[:first]
    tokens = [] if first < 0 else args[first:]
    if not path:
        return {"problem": "name what to read, for example: az vm list"}
    for word in path:
        if not _WORD.fullmatch(word):
            return {"problem": "'%s' is not an az command word" % word[:40]}
        if _names_credential(word):
            return {"problem": _CREDENTIAL_REASON}
    command = " ".join(path)
    verb, groups = path[-1], path[:-1]
    if command not in _A_NAMED:
        if not groups or not _A_VERB.search(verb):
            return {"problem": "az reads end in list or show (or one of: %s)" % "; ".join(_A["named"])}
        unknown = next((group for group in groups if group not in _A_GROUPS), None)
        if unknown:
            return {"problem": "'%s' is not an az group a laptop reads" % unknown[:40]}
    for token in tokens:
        # az loads a file for a word that starts with @, and for the part after its first =.
        if re.match(r"([^=]*=)?@", token):
            return {"problem": "a value read from a file (@file) is refused"}
        if not token.startswith("-") or _NEGATIVE_NUMBER.match(token):
            continue
        if not token.startswith("--"):
            if len(token) != 2:
                return {"problem": "write %s as one letter, with its value as the next word" % token[:12]}
            if token in _A["refused_letters"]:
                return {"problem": _A["refused_letters"][token]}
            continue
        name = token.split("=", 1)[0]
        if len(name) < 3:
            return {"problem": "a bare -- is refused"}
        if _names_credential(name[2:]):
            return {"problem": "%s is refused: it carries or returns a credential" % name[:40]}
        if name == _A_PIN:
            continue
        for full, reason in _A["refused_flags"].items():
            if full == name:
                return {"problem": "%s is refused: %s" % (name, reason)}
            if full.startswith(name):
                return {"problem": "%s is refused: az reads it as %s" % (name, full)}
        # az accepts a shortened flag, so the one that names the login is written in full.
        if _A_PIN.startswith(name):
            return {"problem": "write %s in full: shortened flags are refused" % _A_PIN}
    return {"path": path, "command": command, "tokens": tokens}


def az_rejection(args: List[str]) -> str:
    return az_command(args).get("problem", "")
