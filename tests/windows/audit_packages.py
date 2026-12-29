"""Re-read the staged Windows application, 7-Zip extractions and optional installed tree.
No registry changes, installation or network access. Run after 7z x and before uninstall.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "windows"))
from release import stage_inputs
from stage import LOCK

def demand(ok, label):
    if not ok:
        raise ValueError(label)

def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()

def bytes_entry(path):
    return [digest(path), path.stat().st_size]

def inspect_tree(tree, records, original, installed=False):
    unique = {p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()}
    expected = set(records) | {"payload-files.json"}
    if installed:
        expected.add("Uninstall.exe")
    demand(unique == expected, "Unexpected or missing items: " + str(sorted(unique ^ expected)[:20]))
    demand(digest(tree/"payload-files.json") == original, "Different install manifest")
    for rel, properties in records.items():
        p = tree / rel
        demand(not p.is_symlink() and bytes_entry(p) == properties, f"File mismatch: {rel}")
    return {"files":len(records), "manifest":original, "allMatch":True}

def check_content(tree):
    # Flag accidental inclusion of the build account, private keys, or common API tokens.
    # Never print the match, even when the test fails.
    account = Path.home().as_posix()
    literals = [b"-----BEGIN PRIVATE KEY-----", b"-----BEGIN RSA PRIVATE KEY-----"]
    if account.startswith("/Users/") and len(account) > 8:
        literals += [account.encode(), account.encode("utf-16-le")]
    for p in tree.rglob("*"):
        if p.is_symlink():
            raise ValueError("Symlink in staged application")
        if not p.is_file():
            continue
        rel = p.relative_to(tree)
        if rel.as_posix() == "python/Lib/site-packages/docx/templates/default.docx":
            # python-docx 1.2.0 ships this empty template for Document().
            demand(digest(p) == "2094b5bddffe9cf973d61fe03388413804f034160718494a65db7e98da40d35d",
                   "The upstream default document template changed")
            continue
        demand(p.suffix.lower() not in {".p12",".pfx",".key",".env",".db",".sqlite",".sqlite3",
                                        ".log",".pdb",".docx",".xlsx",".pdf"},
               "Unplanned data in application: " + str(rel))
        data = p.read_bytes()
        demand(not any(s in data for s in literals), "Possible private information in " + str(rel))
        demand(not re.search(rb"\bsk-[0-9a-zA-Z]{27,}\b",data), "Possible API token in " + str(rel))

def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("build",type=Path)
    cli.add_argument("extracted",type=Path)
    cli.add_argument("--installed",type=Path)
    args=cli.parse_args()
    payload=args.build/"payload"
    index=json.loads((args.build/"source-index.json").read_text(encoding="utf-8"))
    demand(stage_inputs() == index,"Source inputs changed")
    document=payload/"payload-files.json"
    manifest=json.loads(document.read_text(encoding="utf-8"))
    demand(manifest["build"] == LOCK["build"] and manifest["service"] == LOCK["version"],"Build drift")
    records=manifest["files"]
    original=digest(document)
    result={"build":manifest["build"], "sourceInputs":len(index),
            "applicationBytes":sum(entry[1] for entry in records.values()),
            "stage":inspect_tree(payload, records, original)}
    check_content(payload)
    result["contentCheck"]="pass"
    for kind in ("Lite","Offline"):
        exe, = args.build.glob(f"*-{kind}.exe")
        folder=args.extracted/kind
        manifest_copy, = folder.glob("*/payload-files.json")
        details=inspect_tree(manifest_copy.parent,records,original)
        webview=folder/"$PLUGINSDIR"/"WebView2Setup.exe"
        demand(webview.is_file() == (kind == "Offline"),f"{kind} prereq mismatch")
        if webview.exists():
            demand(digest(webview)==LOCK["webview"]["sha256"],"WebView2 digest")
            details["webview"]=bytes_entry(webview)
        details["installer"]=bytes_entry(exe)
        result[kind]=details
    if args.installed:
        result["installed"]=inspect_tree(args.installed,records,original,installed=True)
        result["installed"]["uninstaller"]=bytes_entry(args.installed/"Uninstall.exe")
    print(json.dumps(result,indent=2))

if __name__=="__main__":
    main()
